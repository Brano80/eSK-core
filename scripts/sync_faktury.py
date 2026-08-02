"""Sync one publisher's invoice dataset (§ 5b(1)(b) publikačné minimum).

    python scripts/sync_faktury.py --check                  # schema fit, no writes
    python scripts/sync_faktury.py --check --url URL
    python scripts/sync_faktury.py                          # load the known feeds
    python scripts/sync_faktury.py --url URL --publisher "Názov"

`--check` fetches, parses and REPORTS — it writes nothing. Run it first for any
new publisher: it prints which of our columns the file actually carries, the
supplier-IČO coverage (the bridge into the entity graph) and the paid total, so a
feed is adopted on evidence rather than on the assumption that "typed" means
"identical".

Only feeds VERIFIED live belong in FEEDS. A dataset that merely looks like this
type is a candidate, not an entry.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from entity.resolve import sql_norm_ico   # noqa: E402
from connectors import faktury          # noqa: E402
from connectors import katalog          # noqa: E402

DB = "data/fineco.duckdb"

# publisher -> CSV url. VERIFIED live (portal listing + preview) 2026-07-19.
# Download URL: /opendata/download/<slug>/<N> where N is the DISTRIBUTION ORDER,
# NOT the format (D-033) — ŠP /1=CSV, DataCentrum /1=JSON, Úrad MF SR 2023 /1=XML.
# The JSON distribution is CAPPED AT 500 records, so always prefer the CSV
# distribution, which is uncapped.
def _dl(slug, n=1):
    return f"https://opendata.mfsr.sk/opendata/download/{slug}/{n}"

_DL = lambda slug: _dl(slug)   # back-compat for the .format callers below

# (publisher, url, publisher_ico). VERIFIED live (portal + preview). Only loaded.
# publisher_ico fills the buyer when the feed omits it (older § 5b CSV does).
FEEDS = [
    ("Štátna pokladnica", _dl("faktury-sp-obdobie-od-1-1-2025", 1), "36065340"),
    # Verified 2026-07-22 via --check: 24,410 rows, 95.1% supplier-IČO, 98.8% EUR,
    # €1.24bn. Older Slovak-header schema → NO payment date (datum_uhrady NULL), so
    # value/parties/contract-refs are captured but payment timing is not. This is
    # the archival-priority feed: 2014–2022, past the 5-yr § 5b window for the
    # older years, at risk of removal from the ministry site.
    ("Úrad MF SR (do 31.12.2022)",
     _dl("faktury-urad-mf-sr-obdobie-do-31-12-2022", 1), "00151742"),
    # DataCentrum: § 5b published as JSON, same field names as ŠP. Carries BOTH
    # supplier IČO and payment date (richer than Úrad MF SR). Parser verified
    # against the real first object 2026-07-22; --check confirms full-file coverage.
    # /2 = CSV (full ~4795). /1 was JSON, capped at 500 — reload replaces the
    # truncated rows (D-033). Confirm >500 with --check before trusting.
    ("DataCentrum (od 1.1.2023)",
     _dl("faktury-datacentrum-obdobie-od-1-1-2023", 2), "00151564"),
    # Verified 2026-07-22 via --check on the CSV distribution (all carry the buyer
    # IČO + payment date in-data, so publisher_ico=None):
    ("ÚRHH (od 1.1.2023)",
     _dl("faktury-urhh-obdobie-od-1-1-2023", 2), None),          # 2,082 rows, 97.9% IČO
    ("ARDAL (od 1.2.2023)",
     _dl("faktury-ardal-obdobie-od-1-2-2023", 2), None),         # 859 rows, 92.7%
    ("ÚVA (1.1.2023–31.12.2025)",
     _dl("faktury-uva-obdobie-od-1-1-2023-do-31-12-2025", 2), None),  # 2,666, 98.4%
    ("VDZ VS Financie (od 1.1.2025)",
     _dl("faktury-vdz-vs-financie-obdobie-od-1-1-2025", 1), None),    # 356, 94.4%
    # 4th dialect (short lowercase CSV), verified live: 11,351 rows, 99.3% IČO.
    # Compact YYYYMMDD delivery date, no payment date. Archival: 2012–2022.
    ("VDZ VS Financie (do 31.12.2022)",
     _dl("faktury-vdz-vs-financie-obdobie-do-31-12-2022", 1), "31780204"),
    # 5th dialect (Slovak sentence-case, "Cena v  Euro"). Parsed 0 rows until the
    # aliases landed; --check confirms the live count. Archival: 2018–2022.
    ("ARDAL (do 31.12.2022)",
     _dl("faktury-ardal-obdobie-do-31-12-2022", 1), "30794536"),
    # --probe 2026-07-24: this dataset has FOUR distributions — /1 XML/RDF,
    # /2 JSON (capped 500), /3 XML/RDF, /4 CSV with the rich typed header. Using
    # /4 avoids writing an RDF parser entirely. Continues the do-2022 feed.
    ("Úrad MF SR (od 1.1.2023)",
     _dl("faktury-urad-mf-sr-obdobie-od-1-1-2023", 4), "00151742"),
    # one month, 7 rows; kept for completeness of the ARDAL series
    ("ARDAL (1.1.–31.1.2023)",
     _dl("faktury-ardal-obdobie-1-1-31-1-2023", 1), None),
]

# DISCOVERED, NOT yet verified — run `--check` (from a network that can reach
# opendata.mfsr.sk; the sandbox 403s it) before promoting any into FEEDS. The
# spike rule stands: a dataset that merely looks typed is a candidate, not an
# entry. --check reports schema fit, supplier-IČO coverage and absent columns, so
# a mismatched "dodávateľské faktúry" schema surfaces instead of loading dirty.
#
# ORDERED OLDEST-FIRST on purpose: § 5b keeps invoices public only 5 years and
# there is no central register, so the oldest datasets are the ones closest to
# lawful removal — highest archival priority (docs/spikes/faktury_spike.md).
# The full catalogue (91 MF-resort datasets) is at
# opendata.mfsr.sk/opendata/category/240-ministerstvo-financii-sr — more invoice
# feeds (other resort orgs, other periods) live there; add their slugs here.
# Discovered 2026-07-22 via the portal search + org categories. 9 more invoice
# feeds across ARDAL (debt agency), VDZ VS Financie, ÚRHH, ÚVA and Úrad MF SR
# (2023+). ORDERED OLDEST-FIRST (archival priority: "do 31.12.2022" feeds are past
# the 5-yr § 5b window). publisher_ico is None here — the old-format feeds omit the
# buyer, so its IČO is added from each dataset's show page WHEN promoted; --check
# only needs the URL to report format, schema fit and supplier-IČO coverage. The
# parser auto-dispatches CSV vs JSON, so run --check to see which resolve cleanly.
CANDIDATES = [
    # The only invoice feed in the MF resort we cannot read: a PDF. Needs the OCR
    # queue (docs/ocr-pipeline-design.md), not another parser dialect.
    ("ÚRHH (do 31.12.2022) — PDF, needs OCR",
     _dl("faktury-urhh-obdobie-do-31-12-2022", 1), None),
]


def probe(slug: str, max_index: int = 4) -> None:
    """Identify the format of each distribution of a dataset, cheaply.

    A dataset publishes the same invoices in several serializations, and the index
    in /download/<slug>/<N> is the distribution ORDER, which does NOT match the
    order the show page lists (D-033). Rather than guessing — or downloading a
    26 MB XML to find out it is XML — this fetches only the first bytes of each
    index via a Range request and reports what it is.

    Rule of thumb from D-033: prefer CSV. JSON is capped at 500 records."""
    import urllib.request
    for n in range(1, max_index + 1):
        url = _dl(slug, n)
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": faktury.USER_AGENT, "Range": "bytes=0-800"})
            with urllib.request.urlopen(req, timeout=60,
                                        context=faktury._CTX) as r:
                head = r.read(800).decode("utf-8", "replace").lstrip("\ufeff").lstrip()
        except Exception as e:
            print(f"  /{n}: ERROR {type(e).__name__}: {e}")
            continue
        if head[:1] in "[{":
            fmt = "JSON  (capped at 500 — avoid if a CSV exists)"
        elif head.startswith("%PDF"):
            fmt = "PDF   (needs OCR)"
        elif head[:1] == "<":
            fmt = "XML/RDF"
        else:
            fmt = "CSV   <- preferred"
        print(f"  /{n}: {fmt}\n        {head.splitlines()[0][:110] if head.splitlines() else ''}")


def check(url: str, publisher_ico: str | None = None) -> None:
    body = faktury._default_fetcher(url)
    head = body.lstrip("﻿").splitlines()[0] if body.strip() else ""
    print(f"# {url}\n  bytes {len(body):,}")
    try:
        rows = faktury.parse(body, publisher_ico=publisher_ico)
    except ValueError as e:
        print(f"  REJECTED: {e}\n  header: {head[:300]}")
        return
    print(f"  rows parsed {len(rows):,}")
    if not rows:
        return
    present = {k for r in rows for k, v in r.items() if v is not None}
    missing = sorted(set(faktury.COLUMNS.values()) - present)
    ico = sum(1 for r in rows if r.get("dodavatel_ico"))
    eur = sum(1 for r in rows if r.get("hodnota_eur") is not None)
    paid = sum(r.get("hodnota_eur") or 0 for r in rows if not r.get("storno"))
    nouhr = sum(1 for r in rows if not r.get("datum_uhrady"))
    print(f"  supplier ICO {ico:,}/{len(rows):,} ({ico / len(rows):.1%})  "
          f"<- bridge into the entity graph")
    print(f"  EUR value on {eur:,}/{len(rows):,} rows ({eur / len(rows):.1%})  "
          f"<- rest carry a non-EUR or absent amount")
    print(f"  paid total   EUR {paid:,.2f}   (storno excluded, EUR rows only)")
    print(f"  no datum_uhrady on {nouhr:,} rows")
    print(f"  columns absent: {', '.join(missing) if missing else 'none'}")
    print(f"  sample: {rows[0].get('dodavatel_nazov')} | "
          f"{rows[0].get('hodnota_eur')} EUR | {rows[0].get('datum_uhrady')}")


def from_catalogue(publisher: str, keyword: str = "faktúr",
                   dry_run: bool = False, limit: int = 3000) -> None:
    """Discover a publisher's invoice datasets in the national catalogue and load
    them, instead of hard-coding URLs.

    Hard-coded FEEDS made sense for the first handful; the catalogue lists 533
    datasets across 80 publishers, so one resort alone can be 130+ files. Pasting
    those in would rot on the first URL change — the catalogue is the source of
    truth for WHERE, this script stays the source of truth for HOW.

    Every dataset is loaded independently: one bad file reports and the run
    continues, because a single unparseable year must not cost the other nine.
    """
    rows = katalog.datasets(keyword=keyword, publisher_like=publisher, limit=limit)
    best = katalog.best_distributions(rows)
    readable = [r for r in best if katalog._fmt(r) not in katalog.UNREADABLE]
    skipped = [r for r in best if katalog._fmt(r) in katalog.UNREADABLE]
    print(f"# catalogue: {len(best)} dataset(s) for ~{publisher!r}; "
          f"{len(readable)} readable, {len(skipped)} need a reader we lack")
    for s in skipped:
        print(f"  skip [{katalog._fmt(s):5}] {str(s.get('title'))[:60]}")
    if dry_run:
        for r in readable:
            print(f"\n## {r.get('pub')} — {r.get('title')}")
            try:
                check(r["url"])
            except Exception as e:
                print(f"  ERROR {type(e).__name__}: {e}")
        return

    conn = duckdb.connect(DB)
    faktury.init_schema(conn, Path(__file__).resolve().parents[1]
                        / "schema" / "faktura_v0.sql")
    ok = failed = total = 0
    for i, r in enumerate(readable, 1):
        label = f"{r.get('pub')} — {r.get('title')}"
        try:
            n = faktury.sync_dataset(conn, r["url"], publisher=str(r.get("pub") or ""))
            ok += 1
            total += n
            print(f"  [{i}/{len(readable)}] {n:>6,} rows  {label[:66]}")
        except Exception as e:
            failed += 1
            print(f"  [{i}/{len(readable)}] FAILED {type(e).__name__}: "
                  f"{str(e)[:70]}  {label[:50]}")
    print(f"# loaded {ok} dataset(s), {failed} failed, {total:,} invoice rows added")
    tot, s = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(hodnota_eur), 0) FROM faktura "
        "WHERE NOT COALESCE(storno, FALSE)").fetchone()
    print(f"# faktura total {tot:,} rows, EUR {s:,.2f} (storno excluded)")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="report only, no writes")
    ap.add_argument("--candidates", action="store_true",
                    help="check the unverified CANDIDATES (implies --check)")
    ap.add_argument("--url")
    ap.add_argument("--publisher", default="")
    ap.add_argument("--publisher-ico", dest="publisher_ico", default=None)
    ap.add_argument("--from-catalogue", dest="from_catalogue", metavar="PUBLISHER",
                    help="discover this publisher's datasets in the national "
                         "catalogue and load them (use with --check for a dry run)")
    ap.add_argument("--probe", metavar="SLUG",
                    help="identify each distribution's format (cheap, Range request)")
    a = ap.parse_args()

    if a.from_catalogue:
        from_catalogue(a.from_catalogue, dry_run=a.check)
        return
    if a.probe:
        print(f"# distributions of {a.probe}")
        probe(a.probe)
        return
    if a.url:
        feeds = [(a.publisher, a.url, a.publisher_ico)]
    elif a.candidates:
        feeds = CANDIDATES
    else:
        feeds = FEEDS
    if a.check or a.candidates:
        for entry in feeds:
            pub, url = entry[0], entry[1]
            ico = entry[2] if len(entry) > 2 else None
            print(f"## {pub}")
            try:
                check(url, publisher_ico=ico)
            except Exception as e:                    # one flaky feed must not
                print(f"  ERROR: {type(e).__name__}: {e}")   # abort the batch
        return

    conn = duckdb.connect(DB)
    faktury.init_schema(conn, Path(__file__).resolve().parents[1]
                        / "schema" / "faktura_v0.sql")
    for entry in feeds:
        pub, url = entry[0], entry[1]
        ico = entry[2] if len(entry) > 2 else None
        n = faktury.sync_dataset(conn, url, publisher=pub, publisher_ico=ico)
        print(f"# {pub or url}: {n:,} invoices")
    tot, s = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(hodnota_eur), 0) FROM faktura "
        "WHERE NOT COALESCE(storno, FALSE)").fetchone()
    print(f"# faktura total {tot:,} rows, EUR {s:,.2f} (storno excluded)")
    linked, = conn.execute("""
        SELECT COUNT(*) FROM faktura f JOIN er_entity e
        ON e.ico_norm = """ + sql_norm_ico('f.dodavatel_ico') + """
        WHERE f.dodavatel_ico IS NOT NULL""").fetchone()
    print(f"# suppliers already in the entity graph: {linked:,} invoice rows")


if __name__ == "__main__":
    main()
