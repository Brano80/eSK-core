"""Mine amendment links out of CRZ's own `ref` field. No network.

`ref` is a free-text pointer a publisher may put on a record to name the
contract it relates to. It is populated on ~1.2% of records and holds sometimes
a crz_id, sometimes a contract_number. This module turns the resolvable part
into `crz_dodatok` and records the rest as unresolved, so the unmatched mass is
visible instead of implied.

Deliberately absent: `amount_effective`. See schema/dodatok_v0.sql and D-013 —
the child amount does not carry one consistent meaning, and that has to be
measured on these pairs before any formula is written.

Set-based SQL throughout (crz_contract is 5.7M rows).

Publisher scoping is not cosmetic. Measured 2026-07-21: matching `ref` to
contract_number across the whole register leaves 7,708 ambiguous rows; scoping
the match to the same `party1_ico` leaves 295. Contract numbers are only unique
within a publisher.
"""
from __future__ import annotations

from pathlib import Path

CONF = {"ref_id": 0.95, "ref_number_publisher": 0.90}   # never 1.0


def init_schema(conn, schema_sql_path) -> None:
    conn.execute(Path(schema_sql_path).read_text(encoding="utf-8"))


def build_dodatok_links(conn) -> dict:
    """Rebuildable, idempotent. Returns counts by method and by reject reason."""
    conn.execute("DELETE FROM crz_dodatok")
    conn.execute("DELETE FROM crz_dodatok_unresolved")

    conn.execute("""
      CREATE OR REPLACE TEMP TABLE _src AS
      SELECT crz_id, party1_ico, trim(ref) AS ref, subject,
             amount_total, date_signed
      FROM crz_contract
      WHERE ref IS NOT NULL AND trim(ref) <> ''""")

    # 1) ref holds a crz_id outright — strongest, no ambiguity possible
    conn.execute("""
      CREATE OR REPLACE TEMP TABLE _by_id AS
      SELECT s.crz_id, TRY_CAST(s.ref AS BIGINT) AS parent_crz_id
      FROM _src s
      WHERE TRY_CAST(s.ref AS BIGINT) IS NOT NULL
        AND TRY_CAST(s.ref AS BIGINT) <> s.crz_id
        AND EXISTS (SELECT 1 FROM crz_contract p
                    WHERE p.crz_id = TRY_CAST(s.ref AS BIGINT))""")

    # 2) ref holds a contract_number — SCOPED TO THE SAME PUBLISHER
    conn.execute("""
      CREATE OR REPLACE TEMP TABLE _by_num AS
      SELECT crz_id, max(parent_crz_id) AS parent_crz_id, COUNT(*) AS n_cand
      FROM (SELECT s.crz_id, p.crz_id AS parent_crz_id
            FROM _src s
            JOIN crz_contract p
              ON p.contract_number = s.ref
             AND p.party1_ico IS NOT DISTINCT FROM s.party1_ico
             AND p.crz_id <> s.crz_id
            WHERE s.crz_id NOT IN (SELECT crz_id FROM _by_id))
      GROUP BY crz_id""")

    conn.execute(f"""
      INSERT INTO crz_dodatok
        (dodatok_crz_id, parent_crz_id, method, confidence, evidence,
         publisher_ico, child_subject, child_amount, child_signed,
         parent_amount, parent_signed, resolved_at, provenance)
        SELECT s.crz_id, l.parent_crz_id, l.method, l.conf,
             'ref=' || s.ref || ' -> ' || l.method,
             s.party1_ico, s.subject, s.amount_total, s.date_signed,
             p.amount_total, p.date_signed, now(), 'observed'
      FROM _src s
      JOIN (SELECT crz_id, parent_crz_id, 'ref_id' AS method,
                   {CONF['ref_id']} AS conf FROM _by_id
            UNION ALL BY NAME
            SELECT crz_id, parent_crz_id, 'ref_number_publisher' AS method,
                   {CONF['ref_number_publisher']} AS conf
            FROM _by_num WHERE n_cand = 1) l ON l.crz_id = s.crz_id
      JOIN crz_contract p ON p.crz_id = l.parent_crz_id""")

    conn.execute("""
      INSERT INTO crz_dodatok_unresolved
        (dodatok_crz_id, ref_raw, reason, note, resolved_at)
        SELECT s.crz_id, s.ref,
             CASE WHEN TRY_CAST(s.ref AS BIGINT) = s.crz_id
                       OR s.ref = (SELECT contract_number FROM crz_contract c
                                   WHERE c.crz_id = s.crz_id)
                    THEN 'self_reference'
                  WHEN n.n_cand > 1 THEN 'ambiguous'
                  ELSE 'no_candidate' END,
             CASE WHEN n.n_cand > 1
                  THEN n.n_cand || ' contracts share this number for the publisher'
                  ELSE NULL END,
             now()
      FROM _src s LEFT JOIN _by_num n ON n.crz_id = s.crz_id
      WHERE s.crz_id NOT IN (SELECT dodatok_crz_id FROM crz_dodatok)""")

    for t in ("_src", "_by_id", "_by_num"):
        conn.execute(f"DROP TABLE IF EXISTS {t}")
    return link_stats(conn)


def link_stats(conn) -> dict:
    """The coverage number this table must always be able to state."""
    out = {"by_method": dict(conn.execute(
        "SELECT method, COUNT(*) FROM crz_dodatok GROUP BY 1").fetchall()),
        "unresolved": dict(conn.execute(
            "SELECT reason, COUNT(*) FROM crz_dodatok_unresolved GROUP BY 1"
        ).fetchall())}
    ok = sum(out["by_method"].values())
    bad = sum(out["unresolved"].values())
    out["resolved"], out["rejected"] = ok, bad
    out["coverage_of_ref"] = ok / (ok + bad) if ok + bad else None
    return out


# ---------------------------------------------------------------------------
# Value semantics (D-013/D-017). Measured on 109 scraped contracts 2026-07-22.
#
# The page's "Celková čiastka" is a CANDIDATE answer, not a trusted one. These
# rules do not compute it — they check whether we can EXPLAIN how it was formed.
# If nothing explains it, the number is refused rather than used. Distribution:
#
#     delta                49%   celkova = dohodnuta + SUM(dodatky)
#     restatement           8%   celkova = the last non-zero amendment
#     amounts_undisclosed   5%   every amendment published as 0,00 EUR
#     not_recomputed        1%   celkova = dohodnuta; the amendment is not in it
#     (combinations)        3%
#     UNEXPLAINED          34%
#
# A fifth candidate — "celkova equals the LARGEST amendment" — would explain ~10
# more, and is deliberately excluded: it has no mechanism story, and fitting
# rules until the number rises is how you end up publishing a wrong total.
VALUE_RULES = ("delta", "restatement", "not_recomputed", "amounts_undisclosed")
VALUE_CONF = {"delta": 0.95, "restatement": 0.90}
VALUE_EPS = 1.0          # 1 EUR; a sweep 0.02 -> 0.1% relative moved only 5 of 109


def explain_value(base, amounts, celkova, eps: float = VALUE_EPS) -> list[str]:
    """Which rules, if any, account for this contract's published total."""
    hits, amounts = [], list(amounts or [])
    nz = [a for a in amounts if a]
    if base is not None and celkova is not None:
        if abs(celkova - (base + sum(a or 0 for a in amounts))) <= eps:
            hits.append("delta")
        if abs(celkova - base) <= eps and nz:
            hits.append("not_recomputed")
    if nz and celkova is not None and abs(celkova - nz[-1]) <= eps:
        hits.append("restatement")
    if amounts and not nz:
        hits.append("amounts_undisclosed")
    return hits


def amount_effective(base, amounts, celkova, eps: float = VALUE_EPS):
    """-> (value, rule, confidence). value is None when the total is NOT trusted.

    Refusal is the point. `not_recomputed` and `amounts_undisclosed` are
    *explanations*, not answers: in both, the published total demonstrably does
    not carry the amendments, so the effective value is unknown and saying so is
    the only honest output. Confidence is never 1.0 — the rule is inferred."""
    hits = explain_value(base, amounts, celkova, eps)
    trusted = [h for h in hits if h in VALUE_CONF]
    if not trusted:
        return None, ("+".join(hits) if hits else None), None
    rule = "+".join(sorted(hits))
    return celkova, rule, max(VALUE_CONF[h] for h in trusted)


def classify_scraped(conn) -> dict:
    """Annotate every scraped contract with the rule that explains its total.

    Kept in the engine, not the connector: the connector's job is to record what
    the page says, and deciding what a number MEANS is a separate step that can be
    re-run when the rules change, without refetching anything."""
    rows = conn.execute("""SELECT crz_id, zmluvne_dohodnuta, celkova
                           FROM crz_contract_page WHERE n_dodatkov > 0""").fetchall()
    from collections import Counter
    tally = Counter()
    for cid, base, celkova in rows:
        amounts = [r[0] for r in conn.execute(
            "SELECT amount_eur FROM crz_dodatok_page WHERE parent_crz_id = ? "
            "ORDER BY poradie", [cid]).fetchall()]
        value, rule, conf = amount_effective(base, amounts, celkova)
        conn.execute("UPDATE crz_contract_page SET value_rule = ?, value_eur = ?, "
                     "value_confidence = ? WHERE crz_id = ?", [rule, value, conf, cid])
        tally[rule or "UNEXPLAINED"] += 1
    conn.execute("UPDATE crz_contract_page SET value_rule = 'no_amendments', "
                 "value_eur = celkova, value_confidence = 0.95 "
                 "WHERE n_dodatkov = 0 AND celkova IS NOT NULL")
    return dict(tally)
