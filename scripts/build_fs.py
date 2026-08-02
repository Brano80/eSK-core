"""Odber Finančná správa (konektor A) — VAT zoznamy + audit dlžníkov.

Sťahuje FS opendata ZIP-y, parsuje XML, ukladá IČO-kľúčové atribúty do VLASTNEJ
staging DB (nikdy nedrží zámok hlavnej DB), `--merge` ich presunie do hlavnej.

Musí bežať na Windowse: sandbox proxy blokuje report.financnasprava.sk (403).

    python scripts/build_fs.py            # odber do staging (snapshot = dnes)
    python scripts/build_fs.py --status
    python scripts/build_fs.py --merge    # staging -> hlavná DB
"""
from __future__ import annotations
import argparse
import sys
from datetime import date, datetime
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from connectors import fs_opendata as fs          # noqa: E402
from engine import vat_asof                        # noqa: E402

DB = "data/fineco.duckdb"
STAGE = "data/fs_scrape.duckdb"
SCHEMA = ROOT / "schema" / "fs_v0.sql"
TABLES = ("fs_vat_status", "fs_tax_debtor", "fs_reliability_index", "fs_ingest_log")

# dataset -> (cieľová tabuľka, parser)
def _parsers(snapshot, url):
    return {
        "vat_dereg":   ("fs_vat_status",
                        lambda rows: fs.parse_vat(rows, snapshot, url, "dereg_grounds")),
        "vat_deleted": ("fs_vat_status",
                        lambda rows: fs.parse_vat(rows, snapshot, url, "deleted")),
        "tax_debtor":  ("fs_tax_debtor",
                        lambda rows: fs.parse_debtors(rows, snapshot, url)),
    }


def harvest_dataset(conn, key: str, snapshot: date, fetcher=fs._default_fetcher) -> dict:
    """Stiahni + parsuj + ulož jeden dataset. Vracia počty (fs_ingest_log)."""
    url = fs.dataset_url(key)
    table, parse = _parsers(snapshot, url)[key]
    rows = fs.iter_items(fetcher(url))
    kept, counts = parse(rows)
    fs.load_rows(conn, table, kept)
    fs.log_ingest(conn, key, counts)
    return counts


def _init(conn):
    conn.execute(SCHEMA.read_text(encoding="utf-8"))


def harvest(snapshot: date) -> None:
    conn = duckdb.connect(STAGE)
    _init(conn)
    print(f"# FS odber, snapshot {snapshot} → staging {STAGE}")
    for key in ("vat_dereg", "vat_deleted", "tax_debtor"):
        try:
            c = harvest_dataset(conn, key, snapshot)
            print(f"  {key:<12} riadkov {c['rows_total']:>7,} · uložených s IČO "
                  f"{c['rows_with_ico']:>7,} · bez IČO (neuložené) {c['rows_fo_no_ico']:>7,}")
        except Exception as e:
            print(f"  ! {key}: {type(e).__name__}: {e}")
    conn.close()
    print("# hotovo. Merge do hlavnej: python scripts/build_fs.py --merge")


def status() -> None:
    if not Path(STAGE).exists():
        print("# žiadna staging DB — spusti odber"); return
    c = duckdb.connect(STAGE, read_only=True)
    for t in TABLES:
        try:
            n = c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            print(f"    {t:<22} {n:>9,}")
        except duckdb.Error:
            print(f"    {t:<22} (neexistuje)")


def merge() -> None:
    """Staging -> hlavná, pomenované stĺpce (D-024), idempotentne (INSERT OR REPLACE)."""
    c = duckdb.connect(DB)
    _init(c)                                        # istota, že cieľové tabuľky existujú
    c.execute(f"ATTACH '{STAGE}' AS s (READ_ONLY)")
    for t in TABLES:
        cols = [r[1] for r in c.execute(f"PRAGMA table_info('{t}')").fetchall()]
        before = c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        c.execute(f"INSERT OR REPLACE INTO {t} ({', '.join(cols)}) "
                  f"SELECT {', '.join(cols)} FROM s.{t}")
        after = c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        print(f"    {t:<22} {before:>9,} -> {after:>9,}  (+{after - before:,})")
    c.execute("DETACH s")
    print("# FS merge hotový.")


def asof() -> None:
    """VAT temporal as-of join na hlavnej DB (flow_cell × fs_vat_status)."""
    c = duckdb.connect(DB)
    _init(c)
    s = vat_asof.build_vat_asof(c)
    print(f"# flow_vat_asof: {s['rows']:,} riadkov (dodávateľ × status). Per-status:")
    lbl = {"deleted": "vymazaní (už NIE platiteľ DPH)", "dereg_grounds": "dôvody na zrušenie"}
    for r in s["by_status"]:
        print(f"#   {lbl.get(r['status'], r['status']):<32} {r['suppliers_after']:>4} dod. · "
              f"€{r['eur_after']/1e6:>6.1f}M po · €{r['eur_before']/1e6:>6.1f}M pred · "
              f"€{r['eur_ambiguous']/1e6:>6.1f}M v roku účinnosti")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--snapshot", help="YYYY-MM-DD (default dnes)")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--merge", action="store_true")
    ap.add_argument("--asof", action="store_true",
                    help="prepočítaj flow_vat_asof (po merge, na hlavnej DB)")
    a = ap.parse_args()
    snap = datetime.strptime(a.snapshot, "%Y-%m-%d").date() if a.snapshot else date.today()
    if a.status:
        status()
    elif a.merge:
        merge()
    elif a.asof:
        asof()
    else:
        harvest(snap)


if __name__ == "__main__":
    main()
