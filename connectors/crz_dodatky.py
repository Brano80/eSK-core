"""Read a contract's amendments off its own crz.gov.sk page.

Why scraping: verified 2026-07-21 that amendment records have their own crz_id
(exposed in the page link) yet are NOT emitted in the daily export. Control test:
in dump 2025-12-23 both parent contracts are present and amendment id 11797555,
published the same day, is absent. There is no query API (DATA-SK §CRZ). The page
is server-rendered — no XHR endpoint to call instead (checked in a browser).

What it yields, per contract: the two header amounts and one row per amendment
with its own id, number, date, signed amount, and both parties.

Rate discipline: crz.gov.sk permits ~1 request / 2 s in daytime and issues
hour-long blocks when pushed. `sync_contract` takes an injectable fetcher and does
NOT sleep; pacing belongs to the runner (scripts/scrape_dodatky.py), so tests stay
instant and the politeness policy lives in one place.
"""
from __future__ import annotations

import hashlib
import re
import urllib.error
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable

from connectors.rpo import _ssl_context

ROOT_URL = "https://www.crz.gov.sk"
USER_AGENT = "eSK/0.1 (research; public register)"
Fetcher = Callable[[str], str]

MONTHS = {"január": 1, "februára": 2, "február": 2, "januára": 1, "marec": 3,
          "marca": 3, "apríl": 4, "apríla": 4, "máj": 5, "mája": 5, "jún": 6,
          "júna": 6, "júl": 7, "júla": 7, "august": 8, "augusta": 8,
          "september": 9, "septembra": 9, "október": 10, "októbra": 10,
          "november": 11, "novembra": 11, "december": 12, "decembra": 12}

_AMOUNT = re.compile(r"(-?\s*[\d\s ]{1,20},\d{2})\s*€")
_LINK_ID = re.compile(r"/(\d+)-[a-z]{2}/")


def page_urls(crz_id: int) -> list[str]:
    """CRZ serves contracts under TWO mutually exclusive paths.

    Verified 2026-07-22: `/zmluva/<id>/` resolves for recent contracts and 404s
    for older ones, while `/<id>/` does the exact opposite (checked both ways on
    10088200 and 3717731). The cutover sits around 2020-10, but the boundary is
    not documented, so both are tried rather than guessed from a date.

    Getting this wrong is what made 33 reachable contracts look permanently gone
    (D-022) — every one of them was live at the other path."""
    i = int(crz_id)
    return [f"{ROOT_URL}/zmluva/{i}/", f"{ROOT_URL}/{i}/"]


def page_url(crz_id: int) -> str:
    """The primary candidate. Kept for callers that only need a label."""
    return page_urls(crz_id)[0]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _default_fetcher(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=60, context=_ssl_context()) as r:
        raw = r.read()
    for enc in ("utf-8", "cp1250"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def parse_amount(txt: str | None) -> float | None:
    """'528 396,63 €' -> 528396.63 ; '-4 152,55 €' -> -4152.55"""
    if not txt:
        return None
    m = _AMOUNT.search(txt)
    if not m:
        return None
    s = m.group(1).replace(" ", "").replace(" ", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def parse_date(day: str, month: str, year: str):
    """The page splits the date into three spans: '14.' 'Február' '2025'."""
    try:
        d = int(str(day).strip().rstrip("."))
        y = int(str(year).strip())
    except (TypeError, ValueError):
        return None
    m = MONTHS.get(str(month).strip().lower())
    if not m:
        return None
    try:
        return datetime(y, m, d).date().isoformat()
    except ValueError:
        return None


class _TableParser(HTMLParser):
    """Collect the amendments table. One table.table_list per contract page."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows: list[dict] = []
        self._in_table = self._in_body = False
        self._row: dict | None = None
        self._cell: str | None = None
        self._buf: list[str] = []
        self._spans: list[str] = []
        self._in_span = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        cls = a.get("class", "")
        if tag == "table" and "table_list" in cls:
            self._in_table = True
        elif tag == "tbody" and self._in_table:
            self._in_body = True
        elif tag == "tr" and self._in_body:
            self._row = {"spans": [], "href": None}
        elif tag == "td" and self._row is not None:
            self._cell = next((c for c in cls.split() if c.startswith("cell")), None)
            self._buf, self._spans = [], []
        elif tag == "span" and self._cell:
            self._in_span = True
            self._spans.append("")
        elif tag == "a" and self._cell == "cell2" and self._row is not None:
            self._row["href"] = a.get("href")

    def handle_data(self, data):
        if self._cell:
            self._buf.append(data)
            if self._in_span and self._spans:
                self._spans[-1] += data

    def handle_endtag(self, tag):
        if tag == "span":
            self._in_span = False
        elif tag == "td" and self._cell and self._row is not None:
            self._row[self._cell] = " ".join("".join(self._buf).split())
            if self._cell == "cell1":
                self._row["spans"] = [s.strip() for s in self._spans if s.strip()]
            elif self._cell == "cell2":
                self._row["cell2_spans"] = [s.strip() for s in self._spans if s.strip()]
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self.rows.append(self._row)
            self._row = None
        elif tag == "tbody":
            self._in_body = False
        elif tag == "table":
            self._in_table = False


def parse_contract_page(html: str, crz_id: int) -> dict:
    """Header amounts + one dict per amendment. A page with no amendments is
    normal and yields an empty list, not an error."""
    header = {"crz_id": int(crz_id),
              "zmluvne_dohodnuta": None, "celkova": None}
    for key, label in (("zmluvne_dohodnuta", "Zmluvne dohodnutá čiastka"),
                       ("celkova", "Celková čiastka")):
        i = html.find(label)
        if i >= 0:
            header[key] = parse_amount(html[i:i + 400])

    p = _TableParser()
    p.feed(html)
    out = []
    for n, r in enumerate(p.rows, start=1):
        href = r.get("href") or ""
        m = _LINK_ID.search(href)
        spans = r.get("spans") or []
        cell2_spans = r.get("cell2_spans") or []
        full = r.get("cell2") or ""
        cislo = cell2_spans[-1] if cell2_spans else None
        nazov = full[:-len(cislo)].strip() if cislo and full.endswith(cislo) else full
        out.append({
            "dodatok_crz_id": int(m.group(1)) if m else None,
            "parent_crz_id": int(crz_id), "poradie": n,
            "cislo": cislo, "nazov": nazov or None,
            "amount_eur": parse_amount(r.get("cell3")),
            "date_published": parse_date(*spans[:3]) if len(spans) >= 3 else None,
            "dodavatel": r.get("cell4"), "objednavatel": r.get("cell5"),
            "page_url": page_url(crz_id)})

    amounts = [d["amount_eur"] for d in out if d["amount_eur"] is not None]
    s = sum(amounts)
    base, total = header["zmluvne_dohodnuta"], header["celkova"]
    header["n_dodatkov"] = len(out)
    header["sum_dodatkov"] = s
    header["residual"] = (round(total - (base + s), 2)
                          if base is not None and total is not None else None)
    header["reconciles"] = (header["residual"] is not None
                            and abs(header["residual"]) < 0.02)
    return {"header": header, "dodatky": out}


SEARCH_URL = (ROOT_URL + "/2171273-sk/centralny-register-zmluv/"
              "?nazov={number}&ID=2171273")
_DOPLNENA = re.compile(r"Doplnen", re.I)
_ROW = re.compile(r"<tr\b.*?</tr>", re.S | re.I)
_HREF_ID = re.compile(r'href="[^"]*?/(\d{4,})[-/]')
_TAGS = re.compile(r"<[^>]+>")


AMENDED_URL = (ROOT_URL + "/doplnene-zmluvy/?art_datum_zverejnene_od={od}"
               "&art_datum_zverejnene_do={do}&page={page}")


def amended_url(year: int, month: int, page: int = 0) -> str:
    """One month of CRZ's own listing of amended contracts, `page` 0-based.

    Sliced by month on purpose. The listing degrades badly with offset — page 250
    responds, page 3000 times out past 45 s — so the walk stays shallow instead of
    paging deep into a single unbounded list."""
    import calendar
    last = calendar.monthrange(year, month)[1]
    return AMENDED_URL.format(od=f"1.{month}.{year}",
                              do=f"{last}.{month}.{year}", page=int(page))


def search_url(contract_number: str) -> str:
    from urllib.parse import quote
    return SEARCH_URL.format(number=quote(str(contract_number), safe=""))


def parse_listing(html: str) -> list[dict]:
    """Rows of a search listing: (crz_id, doplnena).

    Matches the row's TEXT for the amendment marker rather than a specific
    element. Deliberate: the exact markup could not be captured (the browser
    tool's guard blocks innerHTML on query-string pages), and text matching is
    what was actually validated by hand against 10 contracts of known status —
    7 amended marked, 3 unamended unmarked. Anchoring on an unverified class
    name would be a guess dressed as precision.
    """
    out, body = [], html
    i = body.lower().find("<tbody")
    if i >= 0:
        body = body[i:]
    for row in _ROW.findall(body):
        m = _HREF_ID.search(row)
        if not m:
            continue
        text = _TAGS.sub(" ", row)
        out.append({"crz_id": int(m.group(1)),
                    "doplnena": bool(_DOPLNENA.search(text))})
    return out


def init_schema(conn, schema_sql_path, migrate: bool = False) -> None:
    """`migrate=True` drops the parsed tables so a changed schema actually takes
    effect. CREATE TABLE IF NOT EXISTS is silent about drift, and the raw ledger
    is never dropped — the pages are on disk and reparse rebuilds everything."""
    if migrate:
        for t in ("crz_dodatok_page", "crz_contract_page"):
            conn.execute(f"DROP TABLE IF EXISTS {t}")
    conn.execute(Path(schema_sql_path).read_text(encoding="utf-8"))


def load(conn, parsed: dict, body: str | None = None) -> int:
    h, rows = parsed["header"], parsed["dodatky"]
    cid, now = h["crz_id"], _now()
    if body is not None:
        conn.execute("DELETE FROM crz_page_raw WHERE crz_id = ?", [cid])
        conn.execute("INSERT INTO crz_page_raw (crz_id, url, sha256, body, "
                     "fetched_at, provenance) VALUES (?,?,?,?,?, 'observed')",
                     [cid, page_url(cid),
                      hashlib.sha256(body.encode("utf-8")).hexdigest(), body, now])
    conn.execute("DELETE FROM crz_contract_page WHERE crz_id = ?", [cid])
    conn.execute("INSERT INTO crz_contract_page (crz_id, zmluvne_dohodnuta, celkova,"
                 " n_dodatkov, sum_dodatkov, residual, reconciles, fetched_at,"
                 " provenance) VALUES (?,?,?,?,?,?,?,?, 'observed')",
                 [cid, h["zmluvne_dohodnuta"], h["celkova"], h["n_dodatkov"],
                  h["sum_dodatkov"], h["residual"], h["reconciles"], now])
    conn.execute("DELETE FROM crz_dodatok_page WHERE parent_crz_id = ?", [cid])
    for d in rows:
        # every row is kept, with or without a link id (D-023)
        # NAMED columns, never positional: a positional INSERT against a table
        # created by an earlier schema silently writes into the wrong columns.
        # That is exactly what happened when the key changed (D-024).
        conn.execute(
            "INSERT OR REPLACE INTO crz_dodatok_page (parent_crz_id, poradie,"
            " dodatok_crz_id, cislo, nazov, amount_eur, date_published, dodavatel,"
            " objednavatel, page_url, fetched_at, provenance)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?, 'observed')",
            [d["parent_crz_id"], d["poradie"], d["dodatok_crz_id"], d["cislo"],
             d["nazov"], d["amount_eur"], d["date_published"], d["dodavatel"],
             d["objednavatel"], d.get("page_url") or page_url(cid), now])
    return len(rows)


def sync_contract(conn, crz_id: int, fetcher: Fetcher = _default_fetcher) -> dict:
    """Fetch one contract page, archive it verbatim, parse and load. No sleeping.

    Tries both URL patterns. A 404 on the first is NOT a missing contract — it is
    the other era of the register — so only failure on BOTH is a real absence."""
    last_err = None
    for url in page_urls(crz_id):
        try:
            body = fetcher(url)
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):
                last_err = e
                continue
            raise
        parsed = parse_contract_page(body, crz_id)
        parsed["header"]["page_url"] = url
        for d in parsed["dodatky"]:
            d["page_url"] = url
        load(conn, parsed, body=body)
        return parsed["header"]
    raise last_err
