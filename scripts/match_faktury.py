"""Resolve loaded invoices to CRZ contracts, then report the real hit rate.

    python scripts/match_faktury.py            # build links + report
    python scripts/match_faktury.py --report

Needs `faktura` in the main DB (run scripts/sync_faktury.py first). Until then it
says so and computes nothing — the whole point of the spike was to NOT quote a
match rate before there is one to measure.

Method fixed by the spike: pair (buyer+supplier IČO), amount+date tiebreak,
refuse when still ambiguous. engine/faktura_match.resolve() decides each row.
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine import faktura_match as fm            # noqa: E402

DB = "data/fineco.duckdb"
SCHEMA = Path(__file__).resolve().parents[1] / "schema" / "faktura_v0.sql"


def build(conn) -> None:
    conn.execute(SCHEMA.read_text(encoding="utf-8"))
    invoices = conn.execute("""
        SELECT faktura_uid, objednavatel_ico, dodavatel_ico, hodnota_eur,
               datum_uhrady FROM faktura
        WHERE dodavatel_ico IS NOT NULL AND objednavatel_ico IS NOT NULL
    """).df().to_dict("records")
    print(f"# resolving {len(invoices):,} invoices with both IČOs")

    now = datetime.now(timezone.utc).isoformat()
    conn.execute("DELETE FROM faktura_contract_link")
    cols = fm.link_columns()
    batch = []
    for inv in invoices:
        cand = conn.execute("""
            SELECT c.crz_id, c.amount_total, f.flag AS amount_flag, c.date_signed
            FROM crz_contract c
            LEFT JOIN crz_amount_flag f ON f.crz_id = c.crz_id
            WHERE (c.party1_ico = ? AND c.party2_ico = ?)
               OR (c.party1_ico = ? AND c.party2_ico = ?)""",
            [inv["objednavatel_ico"], inv["dodavatel_ico"],
             inv["dodavatel_ico"], inv["objednavatel_ico"]]).df().to_dict("records")
        r = fm.resolve(inv, cand)
        r["linked_at"] = now
        batch.append([r.get(c) for c in cols])
    conn.executemany(
        f"INSERT INTO faktura_contract_link ({','.join(cols)}) "
        f"VALUES ({','.join(['?'] * len(cols))})", batch)


def report(conn) -> None:
    try:
        rows = conn.execute("""SELECT method, COUNT(*), AVG(confidence)
            FROM faktura_contract_link GROUP BY 1 ORDER BY 2 DESC""").fetchall()
    except duckdb.CatalogException:
        print("# no links yet — run without --report")
        return
    tot = sum(n for _, n, _ in rows)
    if not tot:
        print("# no invoices linked")
        return
    linked = sum(n for m, n, _ in rows if m != "none")
    print("# payment -> contract linkage (MEASURED, not projected)")
    for m, n, conf in rows:
        c = f" avg conf {conf:.2f}" if conf else ""
        print(f"    {m:20} {n:>7,} ({n / tot:.0%}){c}")
    print(f"#   linked to a contract: {linked:,}/{tot:,} = {linked / tot:.0%}; "
          f"the rest are stated non-answers, not guesses")


def measure(conn) -> None:
    """Read-only. Compute the payment->contract match distribution set-based,
    overall and PER PUBLISHER, without persisting anything. Mirrors fm.resolve():
    pair-unique links, amount+date tiebreak on multi-contract pairs, refuse when
    still ambiguous. Publishers with no payment date (Úrad MF SR) degrade
    gracefully — the date half of the tiebreak is simply skipped."""
    # Normalized pair key turns the OR-join into an equality join and lets us
    # pre-filter 5.7M contracts down to only the party-pairs that appear in
    # invoices — the naive OR-join materialized too much and OOM'd.
    conn.execute("""
      CREATE OR REPLACE TEMP TABLE _invp AS
      SELECT DISTINCT least(objednavatel_ico, dodavatel_ico) AS a,
                      greatest(objednavatel_ico, dodavatel_ico) AS b
      FROM faktura
      WHERE dodavatel_ico IS NOT NULL AND objednavatel_ico IS NOT NULL""")
    conn.execute("""
      CREATE OR REPLACE TEMP TABLE _cp AS
      SELECT least(c.party1_ico, c.party2_ico) AS a,
             greatest(c.party1_ico, c.party2_ico) AS b,
             c.amount_total, c.date_signed, g.flag AS amount_flag
      FROM crz_contract c
      LEFT JOIN crz_amount_flag g ON g.crz_id = c.crz_id
      WHERE c.party1_ico IS NOT NULL AND c.party2_ico IS NOT NULL
        AND EXISTS (SELECT 1 FROM _invp p
                    WHERE p.a = least(c.party1_ico, c.party2_ico)
                      AND p.b = greatest(c.party1_ico, c.party2_ico))""")
    conn.execute("""
      CREATE OR REPLACE TEMP TABLE _m AS
      WITH inv AS (
        SELECT faktura_uid, objednavatel_ico,
               least(objednavatel_ico, dodavatel_ico) AS a,
               greatest(objednavatel_ico, dodavatel_ico) AS b,
               hodnota_eur, datum_uhrady
        FROM faktura
        WHERE dodavatel_ico IS NOT NULL AND objednavatel_ico IS NOT NULL),
      j AS (
        SELECT i.faktura_uid, i.objednavatel_ico,
          COUNT(c.a) AS n_all,
          COUNT(c.a) FILTER (
            WHERE (c.amount_flag IS NULL OR c.amount_flag = 'ok')
              AND NOT (c.date_signed IS NOT NULL AND i.datum_uhrady IS NOT NULL
                       AND c.date_signed > i.datum_uhrady)
              AND NOT (i.hodnota_eur IS NOT NULL AND c.amount_total IS NOT NULL
                       AND c.amount_total > 0
                       AND i.hodnota_eur > c.amount_total * 1.01)
          ) AS n_viable
        FROM inv i LEFT JOIN _cp c ON c.a = i.a AND c.b = i.b
        GROUP BY 1, 2)
      SELECT faktura_uid, objednavatel_ico,
        CASE WHEN n_all = 0 THEN 'none_no_contract'
             WHEN n_all = 1 THEN 'pair_unique'
             WHEN n_viable = 1 THEN 'pair_amount_date'
             ELSE 'none_ambiguous' END AS method
      FROM j""")

    def block(where, params):
        rows = conn.execute(f"""SELECT method, COUNT(*) FROM _m {where}
            GROUP BY 1 ORDER BY 2 DESC""", params).fetchall()
        tot = sum(n for _, n in rows)
        linked = sum(n for m, n in rows if m.startswith("pair"))
        return tot, linked, dict(rows)

    tot, linked, dist = block("", [])
    print(f"# payment -> contract linkage, MEASURED read-only on {tot:,} invoices")
    for m in ("pair_unique", "pair_amount_date", "none_no_contract", "none_ambiguous"):
        n = dist.get(m, 0)
        print(f"    {m:18} {n:>7,} ({n / tot:.0%})")
    print(f"#   LINKED with evidence: {linked:,}/{tot:,} = {linked / tot:.0%}")
    print(f"#   (none_no_contract is often CORRECT — a body pays parties it has no")
    print(f"#    procurement contract with; none_ambiguous is a genuine refusal)")

    print("\n# per publisher (is ŠP's low rate pathological or the norm?):")
    pubs = conn.execute("""SELECT objednavatel_ico, COUNT(*) n FROM _m
        GROUP BY 1 ORDER BY 2 DESC LIMIT 12""").fetchall()
    names = dict(conn.execute("""SELECT objednavatel_ico, MAX(objednavatel_nazov)
        FROM faktura WHERE objednavatel_nazov IS NOT NULL GROUP BY 1""").fetchall())
    for ico, n in pubs:
        _, lk, _ = block("WHERE objednavatel_ico = ?", [ico])
        nm = (names.get(ico) or f"IČO {ico}")[:34]
        print(f"    {nm:34} {lk:>6,}/{n:<6,} linked = {lk / n:.0%}")


def main() -> None:
    only = "--report" in sys.argv or "--measure" in sys.argv
    conn = duckdb.connect(DB, read_only=only)
    if "faktura" not in {r[0] for r in conn.execute("SHOW TABLES").fetchall()}:
        print("# `faktura` not loaded — run scripts/sync_faktury.py first. "
              "No match rate exists to report until then.")
        return
    if "--measure" in sys.argv:
        measure(conn)
        return
    if not only:
        build(conn)
    report(conn)


if __name__ == "__main__":
    main()
