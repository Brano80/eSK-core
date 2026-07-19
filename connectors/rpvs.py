"""RPVS connector — Register partnerov verejného sektora (beneficial owners).

OBSERVED primary (Ministry of Justice SR). OData v2 at rpvs.gov.sk/opendatav2.
Verified live 2026-07-16:
  * $top is DISABLED (server limit 0) -> paginate via @odata.nextLink ($skiptoken).
  * $expand works. Two flat collections, joined by Partner.Id:
      /PartneriVerejnehoSektora?$expand=Partner                  -> firm (Ico) <-> partner
      /KonecniUzivateliaVyhod?$expand=Partner,StatnaPrislusnost  -> owners (+ JeVerejnyCinitel + nationality)
  * PartnerVerejnehoSektora.Ico is the join key to the entity graph.
Same rules as other connectors: stdlib-only, injectable fetcher (tests replay
fixtures), register-faithful, provenance on every row. TLS via rpo._ssl_context.
Every fetched page is persisted VERBATIM to rpvs_raw BEFORE parsing (the
"raw before parse" pattern — every parse replayable offline), and each parsed
row's source_url is the exact page it came from (incl. $skiptoken), not the API
base. License: RPVS open data (MS SR, CC0-like public sector info).
"""
from __future__ import annotations

import json
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator, Optional

from connectors.rpo import _ssl_context

BASE = "https://rpvs.gov.sk/opendatav2"
USER_AGENT = "eSK/0.1 (research; contact: repo owner)"
MIN_INTERVAL_S = 0.5

Fetcher = Callable[[str], str]
_last = [0.0]
_CTX = _ssl_context()

PVS_PATH = "/PartneriVerejnehoSektora?$expand=Partner"
KUV_PATH = "/KonecniUzivateliaVyhod?$expand=Partner,StatnaPrislusnost"


def _default_fetcher(url: str) -> str:
    wait = MIN_INTERVAL_S - (time.monotonic() - _last[0])
    if wait > 0:
        time.sleep(wait)
    req = urllib.request.Request(
        url, headers={"Accept": "application/json", "User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=60, context=_CTX) as r:
        body = r.read().decode("utf-8")
    _last[0] = time.monotonic()
    return body


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def iter_raw_pages(path: str, fetcher: Fetcher = _default_fetcher):
    """Yield (url, body, doc) per page, following @odata.nextLink to the end.
    `url` = exact fetched URL (incl. $skiptoken); `body` = verbatim JSON string."""
    url = BASE + path
    while url:
        body = fetcher(url)
        doc = json.loads(body)
        yield url, body, doc
        url = doc.get("@odata.nextLink")


def iter_pages(path: str, fetcher: Fetcher = _default_fetcher) -> Iterator[list]:
    """Backward-compatible view: yield each page's rows (doc.value)."""
    for _url, _body, doc in iter_raw_pages(path, fetcher):
        yield doc.get("value", [])


def parse_pvs(x: dict) -> dict:
    return {"pvs_id": x["Id"], "partner_id": (x.get("Partner") or {}).get("Id"),
            "obchodne_meno": x.get("ObchodneMeno"), "ico": x.get("Ico"),
            "forma_osoby": x.get("FormaOsoby"), "meno": x.get("Meno"),
            "priezvisko": x.get("Priezvisko"), "datum_narodenia": x.get("DatumNarodenia"),
            "platnost_od": x.get("PlatnostOd"), "platnost_do": x.get("PlatnostDo")}


def parse_kuv(x: dict) -> dict:
    st = x.get("StatnaPrislusnost") or {}
    return {"kuv_id": x["Id"], "partner_id": (x.get("Partner") or {}).get("Id"),
            "meno": x.get("Meno"), "priezvisko": x.get("Priezvisko"),
            "datum_narodenia": x.get("DatumNarodenia"), "titul_pred": x.get("TitulPred"),
            "titul_za": x.get("TitulZa"), "je_verejny_cinitel": x.get("JeVerejnyCinitel"),
            "obchodne_meno": x.get("ObchodneMeno"), "ico": x.get("Ico"),
            "statna_prislusnost": st.get("Meno"),
            "statna_prislusnost_kod": st.get("StatistickyKod"),
            "platnost_od": x.get("PlatnostOd"), "platnost_do": x.get("PlatnostDo")}


def init_schema(conn, schema_sql_path) -> None:
    conn.execute(Path(schema_sql_path).read_text(encoding="utf-8"))


def _save_raw(conn, collection: str, page_no: int, url: str,
              doc: dict, body: str) -> None:
    """Persist a fetched page VERBATIM (raw-before-parse). Keyed on the exact URL
    so a re-crawl of the same page is idempotent."""
    conn.execute("DELETE FROM rpvs_raw WHERE page_url = ?", [url])
    conn.execute(
        "INSERT INTO rpvs_raw (page_url, collection, page_no, row_count, "
        "next_link, body, source, fetched_at, provenance) "
        "VALUES (?, ?, ?, ?, ?, ?, 'rpvs', ?, 'observed')",
        [url, collection, page_no, len(doc.get("value", [])),
         doc.get("@odata.nextLink"), body, _now()])


def _upsert(conn, table: str, rows: list, key: str, source_url: str) -> int:
    if not rows:
        return 0
    meta = {"source": "rpvs", "source_url": source_url, "fetched_at": _now(),
            "provenance": "observed"}
    cols = list(rows[0].keys()) + list(meta.keys())
    ids = [r[key] for r in rows]
    conn.execute(f"DELETE FROM {table} WHERE {key} IN "
                 f"({','.join(['?'] * len(ids))})", ids)
    ph = ",".join(["?"] * len(cols))
    conn.executemany(
        f"INSERT INTO {table} ({','.join(cols)}) VALUES ({ph})",
        [[r.get(c, meta.get(c)) for c in cols] for r in rows])
    return len(rows)


def sync(conn, fetcher: Fetcher = _default_fetcher,
         max_pages: Optional[int] = None, log=None) -> dict:
    """Crawl both collections into rpvs_pvs / rpvs_kuv, persisting every page
    verbatim to rpvs_raw FIRST. Returns counts (pvs, kuv, raw_pages)."""
    counts = {"pvs": 0, "kuv": 0, "raw_pages": 0}
    for name, path, parse, key, tbl in (
            ("pvs", PVS_PATH, parse_pvs, "pvs_id", "rpvs_pvs"),
            ("kuv", KUV_PATH, parse_kuv, "kuv_id", "rpvs_kuv")):
        for i, (url, body, doc) in enumerate(iter_raw_pages(path, fetcher)):
            _save_raw(conn, name, i + 1, url, doc, body)      # raw BEFORE parse
            rows = doc.get("value", [])
            counts[name] += _upsert(
                conn, tbl, [parse(x) for x in rows], key, url)
            counts["raw_pages"] += 1
            if log and (i + 1) % 100 == 0:
                log(f"  {name}: page {i + 1}, {counts[name]:,} rows")
            if max_pages and i + 1 >= max_pages:
                break
    return counts
