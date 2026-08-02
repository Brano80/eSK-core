"""Konektor B — eurofondy (ITMS2014+ v2 OpenData API). EU-fond tok, IČO-kľúč.

Auth: dátové endpointy sú ANONYMNÉ (bez účtu); Basic len na /workflow. Endpointy v2 (pripnuté na swagger 2026-07-31):
  /v2/projekty/vrealizacii , /v2/projekty/ukoncene   → grant (projekt→prijímateľ→NFP)
  /v2/uctovneDoklady                                 → realizovaný tok (vlastník→dodávateľ→suma)
  /v2/nezrovnalost                                   → neutrálna atribútová vrstva
  /v2/subjekty/{id}                                  → detail subjektu (IČO)

Parsery berú JSON záznamy (dict) → štruktúrované riadky; IČO cez kanonický
norm_ico; injektovateľný fetcher (offline testy). Presné stránkovanie collection
odpovedí sa doladí na živej (auth) odpovedi — polia sú pripnuté na v2 swagger.

DPIA: ukladáme len IČO/DIČ + biznis polia; adresu subjektu (obec/psc/ulica)
NEČÍTAME. Záznam bez platného IČO kľúčovej entity sa spočíta (eu_ingest_log).
"""
from __future__ import annotations

import base64
import json
import ssl
import urllib.request
from urllib.parse import urlencode
from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from entity.resolve import norm_ico              # jediný kanonický IČO normalizér

BASE = "https://opendata.itms2014.sk"
ENDPOINTS = {
    "projekty_vrealizacii": "/v2/projekty/vrealizacii",
    "projekty_ukoncene":    "/v2/projekty/ukoncene",
    "uctovne_doklady":      "/v2/uctovneDoklady",
    "nezrovnalost":         "/v2/nezrovnalost",
}


def plain_fetcher() -> Callable[[str], dict]:
    """Anonymný fetcher — dátové endpointy ITMS v2 auth NEVYŽADUJÚ (overené zo
    swagger `security` + naživo 2026-07-31). Auth treba len na /v2/workflow."""
    ctx = ssl.create_default_context()

    def fetch(url: str) -> dict:
        req = urllib.request.Request(url, headers={
            "Accept": "application/json", "User-Agent": "eSK digital twin (research)"})
        with urllib.request.urlopen(req, timeout=120, context=ctx) as r:
            return json.loads(r.read().decode("utf-8"))
    return fetch


def basic_fetcher(user: str, pw: str) -> Callable[[str], dict]:
    """Vráti fetcher, ktorý ťahá JSON z ITMS v2 cez HTTP Basic auth."""
    token = base64.b64encode(f"{user}:{pw}".encode()).decode()
    ctx = ssl.create_default_context()

    def fetch(url: str) -> dict:
        req = urllib.request.Request(url, headers={
            "Authorization": f"Basic {token}",
            "Accept": "application/json",
            "User-Agent": "eSK digital twin (research)"})
        with urllib.request.urlopen(req, timeout=120, context=ctx) as r:
            return json.loads(r.read().decode("utf-8"))
    return fetch


def fetch_all(fetcher, endpoint: str, limit: int = 10000, params: dict | None = None,
              max_pages: int | None = None):
    """Kurzorovo prejde ITMS v2 list-endpoint cez `minId`. Odpoveď je JSON pole;
    ďalšia strana = minId = max(id) z aktuálnej. Generuje záznamy (streamované).
    Ochrana proti nekonečnu: končí keď strana je kratšia než limit, prázdna, alebo
    keď sa kurzor neposunie."""
    min_id = 0
    pages = 0
    while True:
        q = dict(params or {}); q["limit"] = limit; q["minId"] = min_id
        batch = fetcher(f"{BASE}{endpoint}?{urlencode(q)}")
        if not isinstance(batch, list) or not batch:
            return
        for rec in batch:
            yield rec
        ids = [r.get("id") for r in batch if isinstance(r, dict) and r.get("id") is not None]
        new_min = max(ids) if ids else None
        pages += 1
        if new_min is None or new_min <= min_id or len(batch) < limit \
           or (max_pages and pages >= max_pages):
            return
        min_id = new_min


# ---- pomocníci ---------------------------------------------------------------

def _ico(link) -> str | None:
    """IČO z SubjektLink/Subjekt dictu cez kanonický normalizér."""
    return norm_ico((link or {}).get("ico"))


def _to_date(s):
    if not s:
        return None
    s = str(s)
    try:                                           # ISO datetime (…T…Z) alebo date
        return datetime.fromisoformat(s.replace("Z", "+00:00")).date()
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(s[:10], fmt).date()
        except ValueError:
            continue
    return None


def _links(val) -> list:
    """Vytiahni zoznam link-dictov z collection hodnoty (list, alebo dict s
    poľom vnútri) — collection wrappery ITMS. Bezpečné na neznámy presný tvar."""
    if isinstance(val, list):
        return val
    if isinstance(val, dict):
        for k in ("data", "items", "polozky", "hodnoty"):
            if isinstance(val.get(k), list):
                return val[k]
    return []


def _first_kod(val):
    ls = _links(val)
    return (ls[0] or {}).get("kod") if ls else None


# ---- parsery: JSON záznamy -> (riadky, počty) --------------------------------

def _counts(dataset, total, kept, no_ico):
    return dict(dataset=dataset, rows_total=total, rows_with_ico=kept,
                rows_no_ico=no_ico, fetched_at=datetime.now(timezone.utc))


def parse_projects(records: Iterable[dict], stav: str | None = None):
    fetched = datetime.now(timezone.utc)
    rows, total, no_ico = [], 0, 0
    for r in records:
        total += 1
        prij = ((r.get("prijimatel") or {}).get("subjekt")) or {}
        ico = _ico(prij)
        if not ico:
            no_ico += 1
        rows.append({
            "kod": r.get("kod"), "itms_id": r.get("id"), "nazov": r.get("nazov"),
            "cislo_zmluvy": r.get("cisloZmluvy"), "prijimatel_ico": ico,
            "suma_zazmluvnena": r.get("sumaZazmluvnena"),
            "stav": stav or r.get("stav"),
            "vyzva_kod": (r.get("vyzva") or {}).get("kod"),
            "datum_ucinnosti_zmluvy": _to_date(r.get("datumUcinnostiZmluvy")),
            "fetched_at": fetched, "provenance": "observed"})
    return rows, _counts("eu_project", total, total - no_ico, no_ico)


def parse_payment_docs(records: Iterable[dict]):
    fetched = datetime.now(timezone.utc)
    rows, total, no_ico = [], 0, 0
    for r in records:
        total += 1
        # D-063: dodávateľ môže byť v jednom z DVOCH polí — subjekt alebo
        # dodavatel/obstarávateľ; ber prvé s platným IČO.
        dod = _ico(r.get("dodavatelSubjekt")) or _ico(r.get("dodavatelDodavatelObstaravatel"))
        if not dod:
            no_ico += 1
        rows.append({
            "itms_id": r.get("id"), "cislo_dokladu": r.get("cisloDokladu"),
            "vlastnik_ico": _ico(r.get("vlastnikDokladu")),
            "dodavatel_ico": dod,
            "celkova_vyska": r.get("celkovaVyskaDokladu"),
            # D-064: LIST endpoint dátum úhrady NENESIE (len detail). Ostáva NULL a
            # dopĺňa ho detail back-harvest (parse_doc_detail); fallback ak by ho
            # list niekedy predsa mal, je neškodný.
            "datum_uhrady": _to_date(r.get("datumUhrady")),
            "projekt_kod": _first_kod(r.get("projekty")),
            "typ": r.get("typ"),
            "fetched_at": fetched, "provenance": "observed"})
    return rows, _counts("eu_payment_doc", total, total - no_ico, no_ico)


def doc_detail_url(itms_id) -> str:
    """Detail jedného účtovného dokladu. Na rozdiel od LIST endpointu nesie
    datumVyhotovenia a (pri externých dokladoch) datumUhrady — D-064."""
    return f"{BASE}{ENDPOINTS['uctovne_doklady']}/{itms_id}"


def parse_doc_detail(rec: dict) -> dict:
    """Z detailu dokladu vytiahni LEN dátumy (oba 'observed', nič sa neodhaduje);
    IČO a suma sú už z bulk listu. datumUhrady je NULL pri interných dokladoch."""
    return {"itms_id": rec.get("id"),
            "datum_uhrady": _to_date(rec.get("datumUhrady")),
            "datum_vyhotovenia": _to_date(rec.get("datumVyhotovenia")),
            "fetched_at": datetime.now(timezone.utc)}


def parse_irregularities(records: Iterable[dict]):
    fetched = datetime.now(timezone.utc)
    rows, total, no_ico = [], 0, 0
    for r in records:
        total += 1
        dlznik = _ico(r.get("dlznik"))
        if not dlznik:
            no_ico += 1
        rows.append({
            "kod": r.get("kod"), "itms_id": r.get("id"), "dlznik_ico": dlznik,
            "projekt_kod": (r.get("projekt") or {}).get("kod"),
            "celkova_suma": r.get("celkovaSumaNezrovnalosti"),
            "suma_na_vymahanie": r.get("sumaNaVymahanie"),
            "datum_zistenia": _to_date(r.get("datumZistenia")),
            "druh": r.get("druhNezrovnalosti"), "stav": r.get("stav"),
            "fetched_at": fetched, "provenance": "observed"})
    return rows, _counts("eu_irregularity", total, total - no_ico, no_ico)


# ---- zápis (pomenované stĺpce, D-024) ----------------------------------------

def load_rows(conn, table: str, rows: list[dict]) -> int:
    if not rows:
        return 0
    cols = list(rows[0].keys())
    ph = ", ".join("?" * len(cols))
    conn.executemany(
        f"INSERT OR REPLACE INTO {table} ({', '.join(cols)}) VALUES ({ph})",
        [[r[c] for c in cols] for r in rows])
    return len(rows)


def log_ingest(conn, counts: dict) -> None:
    conn.execute("INSERT OR REPLACE INTO eu_ingest_log "
                 "(dataset, rows_total, rows_with_ico, rows_no_ico, fetched_at) "
                 "VALUES (?,?,?,?,?)",
                 [counts["dataset"], counts["rows_total"], counts["rows_with_ico"],
                  counts["rows_no_ico"], counts["fetched_at"]])
