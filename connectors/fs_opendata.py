"""Konektor A — Finančná správa (opendata): vrstva kvality dodávateľa.

IČO-kľúčové, datované, zdrojované atribúty pripojené k dodávateľom v matici
tokov. NEUTRÁLNE fakty — engine nerobí závery. Viď docs/connector-a-fs.md.

Formát: FS exporty sú **XML** (ZIP → jeden .xml, koreň ZoznamXY, záznam <ITEM>).
Streamujeme cez iterparse (zvládne aj veľký zoznam). Polia mapujeme podľa NÁZVU
elementu (odolné voči diakritike/podčiarkovníkom), pripnuté na reálnu štruktúru
overenú 2026-07-30.

Datasety a ich reálne polia:
  ds_dphz (§52/6, dôvody na zrušenie): ICO, IC_DPH, NAZOV, OBEC, PSC, ADRESA,
          ROK_PORUSENIA, DAT_ZVEREJNENIA
  ds_dphv (§52/8, vymazaní):           + DAT_VYMAZU
  ds_dsdd (§52/1a, dlžníci):           NAZOV_SUBJEKTU, CIASTKA, ULICA_CISLO, PSC,
          OBEC — **BEZ IČO** → nedá sa priamo kľúčovať; DPIA-ťažké. Odložené na
          name-resolution + sektorovú bránu; parser ich zatiaľ bez IČO NEUKLADÁ.

DPIA: neukladáme žiadne osobné identifikátory (meno/adresa). Riadok bez platného
IČO sa iba SPOČÍTA (fs_ingest_log), nikdy neuloží.
"""
from __future__ import annotations

import io
import ssl
import unicodedata
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Callable, Iterable
from datetime import date, datetime, timezone
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from entity.resolve import norm_ico              # jediný kanonický IČO normalizér

Fetcher = Callable[[str], bytes]

BASE = "https://report.financnasprava.sk"
DATASETS = {
    "vat_dereg":   f"{BASE}/ds_dphz.zip",   # §52/6   dôvody na zrušenie registrácie DPH
    "vat_deleted": f"{BASE}/ds_dphv.zip",   # §52/8   vymazaní platitelia DPH
    "tax_debtor":  f"{BASE}/ds_dsdd.zip",   # §52/1a  dlžníci (bez IČO — viď modul-docstring)
    # "reliability": f"{BASE}/ds_????.zip", # §52/18  index spoľahlivosti (kat. 194, URL pripnúť)
}


def dataset_url(key: str) -> str:
    if key not in DATASETS:
        raise KeyError(f"neznámy FS dataset: {key!r}; mám {sorted(DATASETS)}")
    return DATASETS[key]


def _default_fetcher(url: str) -> bytes:
    ctx = ssl.create_default_context()
    req = urllib.request.Request(url, headers={"User-Agent": "eSK digital twin (research)"})
    with urllib.request.urlopen(req, timeout=120, context=ctx) as r:
        return r.read()


# ---- rozbalenie ZIP -> XML záznamy (generator, streamované) --------------------

def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]           # zahoď namespace


def iter_items(raw_zip: bytes) -> Iterable[dict]:
    """Prvý .xml člen ZIP-u → generator dictov {TAG: text}, jeden na <ITEM>.
    iterparse + clear: pamäťovo bezpečné aj na veľkom zozname."""
    z = zipfile.ZipFile(io.BytesIO(raw_zip))
    member = next((n for n in z.namelist() if n.lower().endswith(".xml")),
                  z.namelist()[0])
    root_tag = None
    for ev, el in ET.iterparse(io.BytesIO(z.read(member)), events=("start", "end")):
        if ev == "start" and root_tag is None:
            root_tag = _local(el.tag)                     # koreň Zoznam…
            continue
        if ev == "end" and _local(el.tag) != root_tag and len(el):
            yield {_local(c.tag): (c.text or "").strip() or None for c in el}
            el.clear()


# ---- mapovanie podľa názvu elementu (odolné voči diakritike/podčiarknikom) -----

def _nh(h: str) -> str:
    s = unicodedata.normalize("NFKD", h or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return "".join(ch for ch in s.lower() if ch.isalnum())

_ALIASES = {
    "ico":        {"ico", "identifikacnecisloorganizacie", "idcorg"},
    "ic_dph":     {"icdph", "identifikacnecislopredan", "identifikacnecislopredandph"},
    "debt":       {"ciastka", "vyskanedoplatku", "sumanedoplatku", "nedoplatok"},
    "publish":    {"datzverejnenia", "datumzverejnenia", "datumzverejneniavzozname"},
    "reason_year":{"rokporusenia", "rok", "kalendarnyrok", "rokdovodov"},
    "delete":     {"datvymazu", "datumvymazu", "datumvymazuplatitela"},
    "index":      {"index", "indexdanovejspolahlivosti", "hodnotaindexu"},
    "valid_from": {"platnostod", "datumplatnostiod", "platneod"},
}


def _pick(row_nh: dict, field: str):
    for k, v in row_nh.items():
        if k in _ALIASES[field]:
            return (v or "").strip() or None if isinstance(v, str) else v
    return None


def _row_nh(row: dict) -> dict:
    return {_nh(k): v for k, v in row.items()}


def _to_date(s):
    if not s:
        return None
    s = str(s).strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d. %m. %Y", "%Y/%m/%d", "%d/%m/%Y", "%Y%m%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _to_num(s):
    if not s:
        return None
    s = str(s).replace("\xa0", "").replace(" ", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


# ---- parsery: XML záznamy -> (uložiteľné riadky, počty pre ingest_log) ----------

def _parse(rows: Iterable[dict], snapshot_date: date, source_url: str,
           build) -> tuple[list[dict], dict]:
    fetched = datetime.now(timezone.utc)
    kept, total, fo = [], 0, 0
    for r in rows:
        total += 1
        nh = _row_nh(r)
        ico = norm_ico(_pick(nh, "ico"))
        if not ico:                       # bez platného IČO → spočítať, neuložiť (DPIA)
            fo += 1
            continue
        rec = build(nh, ico)
        rec.update(ico=ico, snapshot_date=snapshot_date, source_url=source_url,
                   fetched_at=fetched, provenance="observed")
        kept.append(rec)
    counts = dict(snapshot_date=snapshot_date, rows_total=total,
                  rows_with_ico=len(kept), rows_fo_no_ico=fo,
                  source_url=source_url, fetched_at=fetched)
    return kept, counts


def parse_vat(rows, snapshot_date, source_url, status):
    """dphz → status='dereg_grounds', dphv → status='deleted'."""
    assert status in ("dereg_grounds", "deleted")
    def build(nh, ico):
        ry = _pick(nh, "reason_year")
        return {"ic_dph": _pick(nh, "ic_dph"), "status": status,
                "publish_date": _to_date(_pick(nh, "publish")),
                "reason_year": int(ry) if ry and str(ry).isdigit() else None,
                "delete_date": _to_date(_pick(nh, "delete")) if status == "deleted" else None}
    return _parse(rows, snapshot_date, source_url, build)


def parse_reliability(rows, snapshot_date, source_url):
    return _parse(rows, snapshot_date, source_url,
                  lambda nh, ico: {"index_class": _pick(nh, "index"),
                                   "valid_from": _to_date(_pick(nh, "valid_from"))})


def parse_debtors(rows, snapshot_date, source_url):
    """Zoznam dlžníkov NEMÁ IČO → každý riadok padne do 'bez IČO' a NEuloží sa
    (DPIA). Vracia (prázdne, počty) — kým nepribudne name-resolution + sekt. brána.
    Ponechané, aby ingest robil poctivý audit (koľko dlžníckych riadkov sme videli)."""
    return _parse(rows, snapshot_date, source_url,
                  lambda nh, ico: {"debt_amount": _to_num(_pick(nh, "debt"))})


# ---- zápis (pomenované stĺpce, D-024) -----------------------------------------

def load_rows(conn, table: str, rows: list[dict]) -> int:
    if not rows:
        return 0
    cols = list(rows[0].keys())
    ph = ", ".join("?" * len(cols))
    conn.executemany(
        f"INSERT OR REPLACE INTO {table} ({', '.join(cols)}) VALUES ({ph})",
        [[r[c] for c in cols] for r in rows])
    return len(rows)


def log_ingest(conn, dataset: str, counts: dict) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO fs_ingest_log "
        "(dataset, snapshot_date, rows_total, rows_with_ico, rows_fo_no_ico, "
        " source_url, fetched_at) VALUES (?,?,?,?,?,?,?)",
        [dataset, counts["snapshot_date"], counts["rows_total"],
         counts["rows_with_ico"], counts["rows_fo_no_ico"],
         counts["source_url"], counts["fetched_at"]])
