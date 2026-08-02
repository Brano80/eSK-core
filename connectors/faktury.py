"""Invoice connector — the typed "publikačné minimum" dataset (§ 5b(1)(b)).

Public bodies publish their invoices as a CATALOGUED dataset (DCAT-AP-SK, CSV+XML,
CC-BY-4.0) rather than as ad-hoc HTML. Verified live against opendata.mfsr.sk on
2026-07-19. One parser therefore serves every publisher that adopts the type; a
new publisher costs a URL and a column check, not a scraper.

What these rows are: REALISED PAYMENTS (`datum_uhrady`), unlike CRZ which carries
signed contract commitments. This is the layer that makes a true euro share
possible.

Same rules as every other connector: stdlib-only, injectable fetcher (tests replay
fixtures, never touch the network), raw payload persisted BEFORE parsing,
register-faithful staging, provenance on every row.
"""
from __future__ import annotations

import csv
import hashlib
import io as _io
import unicodedata
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from connectors.rpo import _ssl_context

USER_AGENT = "eSK/0.1 (research; contact: repo owner)"
Fetcher = Callable[[str], str]
_CTX = _ssl_context()

# source column -> our column. Explicit so an unexpected schema fails loudly.
COLUMNS = {
    "fakturaid": "faktura_id",
    "zmluvaid": "zmluva_id",
    "objednavkaid": "objednavka_id",
    "zalohovafaktura": "zalohova",
    "objednavatelnazov": "objednavatel_nazov",
    "objednavatelico": "objednavatel_ico",
    "dodavatelnazov": "dodavatel_nazov",
    "dodavatelico": "dodavatel_ico",
    "dodavatelpravnaformakod": "dodavatel_pravna_forma_kod",
    "dodavatelpriznakfo": "dodavatel_priznak_fo",
    "plneniepopis": "plnenie_popis",
    "fakturaplneniehodnota": "hodnota",
    "fakturamena": "mena",
    "priznaksdph": "s_dph",
    "fakturaplneniehodnotaeur": "hodnota_eur",
    "fakturadatumdorucenia": "datum_dorucenia",
    "fakturadatumuctovania": "datum_uctovania",
    "fakturadatumuhrady": "datum_uhrady",
    "priznakstorna": "storno",
}
# Older § 5b CSV (e.g. Úrad MF SR "do 31.12.2022") uses human-readable Slovak
# headers and a smaller field set — crucially NO payment date, only delivery date
# (D-031). Mapped as aliases so the one parser handles both shapes.
ALIASES = {
    "cislofaktury": "faktura_id",
    "datumdoruceniafaktury": "datum_dorucenia",
    "nazovdodavatela": "dodavatel_nazov",
    "icododavatela": "dodavatel_ico",
    "popisfakturovanehoplnenia": "plnenie_popis",
    "hodnotafakturovanehoplnenia": "hodnota",
    "cislozmluvy": "zmluva_id",
    "cisloobjednavky": "objednavka_id",
    "sbezdph": "s_dph",
    "mena": "mena",
}
# A THIRD header dialect (VDZ VS Financie "do 31.12.2022"): comma-CSV with short
# lowercase names. Verified against the live header 2026-07-24:
#   rok,cislo,dod_name,dod_sidlo,dod_ico,nazov,poznamka,suma,dorucenie,
#   so_zmluvou,s_objednavkou
# Like the other older feed it has NO payment date — delivery only.
ALIASES_SHORT = {
    "cislo": "faktura_id",
    "dodname": "dodavatel_nazov",
    "dodico": "dodavatel_ico",
    "nazov": "plnenie_popis",
    "suma": "hodnota",
    "dorucenie": "datum_dorucenia",
    "sozmluvou": "zmluva_id",
    "sobjednavkou": "objednavka_id",
}
# A FIFTH dialect (ARDAL "do 31.12.2022"): semicolon CSV with Slovak sentence-case
# headers. Verified against the live header 2026-07-24:
#   Identifikačné číslo faktúry;Číslo faktúry;Predmet faktúry;Cena v  Euro;
#   Číslo zmluvy;Číslo objednávky;Dátum doručenia;Dodávateľ;Adresa dodávateľa;
#   IČO;Poznámka
# It parsed 0 rows because "Cena v  Euro" (note the double space) mapped to
# nothing, so every row failed the value requirement and was quarantined.
ALIASES_SENTENCE = {
    "cenaveuro": "hodnota_eur",        # already EUR by its own label
    "predmetfaktury": "plnenie_popis",
    "dodavatel": "dodavatel_nazov",
    "datumdorucenia": "datum_dorucenia",   # "Dátum doručenia" (Úrad MF SR says
                                           # "Dátum doručenia faktúry" — different key)
}
COLUMNS = {**COLUMNS, **ALIASES, **ALIASES_SHORT, **ALIASES_SENTENCE}

# Ambiguous headers resolved PER FILE, never globally: a bare "IČO" means the
# supplier in the ARDAL dialect, but could mean the buyer elsewhere, so it is only
# honoured when the file carries no explicit supplier-IČO column.
# A SIXTH dialect (SAŽP, MIRRI): Slovak lowercase headers. Verified live
# 2026-07-24. MIRRI's file carries a mojibake variant where ľ became ž
# ("objednávateža"), so both spellings are mapped — the encoding damage is in the
# source and we read it rather than pretend it is not there.
ALIASES_LONG = {
    "identifikatorfaktury": "faktura_id",
    "identifikatorzmluvy": "zmluva_id",
    "identifikatorobjednavky": "objednavka_id",
    "nazovobjednavatela": "objednavatel_nazov",
    "icoobjednavatela": "objednavatel_ico",
    "nazovdodavatela": "dodavatel_nazov",
    "icododavatela": "dodavatel_ico",
    "nazovobjednavateza": "objednavatel_nazov",   # mojibake ľ -> ž
    "icoobjednavateza": "objednavatel_ico",
    "nazovdodavateza": "dodavatel_nazov",
    "icododavateza": "dodavatel_ico",
    "predmet": "plnenie_popis",
    "celkovasumafaktury": "hodnota_eur",
    "cenasdph": "s_dph",
    "datumuhradyfaktury": "datum_uhrady",
    "datumdokladufaktury": "datum_dorucenia",
}
COLUMNS = {**COLUMNS, **ALIASES_LONG}

# A SEVENTH dialect, XML-only (Ministerstvo obrany, 14 years, ~32k records each).
# Record element <obj>; fields verified live 2026-07-24:
#   faktura, datum, obstaravatel, dodavatel, ICO, predmet, datumv, cena, dph,
#   mena, poznamka, druh, storno, ObjednavkaSAP, FakturaSAP
# Settled from live values 2026-07-24 rather than guessed from field names:
#   `dph` is "1", not an amount -> it is a WITH-VAT FLAG, so `cena` is the total.
#      Had we read dph as a VAT amount and added it, every figure would be wrong.
#   `datumv` runs EARLIER than `datum` (2023-11-30 vs 2024-01-03) -> it is the
#      supplier's issue date, and `datum` is the ministry-side receipt date, the
#      same for a whole batch. NEITHER is a payment date: this publisher does not
#      publish one, so datum_uhrady stays NULL rather than being invented.
#   `ICO` is EMPTY on the records inspected -> the supplier bridge will be weak
#      here and the twin will say so rather than pretend otherwise.
#   `obstaravatel` is a SUB-UNIT ("Akadémia OS SR Liptovský Mikuláš"), not the
#      ministry, so the publisher's own IČO must NOT be stamped on these rows.
ALIASES_MOSR = {
    "obstaravatel": "objednavatel_nazov",
    "cena": "hodnota",
    "dph": "s_dph",
    "datum": "datum_dorucenia",
    "poznamka": "plnenie_popis",
    "objednavkasap": "objednavka_id",
    "fakturasap": "faktura_id",
    "storno": "storno",
}
COLUMNS = {**COLUMNS, **ALIASES_MOSR}

AMBIGUOUS = {"ico": "dodavatel_ico"}

# When a feed carries SEVERAL id-ish columns, prefer the publisher's own
# identifier over the supplier's invoice number. ARDAL publishes both
# ("Identifikačné číslo faktúry" 01/2018 vs "Číslo faktúry" 170000076); the
# supplier's number repeats across suppliers, which produced 97 synthetic "#n"
# uids on one load. The publisher's identifier is the natural key (D-035b).
ID_PRIORITY = ("fakturaid", "identifikatorfaktury",
               "identifikacnecislofaktury", "cislofaktury", "fakturasap",
               "faktura", "cislo")

# an invoice-id column under any known spelling
_ID_KEYS = set(("fakturaid", "identifikatorfaktury",
            "identifikacnecislofaktury", "cislofaktury", "fakturasap",
            "faktura", "cislo"))

BOOLS = {"zalohova", "s_dph", "storno", "dodavatel_priznak_fo"}
DATES = {"datum_dorucenia", "datum_uctovania", "datum_uhrady"}
NUMS = {"hodnota", "hodnota_eur"}
REQUIRED_ID = "faktura_id"
REQUIRED_VALUE = ("hodnota_eur", "hodnota")  # either


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _default_fetcher(url: str, attempts: int = 3) -> str:
    """Fetch a dataset, retrying transient truncations.

    The MF server occasionally drops a chunked transfer mid-stream (http.client
    IncompleteRead) on the larger files. A partial body would silently truncate the
    dataset — the very failure mode we just fixed on the JSON cap — so a short read
    is RETRIED with a fresh connection rather than accepted (D-034)."""
    import http.client
    import time
    last = None
    for i in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=180, context=_CTX) as r:
                raw = r.read()
            for enc in ("utf-8-sig", "utf-8", "cp1250", "windows-1250"):
                try:
                    return raw.decode(enc)
                except UnicodeDecodeError:
                    continue
            return raw.decode("utf-8", errors="replace")
        except (http.client.IncompleteRead, urllib.error.URLError,
                ConnectionError, TimeoutError) as e:
            last = e
            time.sleep(2 * (i + 1))
    raise IOError(f"fetch failed after {attempts} attempts: {url} ({last})")


def _key(name: str) -> str:
    """Normalise a header cell so casing/spacing/accents don't break the mapping.

    Deaccents (the docstring's old promise the code did not keep, D-031): the older
    § 5b headers are Slovak with diacritics ('Číslo faktúry'), so the match keys
    must be accent-free too. No-op on the ASCII ŠP headers."""
    s = unicodedata.normalize("NFKD", str(name).strip().lower())
    s = "".join(c for c in s if not unicodedata.combining(c))
    return "".join(ch for ch in s if ch.isalnum())


def _bool(v):
    if isinstance(v, bool):
        return v                       # JSON gives real booleans
    s = ("" if v is None else str(v)).strip().lower()
    if s in ("true", "1", "ano", "áno", "yes", "y"):
        return True
    if s in ("false", "0", "nie", "no", "n"):
        return False
    return None


def _num(v):
    if isinstance(v, bool):
        return None                    # a bool is not an amount
    if isinstance(v, (int, float)):
        return float(v)                # JSON gives real numbers, incl. 0
    s = ("" if v is None else str(v)).strip().replace("\xa0", "").replace(" ", "")
    if not s:
        return None
    s = s.replace(",", ".") if s.count(",") == 1 and "." not in s else s.replace(",", "")
    try:
        return float(s)
    except ValueError:
        return None


def _date(v):
    s = ("" if v is None else str(v)).strip()
    if not s:
        return None
    # %Y%m%d covers the compact form VDZ publishes ("20120102"); guarded by the
    # length check below so a bare year or an amount can never be read as a date.
    if s.isdigit() and len(s) != 8:
        return None
    for fmt in ("%d.%m.%Y", "%Y-%m-%d", "%d/%m/%Y", "%d. %m. %Y", "%Y%m%d"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _slug(name: str | None) -> str | None:
    if not name:
        return None
    s = unicodedata.normalize("NFKD", str(name).lower())
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = "".join(c if c.isalnum() else "-" for c in s).strip("-")
    return ("pub:" + s[:28]) if s else None


def parse_csv(text: str, publisher_ico: str | None = None,
              uid_fallback: str | None = None) -> list[dict]:
    """Parse a § 5b invoice CSV into staging rows. Handles both the rich typed
    schema (ŠP) and the older Slovak-header schema (Úrad MF SR) via ALIASES.

    The delimiter is sniffed (publishers differ), headers matched
    case-insensitively, and a file carrying no invoice-id column under any known
    spelling is rejected rather than silently yielding empty rows.

    `publisher_ico` fills objednavatel_ico when the file omits the buyer (the older
    format does — the buyer is implicitly the publisher). Without it the buyer is
    unknown and the faktura_uid is keyed on '?'."""
    text = text.lstrip("﻿")
    sample = text[:4096]
    try:
        delim = csv.Sniffer().sniff(sample, delimiters=";,\t|").delimiter
    except csv.Error:
        delim = ";" if sample.count(";") >= sample.count(",") else ","
    reader = csv.DictReader(_io.StringIO(text), delimiter=delim)
    if not reader.fieldnames or not any(_key(f) in _ID_KEYS for f in reader.fieldnames):
        raise ValueError("not a § 5b invoice file: no invoice-id column "
                         "(FakturaID / Číslo faktúry)")

    colmap = _columns_for(reader.fieldnames)
    rows, sigs = [], []
    for raw in reader:
        row = _map_row(raw, publisher_ico, colmap, uid_fallback)
        if row is not None:
            rows.append(row)
            sigs.append(tuple(sorted((str(k), str(v)) for k, v in raw.items())))
    rows, dups, suffixed = _dedupe(rows, sigs)
    if dups or suffixed:
        print(f"  note: {dups} identical duplicate row(s) dropped, "
              f"{suffixed} reused invoice number(s) suffixed")
    return rows


def _dedupe(rows: list[dict], raw_sigs: list | None = None) -> tuple[list[dict], int, int]:
    """Resolve faktura_uid collisions without losing or inventing data.

    An invoice number is NOT unique per publisher — VDZ reuses e.g. "044/2013"
    (D-035). Two rows sharing a uid are one of two things and are treated
    differently:

      * byte-identical row  -> a true duplicate in the source; keep ONE, count it.
      * same id, different values -> distinct records (typically line items of one
        invoice, or genuine reuse of a number); keep ALL, suffixing the uid
        "#2", "#3"... in file order so the key stays deterministic and a reload
        is idempotent.

    Returns (rows, n_exact_duplicates, n_suffixed)."""
    seen: dict[str, list] = {}
    out, dups, suffixed = [], 0, 0
    for i, r in enumerate(rows):
        uid = r["faktura_uid"]
        prior = seen.setdefault(uid, [])
        # Signature comes from the RAW source row when available. Comparing only
        # MAPPED fields declared rows identical that differed in a column we do
        # not map — MIRRI dropped 1,756 of 3,513 that way (D-037). Two rows are
        # duplicates only if the SOURCE says so.
        sig = (raw_sigs[i] if raw_sigs is not None
               else tuple(sorted((k, str(v)) for k, v in r.items()
                                 if k != "faktura_uid")))
        if any(sig == p for p in prior):
            dups += 1
            continue
        prior.append(sig)
        if len(prior) > 1:
            r["faktura_uid"] = f"{uid}#{len(prior)}"
            suffixed += 1
        out.append(r)
    return out, dups, suffixed


def _columns_for(fieldnames) -> dict:
    """COLUMNS plus any ambiguous alias that is unambiguous for THIS file."""
    keys = {_key(f) for f in (fieldnames or []) if f}
    m = dict(COLUMNS)
    present_ids = [k for k in ID_PRIORITY if k in keys]
    if present_ids:
        winner = present_ids[0]
        m[winner] = "faktura_id"
        for loser in present_ids[1:]:      # keep it out of faktura_id
            m.pop(loser, None)
    for amb, target in AMBIGUOUS.items():
        already = any(COLUMNS.get(k) == target for k in keys)
        if amb in keys and not already:
            m[amb] = target
    return m


def _map_row(raw: dict, publisher_ico: str | None, colmap: dict | None = None,
             uid_fallback: str | None = None) -> dict | None:
    """Map one source record (CSV row or JSON object) to a staging row, or None if
    it is unusable. Shared by parse_csv and parse_json — same schema, two
    serializations (the DataCentrum JSON uses the very same field names as the ŠP
    CSV)."""
    cols = colmap or COLUMNS
    row = {}
    for src, val in raw.items():
        col = cols.get(_key(src))
        if not col:
            continue
        if col in BOOLS:
            row[col] = _bool(val)
        elif col in DATES:
            row[col] = _date(val)
        elif col in NUMS:
            row[col] = _num(val)
        else:
            row[col] = (str(val).strip() or None) if val is not None else None
    if row.get("hodnota_eur") is None and row.get("hodnota") is not None \
            and (row.get("mena") or "EUR").upper() == "EUR":
        row["hodnota_eur"] = row["hodnota"]
    if row.get("objednavatel_ico") is None and publisher_ico:
        row["objednavatel_ico"] = publisher_ico
    ok_id = row.get(REQUIRED_ID) is not None
    ok_val = any(row.get(v) is not None for v in REQUIRED_VALUE)
    if not (ok_id and ok_val):
        return None                       # quarantine: unusable row, never a crash
    # Every column of the target schema is always present, None when the feed
    # omits it. Guarantees consumers can read any field without KeyError — the
    # D-032 failure mode, which recurred on datum_uhrady for the short CSV dialect.
    for _c in set(COLUMNS.values()):
        row.setdefault(_c, None)
    # Feeds whose buyer is a sub-unit carry no buyer IČO. A bare "?" would let two
    # publishers collide on the same invoice number, so fall back to a publisher slug.
    ico = (row.get("objednavatel_ico") or uid_fallback or "?").strip()
    row["faktura_uid"] = f"{ico}|{row[REQUIRED_ID]}"
    return row


def parse_json(text: str, publisher_ico: str | None = None,
               uid_fallback: str | None = None) -> list[dict]:
    """Parse a § 5b invoice dataset published as JSON (e.g. DataCentrum). The
    objects carry the same field names as the typed CSV, so the same row mapper
    applies. Accepts a top-level array, or {"data"/"faktury": [...]}"""
    import json
    doc = json.loads(text.lstrip("﻿"))
    if isinstance(doc, dict):
        doc = next((v for v in doc.values() if isinstance(v, list)), [])
    if not isinstance(doc, list) or (doc and not isinstance(doc[0], dict)):
        raise ValueError("not a § 5b invoice JSON: expected a list of objects")
    if doc and not any(_key(k) in _ID_KEYS for k in doc[0]):
        raise ValueError("not a § 5b invoice JSON: no invoice-id field")
    out = [_map_row(o, publisher_ico, _columns_for(doc[0].keys() if doc else []),
                    uid_fallback) for o in doc]
    return _dedupe([r for r in out if r is not None])[0]


def parse_xml(text: str, publisher_ico: str | None = None,
              uid_fallback: str | None = None) -> list[dict]:
    """Parse a § 5b invoice dataset published as XML (e.g. Úrad MF SR from 2023).

    Structure-agnostic on purpose: the record element's name differs per publisher,
    so instead of hard-coding it we take the deepest repeating element that carries
    an invoice-id child, and read each record's children as field/value pairs.
    Field names match the CSV/JSON dialects, so the same _map_row applies.

    Values may sit in child text OR in attributes; both are read."""
    import re as _re
    import xml.etree.ElementTree as ET
    body = text.lstrip("\ufeff")

    def _repair(x: str) -> str:
        """Make publisher XML well-formed without changing its content.

        Ministerstvo obrany ships XML with bare ampersands and control characters
        ("not well-formed (invalid token)" at a different line in every year), on
        top of several concatenated documents. Both are escaping bugs on their
        side; repairing them is reading the file as intended, not altering data.
        Anything genuinely undecodable stays undecodable and the parse still
        fails."""
        x = _re.sub(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9A-Fa-f]+);)", "&amp;", x)
        return "".join(ch for ch in x
                       if ch in "\t\n\r" or ord(ch) >= 32)

    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        # Some publishers concatenate several XML documents into one file
        # (Ministerstvo obrany: "junk after document element" at line 19).
        # Strip the repeated declarations and wrap in a synthetic root rather
        # than reading only the first document and silently losing the rest.
        stripped = _re.sub(r"<\?xml[^>]*\?>", "", body)
        stripped = _re.sub(r"<!DOCTYPE[^>]*>", "", stripped)
        try:
            root = ET.fromstring(f"<eskRoot>{stripped}</eskRoot>")
        except ET.ParseError:
            root = ET.fromstring(f"<eskRoot>{_repair(stripped)}</eskRoot>")

    def fields(el):
        out = {k: v for k, v in el.attrib.items()}
        for ch in el:
            if len(ch) == 0:                       # leaf -> a field
                out[ch.tag.split("}")[-1]] = ch.text
        return out

    # candidate record elements: any element whose fields include an invoice id
    records = [el for el in root.iter()
               if any(_key(k) in _ID_KEYS for k in fields(el))]
    if not records:
        rdf = _parse_rdf_invoices(root, publisher_ico)
        if rdf:
            return rdf
        raise ValueError("not a § 5b invoice XML: no element carries an invoice id")
    # keep only the shallowest such level (records, not their wrapper)
    depth = {}
    def walk(el, d=0):
        depth[id(el)] = d
        for ch in el:
            walk(ch, d + 1)
    walk(root)
    best = min(depth[id(el)] for el in records)
    records = [el for el in records if depth[id(el)] == best]

    colmap = _columns_for(fields(records[0]).keys()) if records else COLUMNS
    out = [_map_row(fields(el), publisher_ico, colmap, uid_fallback) for el in records]
    return _dedupe([r for r in out if r is not None])[0]


def _local(tag: str) -> str:
    return tag.split("}")[-1]


def _parse_rdf_invoices(root, publisher_ico) -> list[dict]:
    """RDF/XML from SAP Data Services with the data.gov.sk ontology.

    Used by at least two publishers (Pôdohospodárska platobná agentúra, Úrad MF SR),
    which is why it earns a parser rather than a skip. The shape is not flat: an
    <Invoice> element holds the id three levels down under
    identifier/Identifier/notation, and parties hang off <orderer>/<supplier> as
    LegalSubject nodes whose IČO sits in the rdf:about URI.

    Strategy: for each Invoice element take the FIRST leaf of each local tag name
    as its value (RDF nests, but an invoice's own fields come before nested party
    detail), and read IČOs out of the data.gov.sk legal-subject URIs."""
    import re as _re
    invoices = [el for el in root.iter() if _local(el.tag) == "Invoice"]
    if not invoices:
        return []
    ICO_URI = _re.compile(r"/legal-subject/(\d{5,8})")
    out = []
    for inv in invoices:
        vals: dict[str, str] = {}
        for ch in inv.iter():
            name = _local(ch.tag)
            if ch.text and ch.text.strip() and name not in vals:
                vals[name] = ch.text.strip()
        # party IČOs come from rdf:about URIs, in document order: orderer, supplier
        icos = []
        for ch in inv.iter():
            for v in ch.attrib.values():
                m = ICO_URI.search(str(v))
                if m and m.group(1) not in icos:
                    icos.append(m.group(1))
        raw = {
            "FakturaID": vals.get("notation"),
            "PlneniePopis": vals.get("description") or vals.get("prefLabel"),
            "FakturaPlnenieHodnotaEur": vals.get("amount") or vals.get("totalAmount")
                                        or vals.get("value"),
            "FakturaDatumUhrady": vals.get("paymentDate") or vals.get("issued"),
            "ObjednavatelICO": icos[0] if icos else None,
            "DodavatelICO": icos[1] if len(icos) > 1 else None,
        }
        row = _map_row({k: v for k, v in raw.items() if v is not None},
                       publisher_ico, COLUMNS)
        if row is not None:
            out.append(row)
    return _dedupe(out)[0]


def parse(text: str, publisher_ico: str | None = None,
          uid_fallback: str | None = None) -> list[dict]:
    """Dispatch on serialization: JSON ([ or {), XML (<), else CSV."""
    head = text.lstrip("﻿").lstrip()[:1]
    if head in ("[", "{"):
        return parse_json(text, publisher_ico, uid_fallback)
    if head == "<":
        return parse_xml(text, publisher_ico, uid_fallback)
    return parse_csv(text, publisher_ico, uid_fallback)


def init_schema(conn, schema_sql_path) -> None:
    conn.execute(Path(schema_sql_path).read_text(encoding="utf-8"))


def load(conn, rows: list[dict], meta: dict) -> int:
    """Insert one dataset's rows, idempotent per SOURCE URL and safe across datasets.

    Two failure modes this must prevent, both learned the hard way (D-038):

    * Re-loading the same dataset must replace its own rows, not duplicate them.
      Keyed on `source_url`, so a refreshed file cleanly supersedes the old one.

    * A different dataset must NEVER overwrite this one. Ministerstvo obrany
      numbers invoices per YEAR (`FakturaSAP` = 0001002445), so loading 2021 on
      top of 2014 silently destroyed 205,416 rows before this fix. Incoming uids
      that already exist under ANOTHER source get a stable per-dataset suffix
      rather than colliding.
    """
    if not rows:
        return 0
    cols = ["faktura_uid", "faktura_id", "zmluva_id", "objednavka_id", "zalohova",
            "objednavatel_nazov", "objednavatel_ico", "dodavatel_nazov",
            "dodavatel_ico", "dodavatel_pravna_forma_kod", "dodavatel_priznak_fo",
            "plnenie_popis", "hodnota", "mena", "s_dph", "hodnota_eur",
            "datum_dorucenia", "datum_uctovania", "datum_uhrady", "storno",
            "source", "source_url", "fetched_at", "provenance"]
    url = meta.get("url")

    # 1. this dataset's own previous rows go, so a reload is a clean replace
    conn.execute("DELETE FROM faktura WHERE source_url = ?", [url])

    # 2. anything still colliding belongs to a DIFFERENT dataset — disambiguate
    #    with a short stable tag derived from this dataset's URL, so the result is
    #    deterministic and a reload reproduces exactly the same uids.
    tag = "@" + hashlib.sha256((url or "").encode("utf-8")).hexdigest()[:6]
    uids = [r["faktura_uid"] for r in rows]
    taken = set()
    for i in range(0, len(uids), 5000):
        chunk = uids[i:i + 5000]
        taken.update(x[0] for x in conn.execute(
            f"SELECT faktura_uid FROM faktura WHERE faktura_uid IN "
            f"({','.join(['?'] * len(chunk))})", chunk).fetchall())
    n_clash = 0
    for r in rows:
        if r["faktura_uid"] in taken:
            r["faktura_uid"] += tag
            n_clash += 1
    if n_clash:
        print(f"  note: {n_clash:,} uid(s) already used by another dataset — "
              f"tagged, not overwritten")

    extra = {"source": "publikacne-minimum", "source_url": url,
             "fetched_at": meta.get("fetched_at"), "provenance": "observed"}
    conn.executemany(
        f"INSERT INTO faktura ({','.join(cols)}) VALUES ({','.join(['?'] * len(cols))})",
        [[r.get(c, extra.get(c)) for c in cols] for r in rows])
    return len(rows)


def sync_dataset(conn, url: str, publisher: str = "", publisher_ico: str | None = None,
                 fetcher: Fetcher = _default_fetcher) -> int:
    """Fetch one publisher's invoice dataset, archive it verbatim, then load it."""
    body = fetcher(url)
    rows = parse(body, publisher_ico=publisher_ico,
                 uid_fallback=_slug(publisher) if not publisher_ico else None)
    now = _now()
    conn.execute("DELETE FROM faktura_raw WHERE url = ?", [url])
    conn.execute("INSERT INTO faktura_raw (url, publisher, sha256, n_records,"
                         " body, fetched_at, provenance)"
                         " VALUES (?, ?, ?, ?, ?, ?, 'observed')",
                 [url, publisher, hashlib.sha256(body.encode("utf-8")).hexdigest(),
                  len(rows), body, now])
    return load(conn, rows, {"url": url, "fetched_at": now})
