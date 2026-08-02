"""Detail back-harvest dátumov EU účtovných dokladov (D-064).

Bulk LIST endpoint ITMS `uctovneDoklady` dátumy NENESIE — datum_uhrady aj
datum_vyhotovenia sú LEN na detaile `/v2/uctovneDoklady/{id}`. Bez nich sa EU
príjmy nedajú priradiť roku (per-rok col identita, makro bond, temporálny as-of).
Owner directive: dotiahnuť REÁLNE pozorované dátumy (nie proxy), aj keď to trvá.

Vzor ako RPO backfill: ANONYMNE, RESUMOVATEĽNE, do VLASTNEJ staging DB (nedrží
zámok hlavnej), --merge presunie krátkym UPDATE-om do hlavnej. Resume je triviálny:
už stiahnuté itms_id sú v staging → preskočia sa. Beh na pozadí; ~374k dokladov.

    python scripts/harvest_eu_dates.py             # doťahuje do staging (resumable)
    python scripts/harvest_eu_dates.py --limit 500 # ohraničený beh (test)
    python scripts/harvest_eu_dates.py --status
    python scripts/harvest_eu_dates.py --merge      # staging -> hlavná DB (krátky zámok)
"""
from __future__ import annotations
import argparse
import sys
import time
from pathlib import Path

import duckdb

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from connectors import itms2014 as it              # noqa: E402

DB = "data/fineco.duckdb"
STAGE = "data/eu_dates.duckdb"
SCHEMA = ROOT / "schema" / "eu_fund_v0.sql"

STAGE_DDL = """CREATE TABLE IF NOT EXISTS eu_doc_date (
    itms_id           BIGINT PRIMARY KEY,
    datum_uhrady      DATE,
    datum_vyhotovenia DATE,
    fetched_at        TIMESTAMP NOT NULL
)"""


def _remaining_ids(main, stage) -> list:
    """itms_id z hlavnej DB, ktoré ešte NIE sú v staging (resume)."""
    done = {r[0] for r in stage.execute("SELECT itms_id FROM eu_doc_date").fetchall()}
    allids = [r[0] for r in main.execute(
        "SELECT itms_id FROM eu_payment_doc ORDER BY itms_id").fetchall()]
    return [i for i in allids if i not in done]


def harvest(limit: int | None, pace: float) -> None:
    if not Path(DB).exists():
        print(f"# hlavná DB {DB} neexistuje — najprv bulk odber (build_eu.py)"); return
    stage = duckdb.connect(STAGE)
    stage.execute(STAGE_DDL)
    main = duckdb.connect(DB, read_only=True)
    todo = _remaining_ids(main, stage)
    main.close()
    if limit:
        todo = todo[:limit]
    total = len(todo)
    print(f"# detail back-harvest dátumov → staging {STAGE} (anonymne, resumable)")
    print(f"#   {total:,} dokladov na dotiahnutie (zvyšok po resume), pace {pace}s")
    fetch = it.plain_fetcher()
    batch, got_u, got_v, errs, t0 = [], 0, 0, 0, time.time()
    for n, iid in enumerate(todo, 1):
        try:
            rec = fetch(it.doc_detail_url(iid))     # plná URL detailu (BASE + id)
        except Exception as e:
            errs += 1
            if errs <= 5:
                print(f"  ! {iid}: {type(e).__name__} — preskočené (skúsi sa znova)")
            continue
        row = it.parse_doc_detail(rec)
        row["itms_id"] = iid                        # istota: kľúč z hlavnej DB
        got_u += row["datum_uhrady"] is not None
        got_v += row["datum_vyhotovenia"] is not None
        batch.append(row)
        if len(batch) >= 200:
            it.load_rows(stage, "eu_doc_date", batch); batch = []
        if n % 2000 == 0:
            rate = n / max(time.time() - t0, 1e-9)
            print(f"  {n:,}/{total:,} · úhrada {got_u:,} · vyhotovenie {got_v:,} · "
                  f"chyby {errs} · {rate:.0f}/s")
        if pace:
            time.sleep(pace)
    if batch:
        it.load_rows(stage, "eu_doc_date", batch)
    done = stage.execute("SELECT COUNT(*) FROM eu_doc_date").fetchone()[0]
    stage.close()
    print(f"# hotovo tento beh: +{total - errs:,} · staging spolu {done:,} · "
          f"dátum úhrady {got_u:,} · dátum vyhotovenia {got_v:,} · chyby {errs}")
    print("# prerušené? spusti znova — pokračuje. Potom: --merge")


def _has_col(conn, table: str, col: str) -> bool:
    return any(r[1] == col for r in conn.execute(f"PRAGMA table_info('{table}')").fetchall())


def status() -> None:
    main = duckdb.connect(DB, read_only=True) if Path(DB).exists() else None
    if main:
        # datum_vyhotovenia pribúda až migráciou pri --merge; pred ňou ho hlavná DB
        # (z pred-D-064 bulk odberu) nemá — status nesmie na tom spadnúť.
        has_dv = _has_col(main, "eu_payment_doc", "datum_vyhotovenia")
        dv_sel = "COUNT(datum_vyhotovenia)" if has_dv else "0"
        tot, du, dv = main.execute(
            f"SELECT COUNT(*), COUNT(datum_uhrady), {dv_sel} "
            "FROM eu_payment_doc").fetchone()
        tail = f"s dátumom vyhotovenia {dv:,}" if has_dv else \
            "stĺpec datum_vyhotovenia ešte nie je (spusti raz --merge)"
        print(f"# hlavná DB: {tot:,} dokladov · s dátumom úhrady {du:,} · {tail}")
        main.close()
    if Path(STAGE).exists():
        s = duckdb.connect(STAGE, read_only=True)
        d = s.execute("SELECT COUNT(*), COUNT(datum_uhrady), COUNT(datum_vyhotovenia) "
                      "FROM eu_doc_date").fetchone()
        print(f"# staging:   {d[0]:,} stiahnutých · úhrada {d[1]:,} · vyhotovenie {d[2]:,}")
        s.close()
    else:
        print("# staging: žiadna — spusti harvest")


def merge_sql(src: str) -> str:
    """UPDATE hlavných dokladov dátumami zo staging relácie `src`. datum_uhrady
    cez COALESCE (nikdy neprepíše existujúci reálny dátum NULLom). Zdieľané so
    testom, aby sa logika nerozišla."""
    return (f"UPDATE eu_payment_doc AS d "
            f"SET datum_vyhotovenia = e.datum_vyhotovenia, "
            f"    datum_uhrady = COALESCE(e.datum_uhrady, d.datum_uhrady) "
            f"FROM {src} AS e WHERE e.itms_id = d.itms_id")


def merge() -> None:
    if not Path(STAGE).exists():
        print("# žiadna staging DB — spusti harvest"); return
    c = duckdb.connect(DB)
    c.execute(SCHEMA.read_text(encoding="utf-8"))    # zaručí stĺpec datum_vyhotovenia
    before = c.execute("SELECT COUNT(datum_uhrady), COUNT(datum_vyhotovenia) "
                       "FROM eu_payment_doc").fetchone()
    c.execute(f"ATTACH '{STAGE}' AS s (READ_ONLY)")
    c.execute(merge_sql("s.eu_doc_date"))
    c.execute("DETACH s")
    after = c.execute("SELECT COUNT(datum_uhrady), COUNT(datum_vyhotovenia) "
                      "FROM eu_payment_doc").fetchone()
    c.close()
    print(f"# merge hotový. dátum úhrady {before[0]:,} → {after[0]:,} · "
          f"dátum vyhotovenia {before[1]:,} → {after[1]:,}")
    print("# potom prebuduj col: python scripts/build_eu.py --flow")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=None,
                    help="max dokladov tento beh (default: všetok zvyšok)")
    ap.add_argument("--pace", type=float, default=0.05,
                    help="pauza medzi requestmi v s (default 0.05, slušné k API)")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--merge", action="store_true")
    a = ap.parse_args()
    status() if a.status else merge() if a.merge else harvest(a.limit, a.pace)


if __name__ == "__main__":
    main()
