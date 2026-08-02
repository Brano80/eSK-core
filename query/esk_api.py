"""eSK over MCP — the tool layer (pure stdlib + duckdb, testable offline).

Adapts AGORA's mcp_api layering: plain functions returning JSON-safe GraphAnswer
dicts; the guardrails live HERE (via query.graph_answer) so no transport bypasses
them. Read-only by design. mcp_server.py is a thin FastMCP shim over this module.

Gates enforced here (the data gates):
  * AMOUNT GATE — value-weighted evidence joins crz_amount_flag and shows only
    flag='ok'; the payload reports how many contracts were excluded as untrusted.
  * PROVENANCE on every node/edge/figure.
  * ORDINAL labeling of state-contract 'intensity' (contract != payment).
  * GDPR minimization — person payloads never carry the date of birth.
  * NEUTRAL REPORTING — the disclaimer rides every payload incl. errors.
"""
from __future__ import annotations

import os
import re
from datetime import date
from typing import Any, Dict, List, Optional

import duckdb

from query import graph_answer as ga
from query.graph_answer import ToolError, public

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_DB_DEFAULT = os.path.join(_ROOT, "data", "fineco.duckdb")
_CONN_CACHE: Dict[str, Any] = {}

_CRZ_PARTY = ("crz_party1", "crz_party2")
# D-043: there is exactly ONE way to key an IČO, and it lives in entity.resolve.
# The expression that used to sit here stripped the non-digits out of junk and
# padded what was left, so '0', 'None' and 'viďdolu' all became '00000000' — one
# fake entity holding 1,202 different supplier names and €82.6M of invoices.
from entity.resolve import norm_ico as _norm_ico_py, sql_norm_ico  # noqa: E402


# --------------------------------------------------------------------------- #
# Connection + resolution
# --------------------------------------------------------------------------- #
def _conn(conn=None, db_path: Optional[str] = None):
    if conn is not None:
        return conn
    path = db_path or _DB_DEFAULT
    if path not in _CONN_CACHE:
        try:
            _CONN_CACHE[path] = duckdb.connect(path, read_only=True)
        except Exception as e:                          # noqa: BLE001
            raise ToolError(
                f"Cannot open the eSK database read-only at {path}: {e}. "
                "Either a sync is holding the write lock (retry after it "
                "finishes) or the DB has not been built yet.")
    return _CONN_CACHE[path]


def _norm_ico(q: str) -> Optional[str]:
    """Read a user's query as an IČO, or None if it is not one (then it is a name)."""
    return _norm_ico_py(q)


def _resolve(conn, q: str) -> List[tuple]:
    """Return candidate (entity_id, canonical_name, ico_norm, terminated) rows.
    Match order: exact entity_id, then normalized IČO, then name ILIKE."""
    q = (q or "").strip()
    if not q:
        raise ToolError("Give an IČO or a company name to look up.")
    sel = ("SELECT entity_id, canonical_name, ico_norm, terminated "
           "FROM er_entity ")
    rows: List[tuple] = []
    if q.isdigit():
        ico = _norm_ico(q)
        # An 8-digit all-numeric query is almost always an IČO, not an rpo_id, so
        # try ico_norm FIRST at that length; otherwise entity_id first. (An 8-digit
        # IČO equal to some rpo_id could still collide — improbable, documented.)
        steps = ([("ico_norm", ico), ("entity_id", int(q))] if len(q) == 8
                 else [("entity_id", int(q)), ("ico_norm", ico)])
        for col, param in steps:
            rows = conn.execute(sel + f"WHERE {col} = ?", [param]).fetchall()
            if rows:
                break
    if not rows:
        rows = conn.execute(
            sel + "WHERE canonical_name ILIKE ? ORDER BY canonical_name LIMIT 25",
            [f"%{q}%"]).fetchall()
    if not rows:
        raise ToolError(
            f"No entity matches '{q}'. Try the 8-digit IČO, the entity_id, or a "
            "distinctive part of the registered name.", extra={"query": q})
    return rows


def _opt(conn, sql: str, params: list):
    """Run an OPTIONAL query; on a missing table / binder error return None so a
    profile degrades gracefully (honest 'unavailable') instead of failing whole."""
    try:
        return conn.execute(sql, params).fetchall()
    except duckdb.Error:
        return None


def _evidence_rows(conn, entity_id: int):
    """All CRZ contracts resolved to this entity via er_edge, split by the amount
    gate. Returns (trusted_rows, n_excluded) or (None, None) if unavailable."""
    rows = _opt(conn, f"""
        SELECT c.crz_id, c.subject, c.date_signed, f.amount_total, f.flag
        FROM er_edge ed
        JOIN crz_contract c ON c.crz_id = ed.source_id
        LEFT JOIN crz_amount_flag f ON f.crz_id = c.crz_id
        WHERE ed.entity_id = ? AND ed.source_table IN {_CRZ_PARTY}""",
        [entity_id])
    if rows is None:
        return None, None
    trusted = [r for r in rows if r[4] == "ok"]
    n_excluded = len(rows) - len(trusted)
    trusted.sort(key=lambda r: (r[3] is None, -(r[3] or 0)))
    return trusted, n_excluded


# --------------------------------------------------------------------------- #
# Public tools
# --------------------------------------------------------------------------- #
@public
def find_entity(q: str, conn=None) -> Dict[str, Any]:
    """Resolve a name / IČO / entity_id to candidate entity nodes, honest about
    resolution status. Returns a GraphAnswer with `nodes`."""
    c = _conn(conn)
    rows = _resolve(c, q)
    nodes = []
    for entity_id, name, ico, term in rows:
        node = ga.entity_node(entity_id, name, ico, terminated=term)
        agg = _opt(c, "SELECT COUNT(*), MIN(confidence) FROM er_edge "
                      "WHERE entity_id = ?", [entity_id])
        if agg and agg[0][0] is not None:
            node["resolution"] = {"records_resolved": agg[0][0],
                                  "min_confidence": agg[0][1]}
        nodes.append(node)
    return ga.answer("find_entity", q, nodes=nodes,
                     note=(f"{len(nodes)} candidate(s). Call entity_profile for "
                           "the full graph, or contract_evidence for the "
                           "drilldown. Identity is inferred — confidence < 1.0."))


@public
def contract_evidence(entity_id: int, limit: int = 15, conn=None) -> Dict[str, Any]:
    """The drilldown as a tool: an entity's state contracts (amount-gated), each
    edge carrying the CRZ source_url. Returns a GraphAnswer with `edges` + `gate`."""
    c = _conn(conn)
    ent = _opt(c, "SELECT entity_id, canonical_name, ico_norm FROM er_entity "
                  "WHERE entity_id = ?", [int(entity_id)])
    if not ent:
        raise ToolError(f"No entity_id {entity_id}. Use find_entity first.")
    eid, name, ico = ent[0]
    trusted, n_excluded = _evidence_rows(c, eid)
    if trusted is None:
        raise ToolError("Contract evidence unavailable (crz_contract / er_edge / "
                        "crz_amount_flag not built). Run the CRZ + ER pipeline.")
    limit = max(1, min(int(limit), 100))
    edges = [ga.contract_edge(eid, r[0], r[1], r[2], r[3], r[4])
             for r in trusted[:limit]]
    return ga.answer(
        "contract_evidence", entity_id,
        nodes=[ga.entity_node(eid, name, ico)], edges=edges,
        gate={"amount_filter": "crz_amount_flag.flag='ok'",
              "contracts_shown": len(edges),
              "contracts_excluded_untrusted": n_excluded},
        caveats=["Amounts are SIGNED contract values (commitments), not payments.",
                 "Excluded rows failed the amount gate (implausible / unflagged) — "
                 "a data-quality signal."])


@public
def entity_profile(q: str, conn=None, max_evidence: int = 10,
                   max_owners: int = 25) -> Dict[str, Any]:
    """The flagship: one entity as a graph — RPO facts, state-contract INTENSITY
    (ordinal), beneficial owners (RPVS, DOB withheld), and top contracts (amount-
    gated) with source_urls. Returns a GraphAnswer."""
    c = _conn(conn)
    cands = _resolve(c, q)
    eid = cands[0][0]
    node_row = _opt(c, """
        SELECT e.entity_id, e.canonical_name, e.ico_norm, e.terminated,
               r.esa2010_code
        FROM er_entity e LEFT JOIN rpo_entity r ON r.rpo_id = e.entity_id
        WHERE e.entity_id = ?""", [eid])
    er = node_row[0] if node_row else (cands[0][0], cands[0][1], cands[0][2],
                                       cands[0][3], None)
    ico = er[2]
    nodes = [ga.entity_node(er[0], er[1], ico, terminated=er[3], esa=er[4])]
    edges: List[Dict[str, Any]] = []
    caveats = ["Beneficial ownership is a legal declaration (RPVS); the firm↔owner "
               "link is by exact IČO. Cross-source person identity is NOT asserted."]

    # --- state-contract intensity (ordinal) ---
    dep = _opt(c, """
        SELECT rev_years, recent_revenue, recent_state, lifetime_state,
               dep_recent, bucket
        FROM entity_state_dependence WHERE entity_id = ?""", [eid])
    if dep:
        d = dep[0]
        signal = {"kind": "state_contract_intensity",
                  "label": "ordinal intensity (x)",
                  "value": round(d[4], 2) if d[4] is not None else None,
                  "bucket": d[5], "rev_years": d[0], "recent_revenue_eur": d[1],
                  "recent_state_eur": d[2], "lifetime_state_eur": d[3],
                  "provenance": "derived", "note": ga.ORDINAL_NOTE}
        if d[5] == "flag":
            caveats.append("This firm is in the 'flag' bucket (low recent turnover "
                           "vs large lifetime state value): review as dormant-with-"
                           "history, a resolution artifact, or an amount error. A "
                           "data pattern to examine, not a conclusion.")
    else:
        signal = {"kind": "state_contract_intensity", "value": None,
                  "note": "Not in the dependence table (no resolved turnover, or "
                          "below the revenue floor). Turnover for big IFRS filers "
                          "awaits the OCR pipeline."}

    # --- beneficial owners (RPVS; DOB withheld) ---
    owners = _opt(c, f"""
        WITH pvs AS (
          SELECT DISTINCT partner_id FROM rpvs_pvs
          WHERE {sql_norm_ico('ico')} = ? AND platnost_do IS NULL)
        SELECT k.meno, k.priezvisko, k.je_verejny_cinitel, k.statna_prislusnost
        FROM rpvs_kuv k JOIN pvs ON pvs.partner_id = k.partner_id
        WHERE k.platnost_do IS NULL
        ORDER BY k.priezvisko LIMIT ?""", [ico, max(1, min(int(max_owners), 100))])
    owner_summary = {"available": owners is not None, "count": 0,
                     "any_public_official": False, "any_foreign": False}
    if owners:
        owner_summary["count"] = len(owners)
        for meno, pri, official, nat in owners:
            pn = ga.person_node(meno, pri, public_official=official, nationality=nat)
            nodes.append(pn)
            edges.append(ga.ownership_edge(pn["id"], eid))
            if official:
                owner_summary["any_public_official"] = True
            if nat and "slovensk" not in str(nat).lower():
                owner_summary["any_foreign"] = True
        if owner_summary["any_public_official"]:
            caveats.append("An owner recorded as 'verejný činiteľ' holds public "
                           "office; for a private supplier that overlap is a review "
                           "item, not a conclusion (publicly-owned firms are "
                           "excluded upstream).")

    # --- evidence contracts (amount-gated) ---
    trusted, n_excluded = _evidence_rows(c, eid)
    gate = {"amount_filter": "crz_amount_flag.flag='ok'"}
    if trusted is not None:
        for r in trusted[:max(1, min(int(max_evidence), 50))]:
            edges.append(ga.contract_edge(eid, r[0], r[1], r[2], r[3], r[4]))
        gate["contracts_excluded_untrusted"] = n_excluded
        gate["contracts_shown"] = min(len(trusted), max_evidence)
    else:
        gate["contracts"] = "unavailable (CRZ/ER not built)"

    out = ga.answer("entity_profile", q, nodes=nodes, edges=edges,
                    signal=signal, owners=owner_summary, gate=gate,
                    caveats=caveats)
    if len(cands) > 1:
        out["ambiguous"] = [{"entity_id": r[0], "name": r[1], "ico": r[2]}
                            for r in cands[:10]]
        out["note"] = (f"{len(cands)} entities matched '{q}'; profiled the first. "
                       "Pass the entity_id to disambiguate.")
    return out


@public
def narrate(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Return the faithful-narration prompt for a GraphAnswer (for the client
    model / Gemma). The tool never writes prose or numbers itself."""
    if not isinstance(payload, dict):
        raise ToolError("narrate expects a GraphAnswer dict (a prior tool result).")
    return {"disclaimer": ga.DISCLAIMER,
            "narration_prompt": ga.narration_prompt(payload)}


# --------------------------------------------------------------------------- #
# Public tools — signals (step 2)
# --------------------------------------------------------------------------- #
@public
def state_dependence(bucket: str = "ranked", top_n: int = 15,
                     conn=None) -> Dict[str, Any]:
    """Ranked state-contract INTENSITY (ordinal; contract != payment) or the
    'flag' review bucket. Returns a GraphAnswer with `ranked`."""
    c = _conn(conn)
    bucket = (bucket or "ranked").strip().lower()
    if bucket not in ("ranked", "flag", "below_floor"):
        raise ToolError("bucket must be 'ranked', 'flag', or 'below_floor'.")
    order = "dep_recent" if bucket == "ranked" else "lifetime_state"
    top_n = max(1, min(int(top_n), 100))
    rows = _opt(c, f"""
        SELECT entity_id, canonical_name, rev_years, recent_revenue,
               recent_state, lifetime_state, dep_recent, bucket
        FROM entity_state_dependence WHERE bucket = ?
        ORDER BY {order} DESC NULLS LAST LIMIT ?""", [bucket, top_n])
    if rows is None:
        raise ToolError("entity_state_dependence not built — run build_dependence.py.")
    ranked = [{"entity_id": r[0], "name": r[1], "rev_years": r[2],
               "recent_revenue_eur": r[3], "recent_state_eur": r[4],
               "lifetime_state_eur": r[5],
               "intensity_x": round(r[6], 2) if r[6] is not None else None,
               "bucket": r[7],
               "provenance": "derived"} for r in rows]
    caveats = [ga.ORDINAL_NOTE]
    if bucket == "flag":
        caveats.append("'flag' = low recent turnover + large lifetime state value: "
                       "review as dormant-with-history, a resolution artifact, or an "
                       "amount error. A data pattern to examine, not a conclusion.")
    return ga.answer("state_dependence", bucket, ranked=ranked,
                     gate={"amount_filter": "built on crz_amount_flag.flag='ok'"},
                     caveats=caveats)


def _owners_of_firm(c, ent) -> Dict[str, Any]:
    eid, name, ico = ent[0], ent[1], ent[2]
    rows = _opt(c, f"""
        WITH pvs AS (SELECT DISTINCT partner_id FROM rpvs_pvs
          WHERE {sql_norm_ico('ico')} = ? AND platnost_do IS NULL)
        SELECT k.meno, k.priezvisko, k.je_verejny_cinitel, k.statna_prislusnost
        FROM rpvs_kuv k JOIN pvs ON pvs.partner_id = k.partner_id
        WHERE k.platnost_do IS NULL ORDER BY k.priezvisko""", [ico])
    if rows is None:
        raise ToolError("RPVS not synced — run sync_rpvs.py.")
    nodes = [ga.entity_node(eid, name, ico)]
    edges = []
    for meno, pri, off, nat in rows:
        pn = ga.person_node(meno, pri, public_official=off, nationality=nat)
        nodes.append(pn)
        edges.append(ga.ownership_edge(pn["id"], eid))
    return ga.answer("owner_chain", name, direction="firm_to_owners",
                     nodes=nodes, edges=edges,
                     caveats=["Beneficial ownership is an RPVS legal declaration; "
                              "DOB withheld (GDPR minimization)."])


def _firms_of_person(c, q) -> Dict[str, Any]:
    rows = _opt(c, f"""
        WITH kuv AS (
          SELECT DISTINCT partner_id, meno, priezvisko, je_verejny_cinitel,
                 statna_prislusnost
          FROM rpvs_kuv WHERE platnost_do IS NULL
            AND (priezvisko ILIKE ? OR (meno || ' ' || priezvisko) ILIKE ?))
        SELECT k.meno, k.priezvisko, k.je_verejny_cinitel, k.statna_prislusnost,
               e.entity_id, e.canonical_name, p.ico
        FROM kuv k
        JOIN rpvs_pvs p ON p.partner_id = k.partner_id AND p.platnost_do IS NULL
        LEFT JOIN er_entity e ON e.ico_norm = {sql_norm_ico('p.ico')}""",
        [f"%{q}%", f"%{q}%"])
    if rows is None:
        raise ToolError("RPVS not synced — run sync_rpvs.py.")
    nodes, edges, seen = [], [], set()
    for meno, pri, off, nat, eid, ename, ico in rows:
        pn = ga.person_node(meno, pri, public_official=off, nationality=nat)
        if pn["id"] not in seen:
            nodes.append(pn)
            seen.add(pn["id"])
        if eid is not None:
            nodes.append(ga.entity_node(eid, ename, ico))
            edges.append(ga.ownership_edge(pn["id"], eid))
    return ga.answer("owner_chain", q, direction="person_to_firms",
                     nodes=nodes, edges=edges,
                     caveats=["Name match may hit HOMONYMS — a shared name is not a "
                              "shared person; identity carries confidence < 1.0, "
                              "never asserted. DOB withheld (GDPR minimization).",
                              "A person co-owning several firms appears once per firm."])


@public
def owner_chain(q: str, conn=None) -> Dict[str, Any]:
    """Owners of a firm, or firms owned by a person — whichever `q` resolves to
    (numeric → firm; text → person first, then firm name). GraphAnswer."""
    c = _conn(conn)
    q = (q or "").strip()
    if not q:
        raise ToolError("Give a company (IČO / entity_id / name) or a person name.")
    if q.isdigit():
        r = _opt(c, "SELECT entity_id, canonical_name, ico_norm FROM er_entity "
                    "WHERE entity_id = ? OR ico_norm = ?", [int(q), _norm_ico(q)])
        if not r:
            raise ToolError(f"No firm with entity_id / IČO '{q}'.")
        return _owners_of_firm(c, r[0])
    person = _firms_of_person(c, q)
    if person.get("edges"):
        return person
    r = _opt(c, "SELECT entity_id, canonical_name, ico_norm FROM er_entity "
                "WHERE canonical_name ILIKE ? ORDER BY canonical_name LIMIT 1",
             [f"%{q}%"])
    if r:
        return _owners_of_firm(c, r[0])
    return person                                          # honest empty person answer


@public
def owner_public_role(top_n: int = 25, conn=None) -> Dict[str, Any]:
    """Private state suppliers whose current beneficial owner ALSO holds public
    office — an ownership-transparency overlap, reported as review items with
    evidence. Publicly-owned firms are excluded upstream (their public-office
    owners represent legitimate public ownership). Returns a GraphAnswer with
    `flags`."""
    c = _conn(conn)
    top_n = max(1, min(int(top_n), 100))
    rows = _opt(c, f"""
        WITH pvs AS (
          SELECT DISTINCT {sql_norm_ico('ico')} ico8, partner_id
          FROM rpvs_pvs WHERE ico IS NOT NULL AND ico <> '' AND platnost_do IS NULL),
        kuv AS (
          SELECT partner_id, meno, priezvisko, je_verejny_cinitel, statna_prislusnost
          FROM rpvs_kuv WHERE platnost_do IS NULL)
        SELECT d.entity_id, d.canonical_name, d.lifetime_state, r.esa2010_code,
               k.meno, k.priezvisko
        FROM entity_state_dependence d
        JOIN er_entity e ON e.entity_id = d.entity_id
        JOIN rpo_entity r ON r.rpo_id = d.entity_id
        JOIN pvs p ON p.ico8 = e.ico_norm
        JOIN kuv k ON k.partner_id = p.partner_id
        WHERE k.je_verejny_cinitel = TRUE
          AND (r.esa2010_code LIKE '11002%' OR r.esa2010_code LIKE '11003%'
               OR r.esa2010_code LIKE '14%')
        ORDER BY d.lifetime_state DESC NULLS LAST LIMIT ?""", [top_n])
    if rows is None:
        raise ToolError("This signal needs entity_state_dependence + rpvs_* + "
                        "rpo_entity — build the dependence signal and sync RPVS first.")
    flags, nodes, edges = [], [], []
    for eid, name, life, esa, meno, pri in rows:
        flags.append({"entity_id": eid, "name": name, "esa2010": esa,
                      "lifetime_state_eur": life, "owner_public_official": True,
                      "kind": "owner_public_role_overlap"})
        nodes.append(ga.entity_node(eid, name, None, esa=esa))
        pn = ga.person_node(meno, pri, public_official=True)
        nodes.append(pn)
        edges.append(ga.ownership_edge(pn["id"], eid))
    return ga.answer("owner_public_role", top_n, flags=flags, nodes=nodes,
                     edges=edges, caveats=[
                         "Review items, not conclusions: 'verejný činiteľ' is a broad "
                         "legal category, and publicly-owned firms are already "
                         "excluded (their public-office owners represent legitimate "
                         "public ownership).",
                         "Lifetime values are ordinal on SIGNED contracts "
                         "(contract != payment)."])


@public
def foreign_owners(top_n: int = 20, conn=None) -> Dict[str, Any]:
    """State suppliers whose current beneficial owner's nationality is not Slovak.
    A neutral transparency fact. GraphAnswer with `flags`."""
    c = _conn(conn)
    top_n = max(1, min(int(top_n), 100))
    rows = _opt(c, f"""
        WITH pvs AS (
          SELECT DISTINCT {sql_norm_ico('ico')} ico8, partner_id
          FROM rpvs_pvs WHERE ico IS NOT NULL AND ico <> '' AND platnost_do IS NULL),
        kuv AS (
          SELECT partner_id, meno, priezvisko, statna_prislusnost
          FROM rpvs_kuv WHERE platnost_do IS NULL
            AND statna_prislusnost IS NOT NULL
            AND statna_prislusnost NOT ILIKE '%slovensk%')
        SELECT d.entity_id, d.canonical_name, d.lifetime_state,
               k.statna_prislusnost, k.meno, k.priezvisko
        FROM entity_state_dependence d
        JOIN er_entity e ON e.entity_id = d.entity_id
        JOIN pvs p ON p.ico8 = e.ico_norm
        JOIN kuv k ON k.partner_id = p.partner_id
        ORDER BY d.lifetime_state DESC NULLS LAST LIMIT ?""", [top_n])
    if rows is None:
        raise ToolError("Foreign-owner signal needs entity_state_dependence + "
                        "rpvs_* — build dependence and sync RPVS first.")
    flags, nodes, edges = [], [], []
    for eid, name, life, nat, meno, pri in rows:
        flags.append({"entity_id": eid, "name": name, "owner_nationality": nat,
                      "lifetime_state_eur": life, "kind": "foreign_ownership"})
        nodes.append(ga.entity_node(eid, name, None))
        pn = ga.person_node(meno, pri, nationality=nat)
        nodes.append(pn)
        edges.append(ga.ownership_edge(pn["id"], eid))
    return ga.answer("foreign_owners", top_n, flags=flags, nodes=nodes, edges=edges,
                     caveats=["Foreign ownership is a neutral transparency fact.",
                              "Values are ordinal on SIGNED contracts (contract != "
                              "payment)."])


# --- payment layer (§ 5b invoices) ------------------------------------------
# These are REALISED PAYMENTS, not contract commitments — the one place the twin
# can state euros actually paid. Per-payment contract linkage tops out at 16 %
# (SPIKE 3), so the tools below deliberately work at the SUPPLIER level, where no
# link is needed and the answer is exact.

def _payment_coverage(c) -> Dict[str, Any]:
    """Which public bodies the invoice layer actually covers. Every payment figure
    is bounded by this and must be quoted with it — the loaded feeds are the MF
    resort, NOT the whole state."""
    row = _opt(c, """SELECT COUNT(DISTINCT objednavatel_ico), COUNT(*),
                            MIN(datum_uhrady), MAX(datum_uhrady)
                     FROM faktura""", [])
    if not row:
        return {}
    n_bodies, n_inv, d0, d1 = row[0]
    return {"public_bodies_covered": n_bodies, "invoices": n_inv,
            "payment_dates": [str(d0) if d0 else None, str(d1) if d1 else None]}


def _supplier_src(c) -> str:
    """FROM-clause for invoices keyed on the SUPPLIER, with the name bridge folded
    in where a published IČO is missing.

    The bridge is DERIVED (a name matched a CRZ party spelling); a published IČO is
    OBSERVED. The two must stay separable in the ANSWER, not only in the tables, so
    the source rides along as a column instead of being flattened into one key.
    Degrades to invoices alone when the link table has not been built."""
    ico = sql_norm_ico("f.dodavatel_ico")
    # A derived table, not a LATERAL: DuckDB refuses correlated columns under an
    # outer join, and every caller outer-joins the entity graph after this.
    if _opt(c, "SELECT 1 FROM faktura_supplier_link LIMIT 1", []) is None:
        return (f"FROM (SELECT f.*, {ico} AS sup_ico, 'observed' AS sup_src, "
                "NULL::DOUBLE AS sup_conf FROM faktura f) f")
    return f"""FROM (SELECT f.*,
                COALESCE({ico}, l.dodavatel_ico) AS sup_ico,
                CASE WHEN {ico} IS NOT NULL THEN 'observed'
                     WHEN l.dodavatel_ico IS NOT NULL THEN 'name_match' END AS sup_src,
                CASE WHEN {ico} IS NULL THEN l.confidence END AS sup_conf
            FROM faktura f
            LEFT JOIN faktura_supplier_link l ON l.faktura_uid = f.faktura_uid
                                             AND l.dodavatel_ico IS NOT NULL) f"""


_NAME_MATCH_CAVEAT = (
    "Part of this total comes from invoices that publish a supplier NAME but no "
    "IČO, bridged by matching the name against contract parties. Those euros are "
    "DERIVED, not observed: the share and confidence are stated per body, and "
    "names that matched several IČOs were refused rather than guessed."
)


_PAYMENT_CAVEATS = [
    "Invoice coverage is PARTIAL: only public bodies whose § 5b feeds are loaded "
    "(currently the Ministry of Finance resort). A total here is what THESE bodies "
    "paid, never what the Slovak state paid.",
    "Cancelled invoices (storno) are excluded; rows without a EUR amount are not "
    "summed.",
    "Some older feeds publish no payment date — for those the amount is observed "
    "but the timing is not.",
]


@public
def supplier_payments(q: str, conn=None, max_bodies: int = 15) -> Dict[str, Any]:
    """How much a supplier was paid, by which public bodies — from invoices.

    Supplier-level on purpose: it needs no payment->contract link, so the euro
    figure is exact rather than a 16 % partial. Enriched with the entity graph,
    beneficial owners and filed turnover where those exist."""
    c = _conn(conn)
    ico = _norm_ico(q)
    if not ico:
        hits = _resolve(c, q)
        if not hits:
            raise ToolError(f"No entity matched {q!r}.")
        ico = _opt(c, "SELECT ico_norm FROM er_entity WHERE entity_id = ?",
                   [hits[0][0]])
        ico = ico[0][0] if ico else None
    if not ico:
        raise ToolError(f"No IČO for {q!r}; payments are keyed on the supplier IČO.")

    rows = _opt(c, f"""
        SELECT f.objednavatel_ico,
               -- older feeds omit the buyer name; fall back to the entity graph,
               -- then to the bare IČO rather than inventing one
               COALESCE(MAX(f.objednavatel_nazov), MAX(b.canonical_name),
                        f.objednavatel_ico) AS body,
               COUNT(*) AS n, SUM(f.hodnota_eur) AS eur,
               MIN(f.datum_uhrady), MAX(f.datum_uhrady),
               COUNT(*) FILTER (WHERE f.sup_src = 'name_match') AS n_derived,
               SUM(f.hodnota_eur) FILTER (WHERE f.sup_src = 'name_match') AS eur_derived,
               MIN(f.sup_conf) FILTER (WHERE f.sup_src = 'name_match') AS conf_min
        {_supplier_src(c)}
        LEFT JOIN er_entity b ON b.ico_norm = {sql_norm_ico('f.objednavatel_ico')}
        WHERE f.sup_ico = ? AND NOT COALESCE(f.storno, FALSE)
        GROUP BY f.objednavatel_ico ORDER BY eur DESC NULLS LAST LIMIT ?""",
        [ico, max(1, min(int(max_bodies), 50))])
    if rows is None:
        raise ToolError("Invoice layer not loaded — run scripts/sync_faktury.py.")
    if not rows:
        return ga.answer("supplier_payments", q, signal={"total_eur": 0.0},
                         paid_by=[], nodes=[], edges=[],
                         caveats=["No invoices from the loaded feeds name this "
                                  "supplier — which does not mean it was paid "
                                  "nothing; see coverage."] + _PAYMENT_CAVEATS,
                         coverage=_payment_coverage(c))

    name = _opt(c, """SELECT COALESCE(MAX(e.canonical_name), MAX(f.dodavatel_nazov))
        FROM faktura f LEFT JOIN er_entity e ON e.ico_norm = {sql_norm_ico('f.dodavatel_ico')}
        WHERE {sql_norm_ico('f.dodavatel_ico')} = ?""", [ico])
    name = (name[0][0] if name else None) or q
    ent = _opt(c, "SELECT entity_id FROM er_entity WHERE ico_norm = ? LIMIT 1", [ico])
    entity_id = ent[0][0] if ent else None

    paid_by = [{"public_body": r[1], "public_body_ico": r[0], "invoices": r[2],
                "eur": round(r[3] or 0, 2),
                "first_payment": str(r[4]) if r[4] else None,
                "last_payment": str(r[5]) if r[5] else None,
                # provenance travels WITH the euros, per body
                "invoices_name_matched": r[6] or 0,
                "eur_name_matched": round(r[7] or 0, 2),
                "provenance": ("observed" if not r[6]
                               else "derived" if r[6] == r[2] else "mixed"),
                "name_match_confidence": r[8]} for r in rows]
    total = round(sum(b["eur"] for b in paid_by), 2)
    derived_eur = round(sum(b["eur_name_matched"] for b in paid_by), 2)

    nodes = [ga.entity_node(entity_id, name, ico)] if entity_id else []
    edges = []
    for b in paid_by:
        nodes.append({"id": f"body:{b['public_body_ico']}", "kind": "public_body",
                      "label": b["public_body"], "ico": b["public_body_ico"]})
        edges.append({"kind": "paid", "source": f"body:{b['public_body_ico']}",
                      "target": (nodes[0]["id"] if entity_id else f"ico:{ico}"),
                      "amount_eur": b["eur"], "invoices": b["invoices"],
                      "eur_name_matched": b["eur_name_matched"],
                      "provenance": b["provenance"]})

    extra = []
    if entity_id:
        own = _opt(c, """SELECT COUNT(*) FROM rpvs_pvs p
            WHERE {sql_norm_ico('p.ico')} = ? AND p.platnost_do IS NULL""", [ico])
        if own and own[0][0]:
            extra.append(f"{own[0][0]} current RPVS beneficial-owner record(s) — "
                         "see owner_chain.")
        rev = _opt(c, """SELECT MAX(recent_revenue) FROM entity_state_dependence
            WHERE entity_id = ?""", [entity_id])
        if rev and rev[0][0]:
            extra.append(f"Filed turnover on record: €{rev[0][0]:,.0f} "
                         "(registeruz) — comparable only with care.")

    return ga.answer("supplier_payments", q,
                     signal={"total_eur": total, "public_bodies": len(paid_by),
                             "invoices": sum(b["invoices"] for b in paid_by),
                             "observed_eur": round(total - derived_eur, 2),
                             "name_matched_eur": derived_eur,
                             "note": "REALISED payments from loaded § 5b invoice "
                                     "feeds; not contract commitments."},
                     paid_by=paid_by, nodes=nodes, edges=edges,
                     coverage=_payment_coverage(c),
                     caveats=extra + ([_NAME_MATCH_CAVEAT] if derived_eur else [])
                             + _PAYMENT_CAVEATS)


@public
def cross_body_suppliers(min_bodies: int = 3, top_n: int = 20,
                         conn=None) -> Dict[str, Any]:
    """Suppliers paid by several public bodies — the view no single register gives.

    A neutral structural fact: it says a firm sells across the state, nothing more."""
    c = _conn(conn)
    rows = _opt(c, f"""
        SELECT f.sup_ico AS ico,
               COALESCE(MAX(e.canonical_name), MAX(f.dodavatel_nazov)) AS nm,
               COUNT(DISTINCT f.objednavatel_ico) AS n_bodies,
               COUNT(*) AS n_inv, SUM(f.hodnota_eur) AS eur,
               MAX(e.entity_id) AS entity_id,
               SUM(f.hodnota_eur) FILTER (WHERE f.sup_src = 'name_match') AS eur_d,
               COUNT(DISTINCT f.objednavatel_ico)
                 FILTER (WHERE f.sup_src = 'observed') AS n_bodies_obs
        {_supplier_src(c)}
        LEFT JOIN er_entity e ON e.ico_norm = f.sup_ico
        WHERE f.sup_ico IS NOT NULL AND NOT COALESCE(f.storno, FALSE)
        GROUP BY 1 HAVING COUNT(DISTINCT f.objednavatel_ico) >= ?
        ORDER BY eur DESC NULLS LAST LIMIT ?""",
        [max(2, int(min_bodies)), max(1, min(int(top_n), 100))])
    if rows is None:
        raise ToolError("Invoice layer not loaded — run scripts/sync_faktury.py.")
    items = [{"name": r[1], "ico": r[0], "public_bodies": r[2], "invoices": r[3],
              "eur": round(r[4] or 0, 2), "entity_id": r[5],
              "eur_name_matched": round(r[6] or 0, 2),
              # the honest version of the cross-body claim: how many bodies still
              # reach this supplier through a PUBLISHED IČO alone
              "public_bodies_observed": r[7] or 0} for r in rows]
    nodes = [ga.entity_node(i["entity_id"], i["name"], i["ico"])
             for i in items if i["entity_id"]]
    derived_any = any(i["eur_name_matched"] for i in items)
    return ga.answer("cross_body_suppliers", {"min_bodies": min_bodies},
                     items=items, nodes=nodes, edges=[],
                     coverage=_payment_coverage(c),
                     caveats=["Selling to several public bodies is normal for "
                              "utilities, telecoms and IT — a structural fact, "
                              "not a signal about any party."]
                             + ([_NAME_MATCH_CAVEAT] if derived_any else [])
                             + _PAYMENT_CAVEATS)


@public
def data_quality(conn=None) -> Dict[str, Any]:
    """The honesty tool: amount-gate flag counts, dependence buckets, ER coverage,
    revenue-map coverage — exclusions and gaps on demand."""
    c = _conn(conn)

    def grp(sql):
        r = _opt(c, sql, [])
        return {str(k): v for k, v in r} if r is not None else None

    def scalar(sql):
        r = _opt(c, sql, [])
        return r[0][0] if r else None

    signal = {
        "amount_flags": grp("SELECT flag, COUNT(*) FROM crz_amount_flag GROUP BY flag"),
        "dependence_buckets": grp("SELECT bucket, COUNT(*) FROM "
                                  "entity_state_dependence GROUP BY bucket"),
        "revenue_templates_mapped": scalar("SELECT COUNT(*) FROM ruz_revenue_map"),
        "entities": scalar("SELECT COUNT(*) FROM er_entity"),
        "resolved_edges": scalar("SELECT COUNT(*) FROM er_edge"),
        "unresolved_records": scalar("SELECT COUNT(*) FROM er_unresolved"),
        # D-042: an IČO is 8 digits. Anything else in a key column is junk that a
        # join will happily merge on ('FOnepodnikateľ' once held 190 spellings).
        # Every entry here must be 0; a non-zero means a table was built with the
        # old normaliser and needs scripts/rebuild_identity.py.
        "junk_ico_keys": {t: scalar(
            f"SELECT COUNT(*) FROM {t} WHERE {c} IS NOT NULL "
            f"AND NOT regexp_matches({c}, '^[0-9]{{8}}$')")
            for t, c in (("er_entity", "ico_norm"), ("er_name_variant", "ico_norm"),
                         ("faktura_supplier_link", "dodavatel_ico"))},
    }
    asof = scalar("SELECT MAX(dump_date) FROM crz_raw")
    signal["freshness"] = {
        "contracts_as_of": str(asof) if asof else None,
        "days_behind": (date.today() - asof).days if asof else None,
        "last_successful_refresh": str(scalar(
            "SELECT MAX(finished_at) FROM pipeline_run WHERE status = 'ok'") or "") or None,
    }
    return ga.answer("data_quality", None, signal=signal,
                     note=("Coverage + exclusions. Non-'ok' amount flags and "
                           "'unresolved_records' are reported by design — the twin "
                           "measures its own gaps rather than hiding them."))
