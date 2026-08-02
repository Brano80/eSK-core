"""Backfill the RPO mirror for every IČO the contract register mentions.

The single largest correctness lever left. We hold 35,251 register records; CRZ
mentions 362,691 IČOs we do not have, and those account for **1,777,590
unresolved party mentions** — mentions that carry a perfectly good identifier and
still reach no entity, purely because the mirror is thin.

Three properties this run must have, and one it must NOT:

  * **Value-ordered.** Targets are fetched most-mentioned first. The tail is long
    and flat: the top 10,000 IČOs cover 40 % of the blocked mentions, the top
    50,000 cover 68 %. Useful output starts within hours, not days.
  * **Resumable.** Every target's outcome is recorded before the next fetch, so
    an interrupted run continues where it stopped and never refetches.
  * **Lock-free.** It writes to its OWN database (data/rpo_backfill.duckdb), so a
    multi-day crawl never holds the single-writer lock on the main DB. `--merge`
    moves the result across in one short transaction.
  * NOT fast. ~0.5 s between calls by courtesy to a public API with no published
    rate limit. At roughly one search plus one entity fetch per IČO, the full set
    is on the order of four to five days. That is a deliberate trade: the register
    is a public good and we are a guest in it.

Usage (Windows):
    python scripts/backfill_rpo.py --plan        # snapshot the target list
    python scripts/backfill_rpo.py               # crawl (resumable, Ctrl-C safe)
    python scripts/backfill_rpo.py --limit 2000  # a bounded slice
    python scripts/backfill_rpo.py --status
    python scripts/backfill_rpo.py --merge       # staging -> main, then rebuild
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from connectors import rpo                       # noqa: E402
from entity.resolve import sql_norm_ico          # noqa: E402

DB = "data/fineco.duckdb"
STAGE = "data/rpo_backfill.duckdb"
RAW = Path("data/raw/rpo")
TABLES = ("rpo_entity", "rpo_entity_name", "rpo_entity_identifier",
          "rpo_entity_address", "rpo_entity_legal_form", "rpo_entity_activity",
          "rpo_role", "rpo_equity", "rpo_deposit", "rpo_lineage", "rpo_raw")

PROGRESS = """
CREATE TABLE IF NOT EXISTS rpo_backfill_target (
    ico        VARCHAR PRIMARY KEY,
    mentions   BIGINT NOT NULL,      -- blocked party mentions, the priority key
    status     VARCHAR,              -- NULL = pending | ok | not_found | error
    n_records  INTEGER,
    last_error VARCHAR,
    done_at    TIMESTAMP
);
"""


def _stage(read_only: bool = False):
    c = duckdb.connect(STAGE, read_only=read_only)
    if not read_only:
        c.execute((ROOT / "schema" / "entity_v0.sql").read_text(encoding="utf-8"))
        c.execute(PROGRESS)
    return c


def plan() -> None:
    """Snapshot the target list from the main DB, ordered by how much it unblocks.

    Read-only on main and done once, so the crawl never touches the live database
    and the order stays stable across restarts."""
    c = _stage()
    main = duckdb.connect(DB, read_only=True)
    rows = main.execute("""
        SELECT key_tried, COUNT(*) AS mentions
        FROM er_unresolved
        WHERE reason = 'ico_no_candidate' AND key_tried IS NOT NULL
        GROUP BY 1 ORDER BY 2 DESC""").fetchall()
    have = {r[0] for r in main.execute(
        "SELECT DISTINCT " + sql_norm_ico('ico') + " "
        "FROM rpo_entity WHERE ico IS NOT NULL").fetchall()}
    todo = [(i, n) for i, n in rows if i not in have]
    c.executemany("INSERT OR IGNORE INTO rpo_backfill_target (ico, mentions) "
                  "VALUES (?, ?)", todo)
    tot = sum(n for _, n in todo)
    print(f"# planned {len(todo):,} IČOs unblocking {tot:,} party mentions")
    for cut in (1000, 10000, 50000):
        run = sum(n for _, n in todo[:cut])
        print(f"    first {cut:>6,} -> {run:>9,} mentions ({run / tot:.0%})")


def status() -> None:
    c = _stage(read_only=True)
    rows = c.execute("""SELECT COALESCE(status, 'pending') s, COUNT(*),
        SUM(mentions) FROM rpo_backfill_target GROUP BY 1 ORDER BY 2 DESC""").fetchall()
    if not rows:
        print("# no plan yet — run --plan")
        return
    tot = sum(r[1] for r in rows)
    for s, n, m in rows:
        print(f"    {s:<10} {n:>8,} IČOs ({n / tot:>4.0%})  {m or 0:>10,} mentions")
    done = sum(n for s, n, _ in rows if s != "pending")
    print(f"#   {done:,}/{tot:,} done")
    for t in ("rpo_entity", "rpo_entity_name", "rpo_role"):
        print(f"    staged {t:<20} {c.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]:>9,}")


def crawl(limit: int | None, pace: float) -> None:
    c = _stage()
    RAW.mkdir(parents=True, exist_ok=True)
    todo = c.execute("""SELECT ico, mentions FROM rpo_backfill_target
        WHERE status IS NULL ORDER BY mentions DESC""" +
        (f" LIMIT {int(limit)}" if limit else "")).fetchall()
    if not todo:
        print("# nothing pending — run --plan, or the crawl is complete")
        return
    print(f"# {len(todo):,} IČOs to fetch, most-mentioned first "
          f"(~{len(todo) * pace * 2 / 3600:.1f} h at {pace}s/call)")
    t0, done, recs = time.monotonic(), 0, 0
    for ico, mentions in todo:
        st, n, err = "ok", 0, None
        try:
            results, _ = rpo.search(identifier=ico, raw_dir=RAW)
            if not results:
                st = "not_found"          # a real answer: the register has no such id
            for rec in results:
                detail, dmeta = rpo.get_entity(rec["id"], raw_dir=RAW,
                                               show_historical=False)
                rpo.load_entity(c, rpo.parse_entity(detail), dmeta)
                n += 1
        except KeyboardInterrupt:
            print(f"\n# stopped after {done:,}; rerun to continue")
            break
        except Exception as e:                            # log-and-continue
            st, err = "error", f"{type(e).__name__}: {e}"[:300]
        c.execute("""UPDATE rpo_backfill_target
            SET status = ?, n_records = ?, last_error = ?, done_at = now()
            WHERE ico = ?""", [st, n, err, ico])
        done, recs = done + 1, recs + n
        if done % 100 == 0:
            rate = (time.monotonic() - t0) / done
            print(f"  {done:,}/{len(todo):,}  +{recs:,} records  "
                  f"ETA {rate * (len(todo) - done) / 3600:.1f} h")
        time.sleep(pace)
    print(f"# done {done:,} IČOs, {recs:,} records staged")


def merge() -> None:
    """Staging -> main in one short transaction, then rebuild the entity layer.

    Named columns everywhere (D-024): these tables gain fields over time, and a
    positional INSERT would silently write into the wrong one."""
    c = duckdb.connect(DB)
    c.execute(f"ATTACH '{STAGE}' AS s (READ_ONLY)")
    for t in TABLES:
        cols = [r[1] for r in c.execute(f"PRAGMA table_info('{t}')").fetchall()]
        scols = {r[1] for r in c.execute(f"PRAGMA table_info('s.{t}')").fetchall()}
        shared = [x for x in cols if x in scols]
        key = "rpo_id"
        before = c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        if key in shared:
            c.execute(f"DELETE FROM {t} WHERE {key} IN (SELECT {key} FROM s.{t})")
        c.execute(f"INSERT INTO {t} ({', '.join(shared)}) "
                  f"SELECT {', '.join(shared)} FROM s.{t}")
        after = c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        print(f"    {t:<24} {before:>9,} -> {after:>9,}  (+{after - before:,})")
    c.execute("DETACH s")
    print("# rebuild the entity layer next: python scripts/rebuild_identity.py")


def main() -> None:
    a = argparse.ArgumentParser()
    a.add_argument("--plan", action="store_true")
    a.add_argument("--status", action="store_true")
    a.add_argument("--merge", action="store_true")
    a.add_argument("--limit", type=int)
    a.add_argument("--pace", type=float, default=0.5)
    n = a.parse_args()
    if n.plan:
        plan()
    elif n.status:
        status()
    elif n.merge:
        merge()
    else:
        crawl(n.limit, n.pace)


if __name__ == "__main__":
    main()
