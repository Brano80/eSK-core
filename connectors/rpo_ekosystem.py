"""Bulk RPO cez Ekosystém (Slovensko.Digital) RPO V2 sync API.

Prečo: `backfill_rpo.py` ťahá RPO po jednom zo statistics.sk (~349k × 2 volania,
~2 týždne). Ekosystém publikuje CELÝ ŠÚSR RPO V2 ako anonymný sync change-feed —
stiahne sa hromadne za ~hodinu. IDENTICKÉ primárne dáta (ŠÚSR RPO, CC-BY 4.0),
len rýchlo → primárny zdroj pre MASOVÝ backfill; statistics.sk ostáva na cielený
a inkrementálny refresh.

Overené naživo 2026-08-01 (anonymne, bez tokenu):
  * `id` == `data.id` == náš `rpo_entity.rpo_id` (ŠÚSR RPO id) → merge NEROZTRHNE
    ER graf (entity_id == rpo_id). Otestované na IČO 50158635 → 6562824.
  * `data` má PRESNE tvar statistics.sk `entity` payloadu → REUSE `rpo.parse_entity`
    (rovnaké riadky ako existujúci crawl; žiadna divergencia).
  * Kurzor: `Link: <…?last_id=…&since=…>; rel='next'` (POZOR: JEDNODUCHÉ úvodzovky).
    Feed je radený podľa actualized_at, NIE podľa id → checkpoint musí niesť CELÚ
    next-URL (since + last_id), nie len last_id.
  * Rate limit 60/min/IP (`X-RateLimit-*`) → drž ~1,1 s/request.

DPIA (nepodkročiteľné): `data.statutoryBodies` (mená + adresy osôb) a `deposits`
(person_formatted) sú OSOBNÉ → NIKDY sa neemitujú. Emitujeme len SUBJEKT: IČO,
názov, esa2010, adresu subjektu, právnu formu, činnosti (SUBJECT_TABLES allowlist,
default-deny). Provenancia 'mirrored' (Ekosystém je re-publikátor ŠÚSR).
"""
from __future__ import annotations

import json
import re
import ssl
import urllib.request
from datetime import datetime, timezone
from urllib.parse import quote

from connectors import rpo                          # REUSE parseru — rovnaká štruktúra

BASE = "https://datahub.ekosystem.slovensko.digital"
SYNC_PATH = "/api/data/rpo2/organizations/sync"
ORG_PATH = "/api/data/rpo2/organizations"
RATE_LIMIT_PER_MIN = 60
SOURCE = "ekosystem rpo2"
PROVENANCE = "mirrored"
EPOCH = "1970-01-01T00:00:00Z"

# DPIA default-deny: LEN subjektové tabuľky. rpo_role (štatutári/spoločníci) a
# rpo_deposit (person_formatted) nesú osobné údaje → sa NIKDY neemitujú, rovnako
# ani rpo_equity/rpo_lineage (mimo jadra identity subjektu).
SUBJECT_TABLES = frozenset({
    "rpo_entity", "rpo_entity_name", "rpo_entity_identifier",
    "rpo_entity_address", "rpo_entity_legal_form", "rpo_entity_activity",
})

_REL_NEXT = re.compile(r"""<([^>]+)>\s*;\s*rel=['"]next['"]""")


def sync_url(since: str = EPOCH, last_id: int = 0) -> str:
    """Bulk sync od kurzora. since=EPOCH + last_id=0 → celý register."""
    return f"{BASE}{SYNC_PATH}?since={quote(since)}&last_id={last_id}"


def org_url(org_id) -> str:
    return f"{BASE}{ORG_PATH}/{org_id}"


def parse_link_next(link_header: str | None) -> str | None:
    """Vytiahni next-cursor URL z `Link` hlavičky. Zvláda `rel='next'` (Ekosystém
    dáva JEDNODUCHÉ úvodzovky) aj RFC `rel="next"`."""
    if not link_header:
        return None
    m = _REL_NEXT.search(link_header)
    return m.group(1) if m else None


def parse_org(record: dict) -> dict[str, list[dict]]:
    """Ekosystém rpo2 záznam → {tabuľka: [riadky]} pre rpo_entity a subjektové
    child tabuľky. SUBJEKT-ONLY (DPIA): person-nesúce tabuľky sa odfiltrujú.
    rpo_id == data.id == ŠÚSR RPO id. Reuse `rpo.parse_entity` → identické riadky
    ako statistics.sk crawl (vrátane current-IČO cez idents[-1])."""
    data = record.get("data") or {}
    parsed = rpo.parse_entity(data)
    return {t: rows for t, rows in parsed.items() if t in SUBJECT_TABLES}


def load_org(conn, parsed: dict[str, list[dict]], org_id, fetched_at=None) -> None:
    """Idempotentne (delete-then-insert per rpo_id) zapíš subjektové riadky s
    'mirrored' provenanciou a source 'ekosystem rpo2'. Zrkadlo `rpo.load_entity`,
    ale nedegraduje na 'observed'/'rpo'."""
    if not parsed.get("rpo_entity"):
        return
    prov = {"source": SOURCE, "source_url": org_url(org_id),
            "fetched_at": fetched_at or datetime.now(timezone.utc),
            "provenance": PROVENANCE}
    rpo_id = parsed["rpo_entity"][0]["rpo_id"]
    for table, rows in parsed.items():
        conn.execute(f"DELETE FROM {table} WHERE rpo_id = ?", [rpo_id])
        for row in rows:
            full = {**row, **prov}
            cols = ", ".join(full.keys())
            ph = ", ".join("?" for _ in full)
            conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({ph})",
                         list(full.values()))


# ---- fetcher: vracia (záznamy, next_url, meta) — meta nesie rate-limit ------
def _ctx() -> ssl.SSLContext:
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def default_fetcher(url: str, timeout: int = 60):
    """GET jednej strany sync feedu. Vráti (records, next_url, meta) — next_url z
    `Link` hlavičky (kurzor), meta z `X-RateLimit-*`. Injektovateľné v testoch."""
    req = urllib.request.Request(
        url, headers={"Accept": "application/json", "User-Agent": "eSK research (CC-BY)"})
    with urllib.request.urlopen(req, timeout=timeout, context=_ctx()) as r:
        records = json.loads(r.read())
        h = r.headers
        meta = {"remaining": _int(h.get("X-RateLimit-Remaining")),
                "reset": _int(h.get("X-RateLimit-Reset")),
                "limit": _int(h.get("X-RateLimit-Limit"))}
        nxt = parse_link_next(h.get("Link"))
    return records, nxt, meta


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def iter_sync(fetcher, start_url: str | None = None, limit: int | None = None):
    """Prechádzaj sync feed po stranách: yield (records, next_url, meta), nasleduj
    next-link kým batch nie je prázdny a kým je kurzor. `limit` = max záznamov.
    Injektovateľný fetcher(url) -> (records, next_url, meta) → testovateľné offline."""
    url = start_url or sync_url()
    seen = 0
    while True:
        records, nxt, meta = fetcher(url)
        if not isinstance(records, list) or not records:
            return
        yield records, nxt, meta
        seen += len(records)
        if (limit and seen >= limit) or nxt is None or nxt == url:
            return
        url = nxt
