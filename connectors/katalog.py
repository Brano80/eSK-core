"""National open-data catalogue (data.slovensko.sk) — dataset DISCOVERY.

This connector fetches METADATA, never invoice rows: which § 5b datasets exist,
who publishes them, where each distribution can be downloaded and in what format.
The invoices themselves are still pulled per publisher by connectors/faktury.py.

Why it matters beyond convenience: the catalogue is the DENOMINATOR. Without it we
can only say "coverage is partial"; with it we can say "we hold N of the M
published invoice distributions, and these are the missing ones" — the
completeness metadata postmortem F-1 demands.

Endpoint verified 2026-07-24: the /sparql page is a UI; the machine endpoint is
`/api/sparql` and answers SPARQL 1.1 with `application/sparql-results+json`.

Stdlib only, injectable fetcher, no writes.
"""
from __future__ import annotations

import json
import urllib.parse
import urllib.request
from typing import Callable, Iterable, Optional

from connectors.rpo import _ssl_context

ENDPOINT = "https://data.slovensko.sk/api/sparql"
USER_AGENT = "eSK/0.1 (research; national open-data catalogue)"
Fetcher = Callable[[str], str]
_CTX = _ssl_context()

# Distribution formats we can already read, best first. D-033: never prefer JSON
# where a CSV exists (the MF portal caps JSON at 500 records).
FORMAT_RANK = {"CSV": 0, "XML": 1, "JSON": 2}
UNREADABLE = {"PDF", "HTML", "XLSX", "XLS", "ODS", "RDF_XML", "RDF"}

_PREFIXES = """PREFIX dct:<http://purl.org/dc/terms/>
PREFIX dcat:<http://www.w3.org/ns/dcat#>
PREFIX foaf:<http://xmlns.com/foaf/0.1/>
"""


def _default_fetcher(url: str) -> str:
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT, "Accept": "application/sparql-results+json"})
    with urllib.request.urlopen(req, timeout=120, context=_CTX) as r:
        return r.read().decode("utf-8", "replace")


def query(sparql: str, fetcher: Fetcher = _default_fetcher) -> list[dict]:
    """Run a SPARQL query, return the bindings as plain dicts of strings."""
    url = f"{ENDPOINT}?query={urllib.parse.quote(sparql)}"
    doc = json.loads(fetcher(url))
    out = []
    for b in doc.get("results", {}).get("bindings", []):
        out.append({k: v.get("value") for k, v in b.items()})
    return out


def datasets(keyword: str = "faktúr", publisher_like: Optional[str] = None,
             limit: int = 3000, fetcher: Fetcher = _default_fetcher) -> list[dict]:
    """Every dataset whose title contains `keyword`, with its distributions.

    `publisher_like` filters on the publisher name (case-insensitive substring) —
    that is how a single resort is targeted without pulling all 675 rows."""
    pub_filter = ""
    if publisher_like:
        safe = publisher_like.replace('"', "")
        pub_filter = f'  FILTER(CONTAINS(LCASE(STR(?pub)), LCASE("{safe}")))\n'
    kw = keyword.replace('"', "")
    sparql = f"""{_PREFIXES}SELECT ?pub ?title ?url ?fmt WHERE {{
  ?d a dcat:Dataset ; dct:title ?title ; dct:publisher ?p ; dcat:distribution ?dist .
  ?p foaf:name ?pub .
  ?dist dcat:downloadURL ?url .
  OPTIONAL {{ ?dist dct:format ?f BIND(REPLACE(STR(?f), "^.*/", "") AS ?fmt) }}
  FILTER(CONTAINS(LCASE(STR(?title)), LCASE("{kw}")))
{pub_filter}}} LIMIT {int(limit)}"""
    return query(sparql, fetcher=fetcher)


def _fmt(row: dict) -> str:
    return (row.get("fmt") or "").upper().split("/")[-1]


def best_distributions(rows: Iterable[dict]) -> list[dict]:
    """One distribution per dataset title, choosing the format we read best.

    A dataset publishes the same invoices several ways; picking CSV over JSON is
    not cosmetic — the JSON distribution is capped at 500 records (D-033), so the
    choice decides whether the data is complete."""
    by_title: dict[tuple, dict] = {}
    for r in rows:
        key = (r.get("pub"), r.get("title"))
        rank = FORMAT_RANK.get(_fmt(r), 90)
        prev = by_title.get(key)
        if prev is None or rank < FORMAT_RANK.get(_fmt(prev), 90):
            by_title[key] = r
    return list(by_title.values())


def coverage(rows: Iterable[dict], held_urls: Iterable[str]) -> dict:
    """The denominator: what the catalogue publishes vs what we actually hold.

    Returns readable/unreadable splits so a gap is attributable — "we cannot read
    it yet" is a different statement from "nobody published it", and the twin must
    not blur the two."""
    held = {u.rstrip("/") for u in held_urls}
    best = best_distributions(rows)
    readable = [r for r in best if _fmt(r) not in UNREADABLE]
    blocked = [r for r in best if _fmt(r) in UNREADABLE]
    have = [r for r in best if (r.get("url") or "").rstrip("/") in held]
    pubs = {r.get("pub") for r in best}
    return {
        "datasets_published": len(best),
        "publishers": len(pubs),
        "readable_now": len(readable),
        "needs_new_reader": sorted({_fmt(r) for r in blocked}),
        "needs_new_reader_count": len(blocked),
        "held": len(have),
        "held_pct": round(100 * len(have) / len(best), 1) if best else None,
    }
