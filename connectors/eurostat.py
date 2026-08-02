"""Eurostat macro connector (via DBnomics) — the M2.1 macro control.

Government purchases of goods, services and capital in the NATIONAL ACCOUNTS: for
general government (S.13), intermediate consumption (P.2) + gross fixed capital
formation (P.51g). That is the macro counterpart of what § 5b invoices are — the
part of the state budget spent buying things — so it is the independent aggregate
the observed matrix is reconciled against in M2.1.

Pattern adapted (not copied) from AGORA's DBnomics connector: query by DIMENSIONS
(order-independent, robust to code layout), parse `series.docs[0]`. The fetch layer
is injectable so tests replay a fixture and never touch the network. On any failure
the caller gets None and the macro reconciliation ships as `no_control` — an honest
gap, never a fabricated total.
"""
from __future__ import annotations

import json
import urllib.parse
import urllib.request
from typing import Callable, Optional

Fetcher = Callable[[str], str]
BASE = "https://api.db.nomics.world/v22/series"
DATASET = "gov_10a_main"          # Main aggregates of general government
PROVIDER = "Eurostat"
# government purchases = intermediate consumption + gross fixed capital formation
NA_ITEMS = ("P2", "P51G")


def series_url(na_item: str, geo: str = "SK") -> str:
    dims = {"freq": ["A"], "unit": ["MIO_EUR"], "sector": ["S13"],
            "na_item": [na_item], "geo": [geo]}
    q = urllib.parse.urlencode({
        "dimensions": json.dumps(dims, separators=(",", ":")),
        "observations": "1"})
    return f"{BASE}/{PROVIDER}/{DATASET}?{q}"


def _default_fetcher(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "eSK/0.1 (research)"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8")


def parse_series(payload_text: str) -> dict:
    """DBnomics one-series payload → {year: value}. MIO_EUR is converted to EUR."""
    doc = json.loads(payload_text)
    docs = (doc.get("series") or {}).get("docs") or []
    if not docs:
        return {}
    d = docs[0]
    periods = d.get("period") or d.get("original_period") or []
    values = d.get("value") or []
    out = {}
    for per, val in zip(periods, values):
        if val is None or (isinstance(val, str) and val.upper() in ("NA", "NAN")):
            continue
        try:
            y = int(str(per)[:4]); out[y] = float(val) * 1_000_000.0
        except (ValueError, TypeError):
            continue
    return out


def fetch_gov_purchases(geo: str = "SK",
                        fetcher: Fetcher = _default_fetcher) -> Optional[dict]:
    """{na_item: {year: eur}} for P.2 and P.51g. Returns None if BOTH series fail —
    the caller then ships the macro reconciliation as no_control."""
    out = {}
    for na in NA_ITEMS:
        try:
            out[na] = parse_series(fetcher(series_url(na, geo)))
        except Exception:
            out[na] = {}
    if not any(out.values()):
        return None
    return out


def purchases_for_year(gov: dict, year: int) -> Optional[float]:
    """P.2 + P.51g for one year (EUR), or None if neither series has it."""
    if not gov:
        return None
    parts = [gov.get(na, {}).get(year) for na in NA_ITEMS]
    parts = [p for p in parts if p is not None]
    return sum(parts) if parts else None
