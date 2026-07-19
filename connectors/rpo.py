"""RPO connector — Register právnických osôb (api.statistics.sk/rpo/v1).

The unified Slovak legal-entity register: ONE REST API over 70+ source
registers. Entity-resolution backbone of the S0 wedge (see ../DATA-SK.md).

Design (project non-negotiables):
  * stdlib only (urllib, json, hashlib, sqlite-free — storage is DuckDB via
    the caller's connection).
  * The fetch layer is a single injectable function -> tests NEVER hit the
    network; they replay cached fixtures.
  * Raw payloads are written to data/raw/rpo/ before parsing — every parse is
    replayable offline; the rpo_raw table ledgers each pull (url, sha256).
  * Register-faithful parsing: emit what the register says, quirks included.
    NO cleaning, NO deduplication here — that's the entity-resolution layer.
  * Provenance: every row carries source='rpo', source_url, fetched_at,
    provenance='observed'. License: CC-BY-4.0 ŠÚ SR (attribution required).
  * Politeness: default >= 0.5 s between live calls (no published rate limit;
    API limits: max 500 results/search, 3-char fulltext min, 2000-char URLs).
  * Verified live 2026-07-11: IČO is NOT unique per RPO record (00151653 ->
    bank + 2 terminated branches). Key on rpo_id, never on IČO.

Incremental sync: /search supports dbModificationDateAfter — pull ids modified
since the last run, then refresh each via /entity/{id}.
"""
from __future__ import annotations

import hashlib
import json
import ssl
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Optional

BASE_URL = "https://api.statistics.sk/rpo/v1"
USER_AGENT = "eSK/0.1 (research; contact: repo owner)"
MIN_INTERVAL_S = 0.5

Fetcher = Callable[[str], str]  # url -> response body (JSON text)

_last_call = [0.0]


def _ssl_context() -> ssl.SSLContext:
    """TLS trust, most-compatible first (verified need on Windows 2026-07-11:
    stdlib urllib does not read the OS cert store the way browsers do, so
    AV/proxy TLS interception or a missing intermediate cert kills the
    handshake with CERTIFICATE_VERIFY_FAILED).
      1. truststore  -> real OS trust store (handles AV/corporate interception)
      2. certifi     -> bundled Mozilla CA list
      3. stdlib default
    Both are optional soft deps; the module stays stdlib-runnable."""
    try:
        import truststore
        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except ImportError:
        pass
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


_SSL_CTX = _ssl_context()


def _default_fetcher(url: str) -> str:
    """Live HTTP fetch, politely rate-limited. Injectable in tests."""
    wait = MIN_INTERVAL_S - (time.monotonic() - _last_call[0])
    if wait > 0:
        time.sleep(wait)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=30, context=_SSL_CTX) as resp:
        body = resp.read().decode("utf-8")
    _last_call[0] = time.monotonic()
    return body


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# --------------------------------------------------------------------------- #
# Fetch + raw cache
# --------------------------------------------------------------------------- #
def fetch_json(url: str, raw_dir: Optional[Path] = None,
               fetcher: Fetcher = _default_fetcher) -> tuple[dict, dict]:
    """Fetch a URL, optionally persist the raw body, return (payload, meta)."""
    body = fetcher(url)
    meta = {
        "url": url,
        "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
        "fetched_at": _now(),
        "path": None,
    }
    if raw_dir is not None:
        raw_dir = Path(raw_dir)
        raw_dir.mkdir(parents=True, exist_ok=True)
        name = urllib.parse.quote(url.removeprefix(BASE_URL).strip("/"), safe="")
        path = raw_dir / f"{name[:180]}.json"
        path.write_text(body, encoding="utf-8")
        meta["path"] = str(path)
    return json.loads(body), meta


def search_url(**params) -> str:
    clean = {k: v for k, v in params.items() if v not in (None, "")}
    return f"{BASE_URL}/search?{urllib.parse.urlencode(clean)}"


def entity_url(rpo_id: int, show_historical: bool = True) -> str:
    q = "?showHistoricalData=true" if show_historical else ""
    return f"{BASE_URL}/entity/{rpo_id}{q}"


def search(fetcher: Fetcher = _default_fetcher,
           raw_dir: Optional[Path] = None, **params) -> tuple[list[dict], dict]:
    """Search entities. Returns (results, fetch_meta). Max 500 results/call."""
    payload, meta = fetch_json(search_url(**params), raw_dir, fetcher)
    return payload.get("results", []), meta


def get_entity(rpo_id: int, fetcher: Fetcher = _default_fetcher,
               raw_dir: Optional[Path] = None,
               show_historical: bool = True) -> tuple[dict, dict]:
    payload, meta = fetch_json(entity_url(rpo_id, show_historical), raw_dir, fetcher)
    return payload, meta


# --------------------------------------------------------------------------- #
# Parse: one entity payload -> {table_name: [row dicts]}
# --------------------------------------------------------------------------- #
def _d(s: Optional[str]) -> Optional[str]:
    """Pass dates through as ISO strings (DuckDB casts); None-safe."""
    return s or None


def _addr_row(a: dict) -> dict:
    return {
        "formatted_address": a.get("formatedAddress"),
        "street": a.get("street"),
        "reg_number": a.get("regNumber"),
        "building_number": a.get("buildingNumber"),
        "postal_code": (a.get("postalCodes") or [None])[0],
        "municipality": (a.get("municipality") or {}).get("value"),
        "municipality_code": (a.get("municipality") or {}).get("code"),
        "country_code": (a.get("country") or {}).get("code"),
        "valid_from": _d(a.get("validFrom")),
        "valid_to": _d(a.get("validTo")),
    }


def _role_rows(entity: dict, key: str, role_class: str) -> list[dict]:
    rows = []
    for r in entity.get(key) or []:
        pn = r.get("personName") or {}
        addr = r.get("address") or {}
        rows.append({
            "role_class": role_class,
            "role_type_code": (r.get("stakeholderType") or {}).get("code"),
            "role_type_name": (r.get("stakeholderType") or {}).get("value"),
            "person_formatted": pn.get("formatedName"),
            "person_given": " ".join(pn.get("givenNames") or []) or None,
            "person_family": " ".join(pn.get("familyNames") or []) or None,
            "company_name": r.get("fullName"),
            "company_ico": r.get("identifier"),
            "addr_street": addr.get("street"),
            "addr_building": addr.get("buildingNumber"),
            "addr_municipality": (addr.get("municipality") or {}).get("value"),
            "addr_municipality_code": (addr.get("municipality") or {}).get("code"),
            "addr_postal": (addr.get("postalCodes") or [None])[0],
            "addr_country_code": (addr.get("country") or {}).get("code"),
            "valid_from": _d(r.get("validFrom")),
            "valid_to": _d(r.get("validTo")),
        })
    return rows


def parse_entity(entity: dict) -> dict[str, list[dict]]:
    """Register-faithful decomposition of one RPO entity payload."""
    rpo_id = entity["id"]
    stat = entity.get("statisticalCodes") or {}
    src = entity.get("sourceRegister") or {}
    src_val = (src.get("value") or {})
    idents = entity.get("identifiers") or []

    out: dict[str, list[dict]] = {}
    out["rpo_entity"] = [{
        "rpo_id": rpo_id,
        # idents[-1] assumes the API orders identifiers oldest->newest, so the
        # LAST is the current IČO (holds on all observed payloads). A valid_to-
        # aware pick would be safer if that ordering ever changes.
        "ico": idents[-1]["value"] if idents else None,
        "establishment": _d(entity.get("establishment")),
        "termination": _d(entity.get("termination")),
        "source_register_code": src_val.get("code"),
        "source_register_name": src_val.get("value"),
        "main_activity_nace": (stat.get("mainActivity") or {}).get("code"),
        "main_activity_name": (stat.get("mainActivity") or {}).get("value"),
        "esa2010_code": (stat.get("esa2010") or {}).get("code"),
        "esa2010_name": (stat.get("esa2010") or {}).get("value"),
        "stat_codes_actualization": _d(stat.get("statCodesActualization")),
        "db_modification_date": _d(entity.get("dbModificationDate")),
    }]
    out["rpo_entity_name"] = [
        {"name": n["value"], "valid_from": _d(n.get("validFrom")),
         "valid_to": _d(n.get("validTo"))}
        for n in entity.get("fullNames") or []]
    out["rpo_entity_identifier"] = [
        {"ico": i["value"], "valid_from": _d(i.get("validFrom")),
         "valid_to": _d(i.get("validTo"))}
        for i in idents]
    out["rpo_entity_address"] = [_addr_row(a) for a in entity.get("addresses") or []]
    out["rpo_entity_legal_form"] = [
        {"code": (f.get("value") or {}).get("code"),
         "name": (f.get("value") or {}).get("value"),
         "valid_from": _d(f.get("validFrom")), "valid_to": _d(f.get("validTo"))}
        for f in entity.get("legalForms") or []]
    out["rpo_entity_activity"] = [
        {"description": a.get("economicActivityDescription"),
         "valid_from": _d(a.get("validFrom")), "valid_to": _d(a.get("validTo")),
         "suspended_from": _d(a.get("suspendedFrom")),
         "suspended_to": _d(a.get("suspendedTo"))}
        for a in entity.get("activities") or []]
    out["rpo_role"] = (_role_rows(entity, "statutoryBodies", "statutory")
                       + _role_rows(entity, "stakeholders", "stakeholder"))
    out["rpo_equity"] = [
        {"amount": e.get("value"), "value_paid": e.get("valuePaid"),
         "currency": (e.get("currency") or {}).get("code"),
         "valid_from": _d(e.get("validFrom")), "valid_to": _d(e.get("validTo"))}
        for e in entity.get("equities") or []]
    out["rpo_deposit"] = [
        {"person_formatted": (dp.get("personName") or {}).get("formatedName"),
         "company_name": dp.get("fullName"), "company_ico": dp.get("identifier"),
         "amount": dp.get("amount"),
         "currency": (dp.get("currency") or {}).get("code"),
         "valid_from": _d(dp.get("validFrom")), "valid_to": _d(dp.get("validTo"))}
        for dp in entity.get("deposits") or []]
    out["rpo_lineage"] = (
        [{"relation": "predecessor", "other_ico": p.get("identifier"),
          "other_name": p.get("fullName"), "valid_from": _d(p.get("validFrom"))}
         for p in entity.get("predecessors") or []]
        + [{"relation": "successor", "other_ico": s.get("identifier"),
            "other_name": s.get("fullName"), "valid_from": _d(s.get("validFrom"))}
           for s in entity.get("successors") or []])

    # stamp rpo_id on every child row
    for table, rows in out.items():
        if table != "rpo_entity":
            for r in rows:
                r["rpo_id"] = rpo_id
    return out


# --------------------------------------------------------------------------- #
# Load into DuckDB
# --------------------------------------------------------------------------- #
def init_schema(conn, schema_sql_path: Path) -> None:
    conn.execute(Path(schema_sql_path).read_text(encoding="utf-8"))


def load_entity(conn, parsed: dict[str, list[dict]], meta: dict) -> None:
    """Idempotent per entity: delete-then-insert keyed on rpo_id."""
    prov = {"source": "rpo", "source_url": meta.get("url"),
            "fetched_at": meta.get("fetched_at"), "provenance": "observed"}
    rpo_id = parsed["rpo_entity"][0]["rpo_id"]
    for table, rows in parsed.items():
        conn.execute(f"DELETE FROM {table} WHERE rpo_id = ?", [rpo_id])
        for row in rows:
            full = {**row, **prov}
            cols = ", ".join(full.keys())
            ph = ", ".join("?" for _ in full)
            conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({ph})",
                         list(full.values()))
    if meta.get("path"):
        conn.execute(
            "INSERT INTO rpo_raw (rpo_id, url, path, sha256, fetched_at) "
            "VALUES (?, ?, ?, ?, ?)",
            [rpo_id, meta["url"], meta["path"], meta["sha256"], meta["fetched_at"]])


def sync_entities(conn, rpo_ids: Iterable[int], raw_dir: Path,
                  fetcher: Fetcher = _default_fetcher) -> int:
    """Fetch + parse + load a set of entities. Returns count loaded."""
    n = 0
    for rid in rpo_ids:
        payload, meta = get_entity(rid, fetcher=fetcher, raw_dir=raw_dir)
        load_entity(conn, parse_entity(payload), meta)
        n += 1
    return n


def modified_since(date_iso: str, fetcher: Fetcher = _default_fetcher,
                   **extra) -> list[int]:
    """Ids of entities modified since a date (incremental sync entry point).
    NOTE: capped at 500 results per call — page by narrowing date windows."""
    results, _ = search(fetcher=fetcher,
                        dbModificationDateAfter=date_iso, **extra)
    return [r["id"] for r in results]
