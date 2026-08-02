"""Bulk RPO backfill cez Ekosystém RPO V2 sync API (nahrádza pomalý statistics.sk).

Anonymný change-feed → staging DB, potom --merge do hlavnej `rpo_entity`. Resume je
cez CELÚ next-URL (feed je radený podľa actualized_at, nie id — samotný last_id
nestačí). Píše LEN staging (nedrží zámok hlavnej). Rešpektuje 60 req/min.

Merge politika (fidelita + provenancia):
  * NOVÉ rpo_id (nie sú v hlavnej) → INSERT ako 'mirrored' (subjekt + child).
  * EXISTUJÚCE rpo_id → NEPREPISUJÚ sa (statistics.sk 'observed' má prednosť); len
    GAP-FILL esa2010, kde v hlavnej chýba. Nikdy nedegraduje observed→mirrored.

    python scripts/sync_rpo_ekosystem.py               # bulk do staging (resumable)
    python scripts/sync_rpo_ekosystem.py --limit 5000  # ohraničený beh (test)
    python scripts/sync_rpo_ekosystem.py --status
    python scripts/sync_rpo_ekosystem.py --merge        # staging -> hlavná (krátky zámok)
"""
from __future__ import annotations
import argparse
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import duckdb

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from connectors import rpo_ekosystem as ek           # noqa: E402

DB = "data/fineco.duckdb"
STAGE = "data/rpo_ekosystem.duckdb"
SCHEMA = ROOT / "schema" / "entity_v0.sql"
MIN_INTERVAL = 60.0 / ek.RATE_LIMIT_PER_MIN + 0.05    # ~1,05 s/request (60/min slušne)
CHILD_TABLES = [t for t in ek.SUBJECT_TABLES if t != "rpo_entity"]

PROGRESS_DDL = """CREATE TABLE IF NOT EXISTS ek_sync_progress (
    id INTEGER PRIMARY KEY, next_url VARCHAR, n_loaded BIGINT, updated_at TIMESTAMP)"""


def _get_cursor(stage) -> tuple[str, int]:
    r = stage.execute("SELECT next_url, n_loaded FROM ek_sync_progress "
                      "WHERE id = 1").fetchone()
    return (r[0], r[1]) if r else (None, 0)


def _set_cursor(stage, next_url, n_loaded) -> None:
    stage.execute("INSERT OR REPLACE INTO ek_sync_progress "
                  "(id, next_url, n_loaded, updated_at) VALUES (1, ?, ?, now())",
                  [next_url, n_loaded])


def harvest(limit: int | None, fetcher=ek.default_fetcher) -> None:
    stage = duckdb.connect(STAGE)
    stage.execute(SCHEMA.read_text(encoding="utf-8"))
    stage.execute(PROGRESS_DDL)
    stored_url, n_loaded = _get_cursor(stage)
    start_n = n_loaded
    print(f"# Ekosystém RPO bulk → staging {STAGE} (anonymne, resumable)")
    print(f"#   resume od n_loaded={n_loaded:,}; pace ~{MIN_INTERVAL:.2f}s/req")
    for records, nxt, meta in ek.iter_sync(fetcher, start_url=stored_url, limit=limit):
        t0 = time.time()
        fetched = datetime.now(timezone.utc)
        for rec in records:
            oid = rec.get("id") or (rec.get("data") or {}).get("id")
            ek.load_org(stage, ek.parse_org(rec), oid, fetched)
        n_loaded += len(records)
        _set_cursor(stage, nxt, n_loaded)             # checkpoint = celá next-URL
        if n_loaded // 5000 != (n_loaded - len(records)) // 5000:
            print(f"  {n_loaded:,} načítaných · rate zvyšok {meta.get('remaining')}")
        _rate_wait(meta, t0)                           # ~60/min slušne k API
    total = stage.execute("SELECT COUNT(*) FROM rpo_entity").fetchone()[0]
    stage.close()
    print(f"# hotovo tento beh. staging rpo_entity spolu {total:,}. Potom: --merge")


def _rate_wait(meta, t0) -> None:
    rem, reset = meta.get("remaining"), meta.get("reset")
    if rem is not None and rem <= 1 and reset:
        wait = max(0.0, reset - time.time()) + 0.5
        print(f"  rate-limit vyčerpaný → pauza {wait:.0f}s do resetu")
        time.sleep(wait)
    else:
        time.sleep(max(0.0, MIN_INTERVAL - (time.time() - t0)))


# ---- merge (zdieľané SQL builders — testované) ------------------------------
def new_ids_sql(src_entity: str) -> str:
    """rpo_id zo staging, ktoré ešte NIE sú v hlavnej rpo_entity (nové subjekty)."""
    return (f"SELECT rpo_id FROM {src_entity} "
            f"WHERE rpo_id NOT IN (SELECT rpo_id FROM rpo_entity)")


def gapfill_esa_sql(src_entity: str) -> str:
    """Doplň esa2010 na EXISTUJÚCICH riadkoch, kde v hlavnej chýba — bez dotyku
    provenancie (observed ostáva observed). Nikdy neprepisuje vyplnené."""
    return (f"UPDATE rpo_entity AS m "
            f"SET esa2010_code = s.esa2010_code, esa2010_name = s.esa2010_name "
            f"FROM {src_entity} AS s "
            f"WHERE s.rpo_id = m.rpo_id "
            f"  AND m.esa2010_code IS NULL AND s.esa2010_code IS NOT NULL")


def merge() -> None:
    if not Path(STAGE).exists():
        print("# žiadna staging DB — spusti harvest"); return
    c = duckdb.connect(DB)
    c.execute(SCHEMA.read_text(encoding="utf-8"))
    b_ent, b_esa = c.execute(
        "SELECT COUNT(*), COUNT(esa2010_code) FROM rpo_entity").fetchone()
    c.execute(f"ATTACH '{STAGE}' AS s (READ_ONLY)")
    # nové rpo_id vyrátaj PRED vložením (potom by sa 'existujúce' zmenili)
    c.execute("CREATE TEMP TABLE _new_ids AS " + new_ids_sql("s.rpo_entity"))
    for table in ("rpo_entity", *CHILD_TABLES):       # nové subjekty, POMENOVANÉ stĺpce (D-024)
        cols = ", ".join(r[1] for r in
                         c.execute(f"PRAGMA table_info('{table}')").fetchall())
        c.execute(f"INSERT INTO {table} ({cols}) SELECT {cols} FROM s.{table} "
                  f"WHERE rpo_id IN (SELECT rpo_id FROM _new_ids)")
    c.execute(gapfill_esa_sql("s.rpo_entity"))        # gap-fill esa na existujúcich
    new_n = c.execute("SELECT COUNT(*) FROM _new_ids").fetchone()[0]
    c.execute("DROP TABLE _new_ids")
    c.execute("DETACH s")
    a_ent, a_esa = c.execute(
        "SELECT COUNT(*), COUNT(esa2010_code) FROM rpo_entity").fetchone()
    c.close()
    print(f"# merge hotový. nových subjektov: {new_n:,}")
    print(f"#   rpo_entity {b_ent:,} → {a_ent:,} · s esa2010 {b_esa:,} → {a_esa:,}")


def status() -> None:
    if Path(DB).exists():
        c = duckdb.connect(DB, read_only=True)
        n, esa = c.execute("SELECT COUNT(*), COUNT(esa2010_code) FROM rpo_entity").fetchone()
        print(f"# hlavná DB: rpo_entity {n:,} · s esa2010 {esa:,}")
        c.close()
    if Path(STAGE).exists():
        s = duckdb.connect(STAGE, read_only=True)
        n = s.execute("SELECT COUNT(*) FROM rpo_entity").fetchone()[0]
        cur = s.execute("SELECT n_loaded FROM ek_sync_progress WHERE id=1").fetchone()
        print(f"# staging: rpo_entity {n:,} · načítaných {cur[0] if cur else 0:,}")
        s.close()
    else:
        print("# staging: žiadna — spusti harvest")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=None,
                    help="max záznamov tento beh (default: celý register)")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--merge", action="store_true")
    a = ap.parse_args()
    status() if a.status else merge() if a.merge else harvest(a.limit)


if __name__ == "__main__":
    main()
