"""registeruz connector — Register účtovných závierok (registeruz.sk).

Every Slovak entity's filed financial statements. Chain of objects:
    účtovná jednotka (unit) 1—N účtovná závierka (statement) 1—N
    účtovný výkaz (report, with structured tables OR PDF attachments).

Verified live 2026-07-11:
  * lookup by IČO works: /api/uctovne-jednotky?ico=...  (+ delta sync via
    zmenene-od / pokracovat-za-id / max-zaznamov pagination)
  * unit carries DIČ — second entity-resolution key besides IČO
  * IFRS + consolidated filers (the LARGEST companies: ESET is the live
    example) file PDFs only: vykaz.obsah == {} and numbers sit in prilohy.
    Slovak-GAAP filers (Arca is the live example) deliver structured
    obsah.tabulky as POSITIONAL string arrays keyed by idSablony template.

Same rules as connectors/rpo.py: stdlib-only, injectable fetcher (tests replay
fixtures), raw-payload ledger, register-faithful parsing (no interpretation:
positional values stay positional until a template/semantic layer exists),
provenance on every row. TLS via rpo._ssl_context.
License: registeruz data is public sector information (open use).
"""
from __future__ import annotations

import hashlib
import json
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Optional

from connectors.rpo import _ssl_context

BASE_URL = "https://www.registeruz.sk/cruz-public/api"
USER_AGENT = "eSK/0.1 (research; contact: repo owner)"
MIN_INTERVAL_S = 0.5

Fetcher = Callable[[str], str]
_last_call = [0.0]
_SSL_CTX = _ssl_context()


def _default_fetcher(url: str) -> str:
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


def fetch_json(url: str, raw_dir: Optional[Path] = None,
               fetcher: Fetcher = _default_fetcher) -> tuple[dict, dict]:
    body = fetcher(url)
    meta = {"url": url,
            "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
            "fetched_at": _now(), "path": None}
    if raw_dir is not None:
        raw_dir = Path(raw_dir)
        raw_dir.mkdir(parents=True, exist_ok=True)
        name = urllib.parse.quote(url.removeprefix(BASE_URL).strip("/"), safe="")
        path = raw_dir / f"{name[:180]}.json"
        path.write_text(body, encoding="utf-8")
        meta["path"] = str(path)
    return json.loads(body), meta


# ------------------------------ URLs -------------------------------------- #
def units_url(**params) -> str:
    clean = {k: v for k, v in params.items() if v not in (None, "")}
    return f"{BASE_URL}/uctovne-jednotky?{urllib.parse.urlencode(clean)}"


def unit_url(unit_id: int) -> str:
    return f"{BASE_URL}/uctovna-jednotka?id={unit_id}"


def statement_url(statement_id: int) -> str:
    return f"{BASE_URL}/uctovna-zavierka?id={statement_id}"


def report_url(report_id: int) -> str:
    return f"{BASE_URL}/uctovny-vykaz?id={report_id}"


# ------------------------------ fetch ------------------------------------- #
def find_unit_ids(ico: str, fetcher: Fetcher = _default_fetcher,
                  raw_dir: Optional[Path] = None) -> list[int]:
    """Unit ids for an IČO. API requires zmenene-od: use epoch-wide window."""
    url = units_url(ico=ico, **{"zmenene-od": "2000-01-01",
                                "max-zaznamov": 10})
    payload, _ = fetch_json(url, raw_dir, fetcher)
    return payload.get("id", [])


def get_unit(unit_id: int, fetcher: Fetcher = _default_fetcher,
             raw_dir: Optional[Path] = None) -> tuple[dict, dict]:
    return fetch_json(unit_url(unit_id), raw_dir, fetcher)


def get_statement(statement_id: int, fetcher: Fetcher = _default_fetcher,
                  raw_dir: Optional[Path] = None) -> tuple[dict, dict]:
    return fetch_json(statement_url(statement_id), raw_dir, fetcher)


def get_report(report_id: int, fetcher: Fetcher = _default_fetcher,
               raw_dir: Optional[Path] = None) -> tuple[dict, dict]:
    return fetch_json(report_url(report_id), raw_dir, fetcher)


# ------------------------------ parse ------------------------------------- #
def _num(raw: str) -> Optional[float]:
    """'' -> None; otherwise strict float. Register-faithful: on anything
    unparseable, keep None in value_num — value_raw retains the verbatim cell."""
    if raw is None or raw == "":
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def parse_unit(u: dict) -> dict:
    return {"ruz_unit_id": u["id"], "ico": u.get("ico"), "dic": u.get("dic"),
            "name": u.get("nazovUJ"), "nace": u.get("skNace"),
            "legal_form": u.get("pravnaForma"),
            "size_code": u.get("velkostOrganizacie"),
            "ownership_type": u.get("druhVlastnictva"),
            "street": u.get("ulica"), "municipality": u.get("mesto"),
            "psc": u.get("psc"), "region_code": u.get("kraj"),
            "district_code": u.get("okres"), "sidlo_code": u.get("sidlo"),
            "established": u.get("datumZalozenia"),
            "consolidated": u.get("konsolidovana"),
            "source_system": u.get("zdrojDat"),
            "last_modified": u.get("datumPoslednejUpravy")}


def parse_statement(s: dict) -> dict:
    return {"ruz_statement_id": s["id"], "ruz_unit_id": s.get("idUJ"),
            "period_from": s.get("obdobieOd"), "period_to": s.get("obdobieDo"),
            "compiled_to": s.get("datumZostaveniaK"),
            "statement_type": s.get("typ"),
            # absent flag == individual filing (verified live: 6500234)
            "consolidated": bool(s.get("konsolidovana", False)),
            "date_filed": s.get("datumPodania"),
            "date_compiled": s.get("datumZostavenia"),
            "date_approved": s.get("datumSchvalenia"),
            "auditor_report_date": s.get("datumPrilozeniaSpravyAuditora"),
            "source_system": s.get("zdrojDat"),
            "last_modified": s.get("datumPoslednejUpravy")}


def parse_report(r: dict) -> dict[str, object]:
    """-> {'ruz_report': row, 'ruz_report_value': rows, 'ruz_attachment': rows}"""
    obsah = r.get("obsah") or {}
    tabulky = obsah.get("tabulky") or []
    title = obsah.get("titulnaStrana") or {}
    report_row = {
        "ruz_report_id": r["id"],
        "ruz_statement_id": r.get("idUctovnejZavierky"),
        "template_id": r.get("idSablony"),
        "has_structured": bool(tabulky),
        "accessibility": r.get("pristupnostDat"),
        "tax_office_code": r.get("kodDanovehoUradu"),
        "title_ico": title.get("ico"), "title_dic": title.get("dic"),
        "title_unit_type": title.get("typUctovnejJednotky"),
        "source_system": r.get("zdrojDat"),
        "last_modified": r.get("datumPoslednejUpravy"),
    }
    values = []
    for t_idx, tab in enumerate(tabulky):
        nazov = tab.get("nazov") or {}
        for pos, raw in enumerate(tab.get("data") or []):
            values.append({"ruz_report_id": r["id"], "table_idx": t_idx,
                           "table_name_sk": nazov.get("sk"),
                           "table_name_en": nazov.get("en"),
                           "position": pos, "value_raw": raw,
                           "value_num": _num(raw)})
    attachments = [{"ruz_report_id": r["id"], "attachment_id": a.get("id"),
                    "name": a.get("meno"), "mime_type": a.get("mimeType"),
                    "size_bytes": a.get("velkostPrilohy"),
                    "pages": a.get("pocetStran"), "language": a.get("jazyk"),
                    "digest_sha256": a.get("digest")}
                   for a in r.get("prilohy") or []]
    return {"ruz_report": [report_row], "ruz_report_value": values,
            "ruz_attachment": attachments}


# ------------------------------ load -------------------------------------- #
def init_schema(conn, schema_sql_path: Path) -> None:
    conn.execute(Path(schema_sql_path).read_text(encoding="utf-8"))


def _insert(conn, table: str, row: dict, prov: dict) -> None:
    full = {**row, **prov}
    cols = ", ".join(full.keys())
    ph = ", ".join("?" for _ in full)
    conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({ph})",
                 list(full.values()))


def _prov(meta: dict) -> dict:
    return {"source": "registeruz", "source_url": meta.get("url"),
            "fetched_at": meta.get("fetched_at"), "provenance": "observed"}


def load_unit(conn, row: dict, meta: dict) -> None:
    conn.execute("DELETE FROM ruz_unit WHERE ruz_unit_id = ?",
                 [row["ruz_unit_id"]])
    _insert(conn, "ruz_unit", row, _prov(meta))


def load_statement(conn, row: dict, meta: dict) -> None:
    conn.execute("DELETE FROM ruz_statement WHERE ruz_statement_id = ?",
                 [row["ruz_statement_id"]])
    _insert(conn, "ruz_statement", row, _prov(meta))


def load_report(conn, parsed: dict, meta: dict) -> None:
    rid = parsed["ruz_report"][0]["ruz_report_id"]
    for table in ("ruz_report", "ruz_report_value", "ruz_attachment"):
        conn.execute(f"DELETE FROM {table} WHERE ruz_report_id = ?", [rid])
        for row in parsed[table]:
            _insert(conn, table, row, _prov(meta))
    if meta.get("path"):
        conn.execute("INSERT INTO ruz_raw (object_id, url, path, sha256, "
                     "fetched_at) VALUES (?, ?, ?, ?, ?)",
                     [rid, meta["url"], meta["path"], meta["sha256"],
                      meta["fetched_at"]])


def sync_unit_by_ico(conn, ico: str, statement_ids: Optional[Iterable[int]] = None,
                     fetcher: Fetcher = _default_fetcher,
                     raw_dir: Optional[Path] = None,
                     latest_k: Optional[int] = None) -> dict:
    """Full pull for one IČO: unit(s) -> selected/all statements -> reports.
    Returns counts. statement_ids=None pulls ALL statements of each unit.
    latest_k limits to the most recent K statements per unit — statement id is a
    monotonic-with-time surrogate, so the largest ids ≈ newest filings. Use it to
    get recent revenue fast without paying for the full 15-year history."""
    counts = {"units": 0, "statements": 0, "reports": 0}
    for uid in find_unit_ids(ico, fetcher, raw_dir):
        unit, meta = get_unit(uid, fetcher, raw_dir)
        load_unit(conn, parse_unit(unit), meta)
        counts["units"] += 1
        wanted = (set(statement_ids) if statement_ids is not None
                  else set(unit.get("idUctovnychZavierok") or []))
        ids = sorted(wanted)
        if latest_k is not None:
            ids = ids[-latest_k:]
        for sid in ids:
            st, smeta = get_statement(sid, fetcher, raw_dir)
            load_statement(conn, parse_statement(st), smeta)
            counts["statements"] += 1
            for rid in st.get("idUctovnychVykazov") or []:
                rep, rmeta = get_report(rid, fetcher, raw_dir)
                load_report(conn, parse_report(rep), rmeta)
                counts["reports"] += 1
    return counts

# ---------------------- report templates (revenue mapping) ---------------- #
# /api/sablona?id={idSablony} returns the template: tabulky -> riadky (cisloRiadku,
# text, oznacenie) + pocetDatovychStlpcov. A report's obsah.tabulky[].data is stored
# row-major (left-to-right), so a cell's position is deterministic from the template.

def template_url(template_id: int) -> str:
    return f"{BASE_URL}/sablona?id={template_id}"


def get_template(template_id: int, fetcher: Fetcher = _default_fetcher,
                 raw_dir: Optional[Path] = None) -> tuple[dict, dict]:
    return fetch_json(template_url(template_id), raw_dir, fetcher)


def revenue_cell(template: dict) -> Optional[tuple]:
    """(income_table_idx, revenue_position) for NET TURNOVER in a POD-style income
    statement, else None. Position is deterministic because report data is
    row-major: position = (cisloRiadku - 1) * pocetDatovychStlpcov, + 0 for the
    CURRENT accounting period (first data column). Prefers 'Cisty obrat' (line 1,
    statutory net turnover since the 2014 layout); falls back to 'Vynosy z
    hospodarskej cinnosti spolu'. Generic - do not hardcode per template id."""
    for tidx, tab in enumerate(template.get("tabulky", [])):
        nazov = ((tab.get("nazov") or {}).get("sk") or "").lower()
        if "ziskov a str" not in nazov:
            continue
        ncols = tab.get("pocetDatovychStlpcov") or 2
        for want in ("čistý obrat", "výnosy z hospodárskej činnosti spolu"):
            for r in tab.get("riadky", []):
                txt = ((r.get("text") or {}).get("sk") or "").lower()
                if txt.startswith(want) and r.get("cisloRiadku"):
                    return (tidx, (int(r["cisloRiadku"]) - 1) * ncols)
    return None
