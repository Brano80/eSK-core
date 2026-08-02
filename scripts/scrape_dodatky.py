"""Scrape contract-page amendments, value head first. Resumable, polite.

    python scripts/scrape_dodatky.py --limit 500          # scrape into staging
    python scripts/scrape_dodatky.py --limit 500 --pace 2.5
    python scripts/scrape_dodatky.py --merge              # staging -> main DB
    python scripts/scrape_dodatky.py --status

Two rules shape this script.

1. It NEVER holds the main DB's write lock. crz.gov.sk permits ~1 request / 2 s,
   so a meaningful run takes days; holding the single writer that long would block
   the daily refresh. Scraped rows go to `data/dodatky_scrape.duckdb`; `--merge`
   is a separate, short transaction against the main DB.
2. It is resumable by construction: anything already in `crz_page_raw` is skipped,
   so it can be killed and restarted at any point without losing or re-fetching.

Targets are ranked by contract value through the amount gate — the gap matters
most where the money is, and the full register at this pace is not the first run.
"""
from __future__ import annotations

import argparse
import sys
import time
import urllib.error
from pathlib import Path

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from connectors import crz_dodatky as cd          # noqa: E402
from engine import dodatky as dd                  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
MAIN = "data/fineco.duckdb"
STAGE = "data/dodatky_scrape.duckdb"
SCHEMA = ROOT / "schema" / "dodatok_page_v0.sql"
ERR = Path("data/raw/dodatky_errors.txt")
MAX_CONSECUTIVE_ERRORS = 5          # crz.gov.sk issues hour-long blocks


# Target strategies. Measured 2026-07-22 on the first 25: `value` yields a 5%
# amendment rate (the top of the register is framework and railway contracts,
# which are not where amendments live), so it is NOT the strategy for filling the
# engine — see D-019.
STRATEGIES = {
    # Contracts whose running total ALREADY moved by their last emission, so they
    # are KNOWN to have been amended. Only 4,569 exist (0.1%): this finds only
    # amendments that predate the last dump, which is why it is a floor and not a
    # detector for the gap.
    "moved": """
        SELECT crz_id, amount_total, party2_name FROM crz_contract
        WHERE amount_contract IS NOT NULL AND amount_total IS NOT NULL
          AND abs(amount_total - amount_contract) > 0.01
        ORDER BY amount_total DESC LIMIT ?""",
    # Value head, gated. Kept for the engine's big-money coverage.
    "value": """
        SELECT c.crz_id, c.amount_total, c.party2_name
        FROM crz_contract c
        JOIN crz_amount_flag f ON f.crz_id = c.crz_id AND f.flag = 'ok'
        WHERE c.amount_total IS NOT NULL
        ORDER BY c.amount_total DESC LIMIT ?""",
    # Random sample for MEASURING what share of the register is amended at all
    # (docs/dodatky-gap.md §Method). `hash(crz_id)` is a deterministic pseudo-random
    # order, so a bigger run is a superset of a smaller one and the draw is
    # reproducible.
    #
    # STRATUM, stated because it is a choice and every rate quoted from this
    # sample inherits it: contracts passing the amount gate. No value floor — a
    # floor is what turned the first measurement into a value-biased one, and the
    # question here is about the register, not about big contracts.
    "sample": """
        SELECT c.crz_id, c.amount_total, c.party2_name
        FROM crz_contract c
        JOIN crz_amount_flag f ON f.crz_id = c.crz_id AND f.flag = 'ok'
        ORDER BY hash(c.crz_id) LIMIT ?""",
}


def targets(limit: int, skip: set[int], strategy: str = "moved") -> list[tuple]:
    """Read-only on the main DB so a long run never blocks the daily refresh."""
    con = duckdb.connect(MAIN, read_only=True)
    try:
        rows = con.execute(STRATEGIES[strategy],
                           [limit * 3 + len(skip)]).fetchall()
    except duckdb.CatalogException:            # amount gate not built yet
        rows = con.execute(STRATEGIES["moved"],
                           [limit * 3 + len(skip)]).fetchall()
    finally:
        con.close()
    return [r for r in rows if r[0] not in skip][:limit]


def open_stage():
    c = duckdb.connect(STAGE)
    cd.init_schema(c, SCHEMA)
    # Everything scraped before strategy tracking existed came from `value` and
    # `moved`, both ORDER BY amount_total DESC. Labelled coarsely and honestly:
    # the two cannot be told apart after the fact, and neither is a random draw.
    c.execute("UPDATE crz_contract_page SET strategy = 'pre_sample_value_ordered' "
              "WHERE strategy IS NULL")
    return c


def scrape(limit: int, pace: float, strategy: str = "moved") -> None:
    stage = open_stage()
    done = {r[0] for r in stage.execute("SELECT crz_id FROM crz_page_raw").fetchall()}
    gone = {r[0] for r in stage.execute(
        "SELECT crz_id FROM crz_page_failed WHERE permanent").fetchall()}
    todo = targets(limit, done | gone, strategy)
    print(f"# strategy {strategy} | {len(done):,} scraped, {len(gone):,} permanently "
          f"gone | {len(todo):,} to fetch | ~{len(todo) * pace / 60:.0f} min")
    ERR.parent.mkdir(parents=True, exist_ok=True)

    n_dod = fails = consecutive = 0
    gone_now: list[int] = []
    t0 = time.monotonic()
    for i, (crz_id, amount, supplier) in enumerate(todo, 1):
        try:
            h = cd.sync_contract(stage, crz_id)
            stage.execute("UPDATE crz_contract_page SET strategy = "
                          "COALESCE(strategy, ?) WHERE crz_id = ?", [strategy, crz_id])
            consecutive = 0
            n_dod += h["n_dodatkov"] or 0
            if h["n_dodatkov"] and not h["reconciles"]:
                # NOT necessarily broken — the delta rule simply is not the one in
                # play. classify_scraped() decides; this is only a running hint.
                print(f"  ~ {crz_id} delta does not hold, residual "
                      f"{h['residual']:,.2f} — to be classified, not absorbed")
        except KeyboardInterrupt:
            print("\n# interrupted — staging is intact, rerun to resume")
            break
        except urllib.error.HTTPError as e:
            # 404/410 are permanent: the contract page does not exist. Record it
            # so every later run skips it instead of re-fetching forever (D-018).
            if e.code in (404, 410):
                stage.execute("DELETE FROM crz_page_failed WHERE crz_id = ?", [crz_id])
                stage.execute("INSERT INTO crz_page_failed (crz_id, http_status, reason, permanent,"
                              " tried_at) VALUES (?,?,?,TRUE,now())",
                              [crz_id, e.code, str(e)])
                gone_now.append(crz_id)
            else:
                fails += 1
                consecutive += 1
                with ERR.open("a", encoding="utf-8") as f:
                    f.write(f"{crz_id}\t{type(e).__name__}: {e}\n")
        except Exception as e:
            fails += 1
            consecutive += 1
            with ERR.open("a", encoding="utf-8") as f:
                f.write(f"{crz_id}\t{type(e).__name__}: {e}\n")
            if consecutive >= MAX_CONSECUTIVE_ERRORS:
                print(f"# {consecutive} consecutive failures — stopping. "
                      "crz.gov.sk may have issued a block; resume later.")
                break
        if i % 25 == 0:
            el = time.monotonic() - t0
            print(f"  {i}/{len(todo)}  amendments {n_dod:,}  errors {fails}  "
                  f"ETA {(el / i) * (len(todo) - i) / 60:.0f} min")
        time.sleep(pace)
    print(f"# done: {n_dod:,} amendments over {i if todo else 0} contracts, "
          f"{fails} errors, {len(gone_now)} pages gone (404/410, will not retry)")
    print(f"# classifying: {dd.classify_scraped(stage)}")
    status(stage)


def merge() -> None:
    """Short transaction against the main DB. Safe to retry."""
    if not Path(STAGE).exists():
        print("# nothing staged")
        return
    try:
        main = duckdb.connect(MAIN)
    except duckdb.IOException as e:
        print(f"# main DB busy — try again later. {e}")
        return
    cd.init_schema(main, SCHEMA)
    main.execute(f"ATTACH '{STAGE}' AS s (READ_ONLY)")
    # (table, key used to replace existing rows). crz_dodatok_page is keyed on
    # the PARENT, not dodatok_crz_id — that column is nullable since D-023, and
    # deleting on a nullable key would leave the unlinked rows behind.
    # INSERT ... BY NAME, never positional: main and staging schemas can drift and
    # a positional insert silently writes into the wrong columns (D-024).
    for t, key in (("crz_page_raw", "crz_id"),
                   ("crz_contract_page", "crz_id"),
                   ("crz_dodatok_page", "parent_crz_id"),
                   ("crz_amended_index", "crz_id"),
                   ("crz_amended_progress", "period")):
        try:
            main.execute(f"DELETE FROM {t} WHERE {key} IN (SELECT {key} FROM s.{t})")
            main.execute(f"INSERT INTO {t} BY NAME SELECT * FROM s.{t}")
            n, = main.execute(f"SELECT COUNT(*) FROM {t}").fetchone()
            print(f"  {t}: {n:,} rows in main")
        except duckdb.CatalogException:
            print(f"  {t}: absent in staging — skipped")
    main.execute("DETACH s")


def _wilson(k: int, n: int) -> tuple[float, float]:
    """95% Wilson interval — honest at small n and near 0/1, unlike normal-approx."""
    if not n:
        return (0.0, 0.0)
    from math import sqrt
    z, p = 1.96, k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, c - h), min(1.0, c + h))


def sample_report() -> None:
    """Rates over the RANDOM sample only. Anything drawn by `value` or `moved` is
    value-ordered and cannot answer 'what share of the register is amended'."""
    if not Path(STAGE).exists():
        print("# no staging DB")
        return
    c = duckdb.connect(STAGE, read_only=True)
    try:
        n, amended = c.execute("""SELECT COUNT(*),
            COUNT(*) FILTER (WHERE n_dodatkov > 0)
            FROM crz_contract_page WHERE strategy = 'sample'""").fetchone()
    except duckdb.Error:
        print("# strategy tracking not applied yet — run any scrape once, it "
              "migrates the staging DB on open")
        return
    if not n:
        print("# no contracts drawn by --strategy sample yet")
        other, = c.execute("SELECT COUNT(*) FROM crz_contract_page "
                           "WHERE strategy IS DISTINCT FROM 'sample'").fetchone()
        print(f"#   ({other:,} contracts in staging came from value-ordered "
              "strategies and cannot be used for a rate)")
        return
    lo, hi = _wilson(amended, n)
    print("# RANDOM SAMPLE — stratum: contracts passing the amount gate "
          "(3,284,702 of 5,759,371 = 57.0% of the register)")
    print(f"#   n = {n:,}")
    print(f"#   have amendments: {amended:,} = {amended / n:.1%}  "
          f"(95% CI {lo:.1%}–{hi:.1%})")
    if amended:
        ok, = c.execute("""SELECT COUNT(*) FROM crz_contract_page
            WHERE strategy = 'sample' AND n_dodatkov > 0
              AND value_eur IS NOT NULL""").fetchone()
        l2, h2 = _wilson(ok, amended)
        print(f"#   of those, a TRUSTED value: {ok:,} = {ok / amended:.1%}  "
              f"(95% CI {l2:.1%}–{h2:.1%})")
        print("#   rule mix within the sample:")
        for rule, k in c.execute("""SELECT COALESCE(value_rule,'UNEXPLAINED'), COUNT(*)
            FROM crz_contract_page WHERE strategy = 'sample' AND n_dodatkov > 0
            GROUP BY 1 ORDER BY 2 DESC""").fetchall():
            print(f"     {rule:28} {k:>5} ({k / amended:.0%})")
    print("#   Every rate above inherits the stratum. Say it when quoting them.")


def reparse() -> None:
    """Re-run the parser over the archived HTML. No network.

    This is what the raw-before-parse ledger is for: a parser or schema fix
    (D-023 dropped amendments that carried no link id) is repaired from disk in
    seconds instead of re-fetching thousands of pages at 2.5 s each."""
    if not Path(STAGE).exists():
        print("# no staging DB")
        return
    c = duckdb.connect(STAGE)
    cd.init_schema(c, SCHEMA, migrate=True)
    pages = c.execute("SELECT crz_id, body, url FROM crz_page_raw").fetchall()
    print(f"# reparsing {len(pages):,} archived pages")
    for cid, body, url in pages:
        parsed = cd.parse_contract_page(body, cid)
        parsed["header"]["page_url"] = url
        for d in parsed["dodatky"]:
            d["page_url"] = url
        cd.load(c, parsed)               # body omitted: the ledger already has it
    bad, = c.execute("""
        WITH s AS (SELECT parent_crz_id AS pid, COUNT(*) AS n
                   FROM crz_dodatok_page GROUP BY 1)
        SELECT COUNT(*) FROM crz_contract_page p LEFT JOIN s ON s.pid = p.crz_id
        WHERE p.n_dodatkov <> COALESCE(s.n, 0)""").fetchone()
    print(f"# done. header/rows disagreement on {bad} contracts (must be 0)")
    print(f"# classifying: {dd.classify_scraped(c)}")
    c.close()


def reset_gone() -> None:
    """Clear the permanent-failure ledger so those contracts are retried.

    Needed after D-022: every 404 recorded before 2026-07-22 came from trying only
    `/zmluva/<id>/`, and older contracts live at `/<id>/`. Those rows say "gone"
    when the contract was reachable all along, so they must not be trusted."""
    if not Path(STAGE).exists():
        print("# no staging DB")
        return
    c = duckdb.connect(STAGE)
    n, = c.execute("SELECT COUNT(*) FROM crz_page_failed").fetchone()
    c.execute("DELETE FROM crz_page_failed")
    c.close()
    print(f"# cleared {n:,} permanent-failure rows — they will be retried")


def status(conn=None) -> None:
    c = conn or (duckdb.connect(STAGE, read_only=True)
                 if Path(STAGE).exists() else None)
    if c is None:
        print("# no staging DB yet")
        return
    r = c.execute("""SELECT COUNT(*), COUNT(*) FILTER (WHERE n_dodatkov > 0),
        COALESCE(SUM(n_dodatkov),0), COUNT(*) FILTER (WHERE NOT reconciles),
        COALESCE(SUM(sum_dodatkov),0) FROM crz_contract_page""").fetchone()
    print(f"# contracts scraped {r[0]:,} | with amendments {r[1]:,} "
          f"({r[1] / r[0]:.1%})" if r[0] else "# nothing scraped yet")
    if r[0]:
        print(f"  amendments {r[2]:,} | value of amendments EUR {r[4]:,.2f}")
        try:
            rules = c.execute("""SELECT COALESCE(value_rule,'UNEXPLAINED'), COUNT(*)
                FROM crz_contract_page WHERE n_dodatkov > 0
                GROUP BY 1 ORDER BY 2 DESC""").fetchall()
            tot = sum(n for _, n in rules)
            print("  how each published total is explained:")
            for rule, n in rules:
                print(f"    {rule:28} {n:>5} ({n / tot:.0%})")
            ok, = c.execute("SELECT COUNT(*) FROM crz_contract_page "
                            "WHERE n_dodatkov > 0 AND value_eur IS NOT NULL").fetchone()
            print(f"  TRUSTED value on {ok:,}/{tot:,} ({ok / tot:.0%}); "
                  f"the rest get no number, not an estimate")
        except duckdb.Error:
            print(f"  (not classified yet — run --reparse)")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=200)
    ap.add_argument("--strategy", default="moved",
                    choices=sorted(STRATEGIES), help="moved = known-amended")
    ap.add_argument("--pace", type=float, default=2.0, help="seconds between requests")
    ap.add_argument("--merge", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--sample-report", action="store_true",
                    help="rates over the random sample only")
    ap.add_argument("--reparse", action="store_true",
                    help="re-parse archived HTML, no network")
    ap.add_argument("--reset-gone", action="store_true",
                    help="clear 404 ledger (needed after the D-022 URL fix)")
    a = ap.parse_args()
    if a.sample_report:
        sample_report()
    elif a.reparse:
        reparse()
    elif a.reset_gone:
        reset_gone()
    elif a.merge:
        merge()
    elif a.status:
        status()
    else:
        scrape(a.limit, a.pace, a.strategy)


if __name__ == "__main__":
    main()
