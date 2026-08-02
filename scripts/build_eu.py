"""Odber eurofondy (konektor B) — ITMS2014+ v2 API → staging → merge.

Dátové endpointy sú ANONYMNÉ — žiadny účet ani credentials netreba. Kurzorové
stránkovanie cez minId. Píše do VLASTNEJ staging DB (nedrží zámok hlavnej),
--merge presunie do hlavnej.

    python scripts/build_eu.py             # odber do staging (bez auth)
    python scripts/build_eu.py --status
    python scripts/build_eu.py --merge
"""
from __future__ import annotations
import argparse
import os
import sys
from pathlib import Path

import duckdb
from datetime import datetime, timezone

# D-065: slovenské znaky vo výpise padajú na cp1252 konzole — vynúť utf-8 stdout.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from connectors import itms2014 as it            # noqa: E402
from connectors.itms2014 import BASE, ENDPOINTS  # noqa: E402

DB = "data/fineco.duckdb"
STAGE = "data/eu_scrape.duckdb"
SCHEMA = ROOT / "schema" / "eu_fund_v0.sql"
TABLES = ("eu_project", "eu_payment_doc", "eu_irregularity", "eu_ingest_log")

# (endpoint kľúč, cieľová tabuľka, parser)
JOBS = [
    ("projekty_vrealizacii", "eu_project",      lambda r: it.parse_projects(r, "vrealizacii")),
    ("projekty_ukoncene",    "eu_project",      lambda r: it.parse_projects(r, "ukoncene")),
    ("uctovne_doklady",      "eu_payment_doc",  it.parse_payment_docs),
    ("nezrovnalost",         "eu_irregularity", it.parse_irregularities),
]


def _init(conn):
    conn.execute(SCHEMA.read_text(encoding="utf-8"))


def _get_min(conn, key: str) -> int:
    r = conn.execute("SELECT last_min_id FROM eu_harvest_progress WHERE endpoint = ?",
                     [key]).fetchone()
    return r[0] if r else 0


def _set_min(conn, key: str, mn: int) -> None:
    conn.execute("INSERT OR REPLACE INTO eu_harvest_progress "
                 "(endpoint, last_min_id, updated_at) VALUES (?, ?, now())", [key, mn])


def harvest_dataset(conn, key, table, parse, fetch, limit) -> dict:
    """Resumovateľný odber jedného endpointu: kurzor minId sa checkpointuje po
    každej strane, prerušený beh pokračuje od uloženého minId."""
    min_id = _get_min(conn, key)
    tot = kept = noico = pages = 0
    while True:
        batch = fetch(f"{BASE}{ENDPOINTS[key]}?limit={limit}&minId={min_id}")
        if not isinstance(batch, list) or not batch:
            break
        rows, counts = parse(batch)
        it.load_rows(conn, table, rows)
        tot += counts["rows_total"]; kept += counts["rows_with_ico"]
        noico += counts["rows_no_ico"]; pages += 1
        ids = [r.get("id") for r in batch if isinstance(r, dict) and r.get("id") is not None]
        new_min = max(ids) if ids else None
        if new_min is None or new_min <= min_id:
            break
        min_id = new_min
        _set_min(conn, key, min_id)                 # checkpoint po každej strane
        if len(batch) < limit:
            break
    it.log_ingest(conn, {"dataset": key, "rows_total": tot, "rows_with_ico": kept,
                         "rows_no_ico": noico, "fetched_at": datetime.now(timezone.utc)})
    return dict(rows_total=tot, rows_with_ico=kept, rows_no_ico=noico, pages=pages)


def harvest(limit: int) -> None:
    # Dátové endpointy ITMS v2 sú ANONYMNÉ — žiadny účet netreba. Basic auth len ak
    # sú credentials v prostredí (kvôli /workflow), inak anonymne.
    user, pw = os.environ.get("ITMS_USER"), os.environ.get("ITMS_PW")
    fetch = it.basic_fetcher(user, pw) if (user and pw) else it.plain_fetcher()
    conn = duckdb.connect(STAGE)
    _init(conn)
    print(f"# EU odber (ITMS2014+ v2, anonymne) → staging {STAGE}, {limit}/strana, resumable")
    for key, table, parse in JOBS:
        try:
            c = harvest_dataset(conn, key, table, parse, fetch, limit)
            print(f"  {key:<22} {c['rows_total']:>9,} záznamov · s IČO {c['rows_with_ico']:>9,}"
                  f" · bez {c['rows_no_ico']:>7,}  ({c['pages']} strán)")
        except Exception as e:
            print(f"  ! {key}: {type(e).__name__}: {e}")
    conn.close()
    print("# hotovo. Merge: python scripts/build_eu.py --merge")
    print("#   (prerušené? spusti znova — pokračuje od checkpointu minId)")


def status() -> None:
    if not Path(STAGE).exists():
        print("# žiadna staging DB — spusti odber"); return
    c = duckdb.connect(STAGE, read_only=True)
    for t in TABLES:
        try:
            print(f"    {t:<20} {c.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]:>10,}")
        except duckdb.Error:
            print(f"    {t:<20} (neexistuje)")


def merge() -> None:
    c = duckdb.connect(DB)
    _init(c)
    c.execute(f"ATTACH '{STAGE}' AS s (READ_ONLY)")
    for t in TABLES:
        cols = [r[1] for r in c.execute(f"PRAGMA table_info('{t}')").fetchall()]
        before = c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        c.execute(f"INSERT OR REPLACE INTO {t} ({', '.join(cols)}) "
                  f"SELECT {', '.join(cols)} FROM s.{t}")
        after = c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        print(f"    {t:<20} {before:>10,} -> {after:>10,}  (+{after - before:,})")
    c.execute("DETACH s")
    print("# EU merge hotový.")


def flow() -> None:
    """E0 — EU tok cez bránu na hlavnej DB (eu_payment_doc → gated matica + sektor)."""
    from engine import eu_flow
    c = duckdb.connect(DB)
    r = eu_flow.build_e0(c)
    m = r["matrix"]
    print("# E0 — EU tok cez bránu (hlavná DB):")
    print(f"#   matica: {m['cells']:,} buniek · {m['payers']:,} prijímateľov → "
          f"{m['payees']:,} dodávateľov · €{m['eur']/1e9:,.2f} mld. (hrubý objem)")
    for e in m["excluded"]:
        print(f"#   excl {e['reason']:<9} {e['n']:>7,} dokladov · €{(e['eur'] or 0)/1e6:>8,.1f}M")
    print("#   sektor (dodávateľ):")
    for x in r["sector"]["by_sector"]:
        print(f"#     {x['sector']:<8} €{x['eur_m']:>11,.1f}M  {int(x['cells']):>7,} buniek")
    col = r["col"]
    yr0, yr1 = col["years"]
    span = f" {yr0}–{yr1}" if yr0 is not None else ""
    print(f"#   col identita (dodávateľ, per-rok{span}, EU príjem hrubý vs obrat):")
    for st in ("ok", "VIOLATION", "no_control"):
        d = col["by_status"].get(st)
        if d:
            print(f"#     {st:<10} {d['n']:>7,} riadkov · €{d['eur']/1e6:>10,.1f}M")
    for e in col["excluded"]:
        print(f"#     excl {e['reason']:<8} {e['n']:>7,} dokladov · €{(e['eur'] or 0)/1e6:>8,.1f}M")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=10000)
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--merge", action="store_true")
    ap.add_argument("--flow", action="store_true",
                    help="E0: EU tok cez bránu (matica+gate+sektor) na hlavnej DB")
    a = ap.parse_args()
    status() if a.status else merge() if a.merge else flow() if a.flow else harvest(a.limit)


if __name__ == "__main__":
    main()
