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
from typing import Any, Dict, List, Optional

import duckdb

from query import graph_answer as ga
from query.graph_answer import ToolError, public

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_DB_DEFAULT = os.path.join(_ROOT, "data", "fineco.duckdb")
_CONN_CACHE: Dict[str, Any] = {}

_CRZ_PARTY = ("crz_party1", "crz_party2")
_ICO_NORM = "lpad(regexp_replace(coalesce({c},''),'[^0-9]','','g'),8,'0')"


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
    digits = re.sub(r"[^0-9]", "", q or "")
    if not digits:
        return None
    return digits.zfill(8) if len(digits) <= 8 else digits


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
          WHERE {_ICO_NORM.format(c='ico')} = ? AND platnost_do IS NULL)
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
          WHERE {_ICO_NORM.format(c='ico')} = ? AND platnost_do IS NULL)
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
        LEFT JOIN er_entity e ON e.ico_norm = {_ICO_NORM.format(c='p.ico')}""",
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
          SELECT DISTINCT {_ICO_NORM.format(c='ico')} ico8, partner_id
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
          SELECT DISTINCT {_ICO_NORM.format(c='ico')} ico8, partner_id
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
    }
    return ga.answer("data_quality", None, signal=signal,
                     note=("Coverage + exclusions. Non-'ok' amount flags and "
                           "'unresolved_records' are reported by design — the twin "
                           "measures its own gaps rather than hiding them."))
