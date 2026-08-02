"""CRZ connector — Centrálny register zmlúv (crz.gov.sk).

Every Slovak state contract since 2011. NO query API (verified 2026-07-10):
the machine channel is nightly differential ZIP dumps,
    https://www.crz.gov.sk/export/<YYYY-MM-DD>.zip
built ~02:00 for the previous day. Each dump is a DIFF — it re-emits any
contract whose data OR attachments changed that day (verified: a 2012
contract re-emitted in the 2026-07-10 dump after an attachment change).
Loading is therefore upsert-by-crz_id; the newest dump wins.

Rate rules published by CRZ: for bulk work stay at <= 1 request / 2 s daytime
(06:00–20:00), <= 3/s nights. Backfill = ~5,400 daily zips since 2011.

XML quirks (fixed against the real dump, see schema/crz_v0.sql):
  * unsuffixed <ico>/<sidlo> belong to PARTY 2; <ico1>/<sidlo1> to PARTY 1
  * null dates arrive as '0000-00-00'
  * party roles (objednávateľ/dodávateľ) are NOT in the dump — positional only
  * parties may be natural persons, sometimes WITH an IČO (živnostník)

Same rules as the other connectors: stdlib-only, injectable fetcher (tests
replay fixtures), raw ZIP ledger, register-faithful parsing, provenance on
every row. TLS via rpo._ssl_context.
"""
from __future__ import annotations

import hashlib
import io
import re
import time
import urllib.request
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable, Iterator, Optional
from xml.etree import ElementTree as ET

from connectors.rpo import _ssl_context

BASE_URL = "https://www.crz.gov.sk/export"
USER_AGENT = "eSK/0.1 (research; contact: repo owner)"
BACKFILL_PACE_S = 2.0          # CRZ daytime rule: 1 request / 2 s

BytesFetcher = Callable[[str], bytes]
_last_call = [0.0]
_SSL_CTX = _ssl_context()


def _default_fetcher(url: str) -> bytes:
    wait = BACKFILL_PACE_S - (time.monotonic() - _last_call[0])
    if wait > 0:
        time.sleep(wait)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=120, context=_SSL_CTX) as resp:
        blob = resp.read()
    _last_call[0] = time.monotonic()
    return blob


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def dump_url(day: str) -> str:
    return f"{BASE_URL}/{day}.zip"


# ------------------------------ fetch ------------------------------------- #
def download_dump(day: str, raw_dir: Optional[Path] = None,
                  fetcher: BytesFetcher = _default_fetcher) -> tuple[bytes, dict]:
    """One daily dump. Returns (xml_bytes, meta). Persists the ZIP if raw_dir."""
    url = dump_url(day)
    blob = fetcher(url)
    meta = {"url": url, "dump_date": day,
            "sha256": hashlib.sha256(blob).hexdigest(),
            "fetched_at": _now(), "path": None}
    if raw_dir is not None:
        raw_dir = Path(raw_dir)
        raw_dir.mkdir(parents=True, exist_ok=True)
        path = raw_dir / f"{day}.zip"
        path.write_bytes(blob)
        meta["path"] = str(path)
    zf = zipfile.ZipFile(io.BytesIO(blob))
    xml_members = [i for i in zf.infolist()
                   if i.filename.lower().endswith(".xml")]
    if not xml_members:
        raise ValueError(f"dump {day} contains no XML member")
    return zf.read(xml_members[0]), meta


# ------------------------------ parse ------------------------------------- #
# CRZ legacy dumps contain XML-illegal bytes (verified live 2026-07-11: a raw
# 0x02 control byte inside the 2011-04-06 dump broke expat). Sanitizing here
# loses nothing semantic — control bytes are illegal noise, and the verbatim
# original is preserved in the raw ZIP archive. Naked ampersands are escaped
# defensively for the same reason.
_INVALID_XML_BYTES = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_NAKED_AMP = re.compile(rb"&(?!(?:amp|lt|gt|apos|quot|#\d{1,7}|#x[0-9a-fA-F]{1,6});)")


def sanitize_xml(xml_bytes: bytes) -> bytes:
    """Make legacy dump XML parseable without touching the raw archive."""
    return _NAKED_AMP.sub(b"&amp;", _INVALID_XML_BYTES.sub(b"", xml_bytes))


def _t(el: ET.Element, tag: str) -> Optional[str]:
    """Text of a child tag; empty string -> None. Register-faithful otherwise."""
    child = el.find(tag)
    if child is None or child.text is None:
        return None
    txt = child.text.strip()
    return txt or None


def _dt(raw: Optional[str]) -> Optional[str]:
    """'0000-00-00' and empties -> NULL; valid date/timestamp strings pass."""
    if raw is None or raw.startswith("0000-00-00"):
        return None
    return raw


def _num(raw: Optional[str]) -> Optional[float]:
    if raw is None:
        return None
    try:
        return float(raw.replace(" ", "").replace("\xa0", "").replace(",", "."))
    except ValueError:
        return None


def parse_contract(el: ET.Element, dump_date: str) -> dict[str, list[dict]]:
    """One <zmluva> element -> staging rows. Positional parties, quirks kept."""
    crz_id = int(_t(el, "ID"))
    contract = {
        "crz_id": crz_id,
        "contract_number": _t(el, "nazov"),
        "subject": _t(el, "predmet"),
        "party1_name": _t(el, "zs1"),
        "party1_ico": _t(el, "ico1"),      # suffixed  = party 1 (quirk)
        "party1_seat": _t(el, "sidlo1"),
        "party2_name": _t(el, "zs2"),
        "party2_ico": _t(el, "ico"),       # unsuffixed = party 2 (quirk)
        "party2_seat": _t(el, "sidlo"),
        "rezort_code": _t(el, "rezort"),
        "status_code": _t(el, "stav"),
        "type_code": _t(el, "typ"),
        "druh_code": _t(el, "druh"),
        "zdroj_code": _t(el, "zdroj"),
        "secondary_id": _t(el, "id"),
        "date_signed": _dt(_t(el, "datum")),
        "date_published": _dt(_t(el, "datum_zverejnene")),
        "date_effective": _dt(_t(el, "datum_ucinnost")),
        "date_valid_until": _dt(_t(el, "datum_platnost_do")),
        "amount_contract": _num(_t(el, "suma_zmluva")),
        "amount_total": _num(_t(el, "suma_spolu")),
        "note": _t(el, "poznamka"),
        "note_change": _t(el, "poznamka_zmena"),
        "internal_note": _t(el, "internapozn"),
        "description": _t(el, "popis"),
        "subject_desc": _t(el, "popis_predmetu"),
        "effect_text": _t(el, "text_ucinnost"),
        "uvo_ref": _t(el, "uvo"),
        "ref": _t(el, "ref"),
        "confirmation_file": _t(el, "potvrdenie"),
        "potv_request": _t(el, "potv_ziadost"),
        "potv_date": _dt(_t(el, "potv_datum")),
        "changed_at": _dt(_t(el, "chan")),
        "dump_date": dump_date,
    }
    attachments = []
    prilohy = el.find("prilohy")
    for p in (prilohy if prilohy is not None else []):
        att_id = _t(p, "ID")
        attachments.append({
            "crz_id": crz_id,
            "attachment_id": int(att_id) if att_id else None,
            "name": _t(p, "nazov"),
            "file_name": _t(p, "dokument1"),   # the actual PDF (quirk)
            "file_size": int(_t(p, "velkost1") or 0) or None,
            "file_name_alt": _t(p, "dokument"),
            "file_size_alt": int(_t(p, "velkost") or 0) or None,
            "changed_at": _dt(_t(p, "chan")),
            "dump_date": dump_date,
        })
    return {"crz_contract": [contract], "crz_attachment": attachments}


def iter_contracts(xml_bytes: bytes, dump_date: str) -> Iterator[dict]:
    """Stream <zmluva> records from a dump without holding the tree.

    A record with a missing / non-integer <ID> is QUARANTINED (skipped) rather
    than crashing the whole dump — the raw archive preserves it for a later
    re-parse (project rule: quarantine-and-report beats crash)."""
    for _, el in ET.iterparse(io.BytesIO(sanitize_xml(xml_bytes))):
        if el.tag == "zmluva":
            try:
                row = parse_contract(el, dump_date)
            except (ValueError, TypeError, KeyError):
                row = None                     # bad/missing ID — skip; raw dump keeps it
            if row is not None:
                yield row
            el.clear()


# ------------------------------ load -------------------------------------- #
def init_schema(conn, schema_sql_path: Path) -> None:
    conn.execute(Path(schema_sql_path).read_text(encoding="utf-8"))


def load_contract(conn, parsed: dict, meta: dict) -> None:
    """Upsert-by-crz_id (dumps are diffs; newest emission wins)."""
    prov = {"source": "crz", "source_url": meta.get("url"),
            "fetched_at": meta.get("fetched_at"), "provenance": "observed"}
    crz_id = parsed["crz_contract"][0]["crz_id"]
    for table in ("crz_contract", "crz_attachment"):
        conn.execute(f"DELETE FROM {table} WHERE crz_id = ?", [crz_id])
        for row in parsed[table]:
            full = {**row, **prov}
            cols = ", ".join(full.keys())
            ph = ", ".join("?" for _ in full)
            conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({ph})",
                         list(full.values()))


def _bulk_insert(conn, table: str, rows: list[dict], prov: dict) -> None:
    if not rows:
        return
    cols = list(rows[0].keys()) + list(prov.keys())
    ph = ", ".join("?" for _ in cols)
    data = [[*r.values(), *prov.values()] for r in rows]
    conn.executemany(
        f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({ph})", data)


def sync_dump(conn, day: str, raw_dir: Optional[Path] = None,
              fetcher: BytesFetcher = _default_fetcher) -> int:
    """Download + load one daily dump. Returns contract count.

    Bulk path (2026-07-11, tuned after the live backfill crawled): one
    transaction per dump, chunked DELETE..IN upserts, executemany inserts.
    Row-by-row autocommit cost ~13 s/dump; bulk loading brings the loader
    under the mandated 2 s download pace, so the network is the only clock."""
    xml_bytes, meta = download_dump(day, raw_dir, fetcher)
    contracts: list[dict] = []
    attachments: list[dict] = []
    for parsed in iter_contracts(xml_bytes, day):
        contracts.append(parsed["crz_contract"][0])
        attachments.extend(parsed["crz_attachment"])
    prov = {"source": "crz", "source_url": meta.get("url"),
            "fetched_at": meta.get("fetched_at"), "provenance": "observed"}
    conn.execute("BEGIN TRANSACTION")
    try:
        ids = [c["crz_id"] for c in contracts]
        for i in range(0, len(ids), 1000):
            chunk = ids[i:i + 1000]
            ph = ",".join("?" * len(chunk))
            conn.execute(f"DELETE FROM crz_contract WHERE crz_id IN ({ph})", chunk)
            conn.execute(f"DELETE FROM crz_attachment WHERE crz_id IN ({ph})", chunk)
        _bulk_insert(conn, "crz_contract", contracts, prov)
        _bulk_insert(conn, "crz_attachment", attachments, prov)
        if meta.get("path"):
            conn.execute("INSERT INTO crz_raw (dump_date, url, path, sha256, "
                         "n_records, fetched_at) VALUES (?, ?, ?, ?, ?, ?)",
                         [day, meta["url"], meta["path"], meta["sha256"],
                          len(contracts), meta["fetched_at"]])
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return len(contracts)


def missing_days(conn, today, max_days: int = 30) -> list[str]:
    """CRZ days we do NOT hold, from the last loaded dump up to yesterday.

    Dumps are published for the previous day, so `today` itself is never fetched.
    Capped at `max_days` so a nightly refresh can never silently turn into a full
    backfill — a long gap is surfaced instead of swallowed."""
    from datetime import timedelta
    have = {r[0] for r in conn.execute(
        "SELECT DISTINCT dump_date FROM crz_raw").fetchall()}
    end = today - timedelta(days=1)
    start = (max(have) + timedelta(days=1)) if have else end
    out, d = [], start
    while d <= end and len(out) < max_days:
        if d not in have:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def backfill_days(start: str, end: str) -> Iterable[str]:
    """Date strings start..end inclusive — feed to sync_dump under the pace
    rules (the default fetcher already sleeps BACKFILL_PACE_S between calls).
    Full history = 2011-01-01 .. today, ~5,400 dumps, a few hours."""
    d0, d1 = date.fromisoformat(start), date.fromisoformat(end)
    while d0 <= d1:
        yield str(d0)
        d0 += timedelta(days=1)
