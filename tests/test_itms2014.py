"""Konektor B — eurofondy ITMS2014+ v2. Offline, fixtures v reálnom tvare API.
Ťažisko: IČO cez kanonický normalizér, DPIA (žiadna adresa v riadkoch ani schéme),
parsovanie súm/dátumov (ISO), collection link extrakcia, audit počty.
"""
from datetime import date
from pathlib import Path

import duckdb
import pytest

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from connectors import itms2014 as it            # noqa: E402

ROOT = Path(__file__).resolve().parents[1]

PROJ = {"id": 12345, "kod": "NFP302010A123", "nazov": "Projekt X",
        "cisloZmluvy": "Z314011J794",
        "prijimatel": {"subjekt": {"ico": "36038351", "dic": "SK2020",
                                   "nazov": "Firma", "obec": "BA", "ulica": "X"}},
        "sumaZazmluvnena": 250000.0, "stav": "ITMSstav",
        "vyzva": {"kod": "OPII-2020/7"},
        "datumUcinnostiZmluvy": "2020-03-15T00:00:00Z"}
PROJ_NOICO = {"id": 2, "kod": "NFP-2", "prijimatel": {"subjekt": {"ico": None}}}

DOC = {"id": 999, "cisloDokladu": "FA-1", "celkovaVyskaDokladu": 12000.0,
       "datumUhrady": "2021-06-01T00:00:00Z",
       "dodavatelSubjekt": {"ico": "37712080"},
       "vlastnikDokladu": {"ico": "36038351"},
       "projekty": {"data": [{"kod": "NFP302010A123"}]}, "typ": "faktura"}

NEZ = {"id": 77, "kod": "NEZ-1", "dlznik": {"ico": "37712080"},
       "projekt": {"kod": "NFP302010A123"}, "celkovaSumaNezrovnalosti": 5000.0,
       "sumaNaVymahanie": 3000.0, "datumZistenia": "2022-01-10T00:00:00Z",
       "druhNezrovnalosti": "administratívna", "stav": "otvorená"}


@pytest.fixture
def db():
    c = duckdb.connect(":memory:")
    c.execute((ROOT / "schema" / "eu_fund_v0.sql").read_text(encoding="utf-8"))
    return c


def test_parse_project_pins_fields_and_ico():
    rows, counts = it.parse_projects([PROJ], stav="vrealizacii")
    r = rows[0]
    assert r["kod"] == "NFP302010A123" and r["prijimatel_ico"] == "36038351"
    assert r["suma_zazmluvnena"] == 250000.0 and r["vyzva_kod"] == "OPII-2020/7"
    assert r["datum_ucinnosti_zmluvy"] == date(2020, 3, 15)
    assert r["stav"] == "vrealizacii"                # override argumentom
    assert counts["rows_total"] == 1 and counts["rows_with_ico"] == 1


def test_project_without_ico_is_counted():
    rows, counts = it.parse_projects([PROJ, PROJ_NOICO])
    assert counts["rows_total"] == 2 and counts["rows_with_ico"] == 1
    assert counts["rows_no_ico"] == 1


def test_parse_payment_doc_flow_both_sides():
    rows, _ = it.parse_payment_docs([DOC])
    r = rows[0]
    assert r["dodavatel_ico"] == "37712080" and r["vlastnik_ico"] == "36038351"
    assert r["celkova_vyska"] == 12000.0 and r["datum_uhrady"] == date(2021, 6, 1)
    assert r["projekt_kod"] == "NFP302010A123"       # z collection wrappera


def test_parse_doc_detail_extracts_both_dates():
    # D-064: detail endpoint nesie datumVyhotovenia aj (pri externých) datumUhrady.
    detail = {"id": 3, "datumVyhotovenia": "2015-12-31T00:00:00Z",
              "datumUhrady": "2016-02-10T00:00:00Z", "celkovaVyskaDokladu": 100.0}
    r = it.parse_doc_detail(detail)
    assert r["itms_id"] == 3
    assert r["datum_vyhotovenia"] == date(2015, 12, 31)
    assert r["datum_uhrady"] == date(2016, 2, 10)


def test_parse_doc_detail_internal_has_no_payment_date():
    # interný doklad má dátum vyhotovenia, ale datumUhrady chýba → NULL (nevymýšľa sa)
    detail = {"id": 4, "datumVyhotovenia": "2015-12-31T00:00:00Z", "typ": "INTERNY"}
    r = it.parse_doc_detail(detail)
    assert r["datum_vyhotovenia"] == date(2015, 12, 31) and r["datum_uhrady"] is None


def test_doc_detail_url():
    assert it.doc_detail_url(3).endswith("/v2/uctovneDoklady/3")


def test_parse_irregularity_neutral_fields():
    rows, _ = it.parse_irregularities([NEZ])
    r = rows[0]
    assert r["dlznik_ico"] == "37712080" and r["celkova_suma"] == 5000.0
    assert r["suma_na_vymahanie"] == 3000.0 and r["datum_zistenia"] == date(2022, 1, 10)
    assert r["projekt_kod"] == "NFP302010A123"


def test_links_helper_handles_list_and_wrapped():
    assert it._first_kod([{"kod": "A"}]) == "A"
    assert it._first_kod({"data": [{"kod": "B"}]}) == "B"
    assert it._first_kod({"items": [{"kod": "C"}]}) == "C"
    assert it._first_kod(None) is None


def test_load_roundtrip_and_no_personal_columns(db):
    pr, pc = it.parse_projects([PROJ], "vrealizacii")
    dr, dc = it.parse_payment_docs([DOC])
    assert it.load_rows(db, "eu_project", pr) == 1
    assert it.load_rows(db, "eu_payment_doc", dr) == 1
    it.log_ingest(db, pc); it.log_ingest(db, dc)
    assert db.execute("SELECT prijimatel_ico FROM eu_project").fetchone()[0] == "36038351"
    assert db.execute("SELECT dodavatel_ico FROM eu_payment_doc").fetchone()[0] == "37712080"
    # DPIA: žiadny stĺpec s adresou/menom osoby v eu_* tabuľkách
    banned = ("obec", "psc", "ulica", "adresa", "meno", "priezvisko", "pobyt")
    cols = db.execute("""SELECT column_name FROM information_schema.columns
        WHERE table_name LIKE 'eu\\_%' ESCAPE '\\'""").fetchall()
    assert [c for (c,) in cols if any(b in c.lower() for b in banned)] == []


def test_to_date_iso_and_plain():
    assert it._to_date("2020-03-15T12:14:40Z") == date(2020, 3, 15)
    assert it._to_date("2020-03-15") == date(2020, 3, 15)
    assert it._to_date(None) is None


def test_fetch_all_cursor_pagination():
    # fake API: 25 záznamov, kurzorovanie cez minId, limit 10/strana
    universe = [{"id": i, "kod": f"K{i}"} for i in range(1, 26)]
    calls = []
    def fake(url):
        from urllib.parse import urlparse, parse_qs
        q = parse_qs(urlparse(url).query)
        mn = int(q["minId"][0]); lim = int(q["limit"][0]); calls.append((mn, lim))
        return [r for r in universe if r["id"] > mn][:lim]
    got = list(it.fetch_all(fake, "/v2/projekty/vrealizacii", limit=10))
    assert [r["id"] for r in got] == list(range(1, 26))     # všetkých 25, bez duplikátov
    assert calls[0] == (0, 10) and calls[1] == (10, 10)     # kurzor postupuje minId
    assert len(got) == 25


def test_fetch_all_stops_on_short_page():
    def fake(url):
        return [{"id": 1, "kod": "A"}]                       # 1 < limit → koniec
    got = list(it.fetch_all(fake, "/v2/uctovneDoklady", limit=10))
    assert len(got) == 1


def test_build_eu_harvest_resumes_from_checkpoint(db):
    """Resumable odber: 2. beh pokračuje od uloženého minId, nefetchne nič dvakrát."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    import build_eu as be
    universe = [{"id": i, "kod": f"K{i}",
                 "prijimatel": {"subjekt": {"ico": "00319830"}}} for i in range(1, 13)]
    def fake(url):
        from urllib.parse import urlparse, parse_qs
        q = parse_qs(urlparse(url).query); mn = int(q["minId"][0]); lim = int(q["limit"][0])
        return [r for r in universe if r["id"] > mn][:lim]
    parse = lambda r: it.parse_projects(r, "vrealizacii")
    c1 = be.harvest_dataset(db, "projekty_vrealizacii", "eu_project", parse, fake, 5)
    assert c1["rows_total"] == 12
    assert db.execute("SELECT last_min_id FROM eu_harvest_progress "
                      "WHERE endpoint='projekty_vrealizacii'").fetchone()[0] == 12
    c2 = be.harvest_dataset(db, "projekty_vrealizacii", "eu_project", parse, fake, 5)
    assert c2["rows_total"] == 0                     # už nič nové — pokračuje od checkpointu
    assert db.execute("SELECT COUNT(*) FROM eu_project").fetchone()[0] == 12  # PK=kod, 12 kódov


def test_payment_doc_supplier_fallback_to_dodavatel_obstaravatel():
    # D-063: dodávateľ LEN v dodavatelDodavatelObstaravatel → má sa naparsovať, nie no_payee
    doc = [{"id": 5, "cisloDokladu": "F", "celkovaVyskaDokladu": 100.0,
            "dodavatelDodavatelObstaravatel": {"ico": "37712080"},
            "vlastnikDokladu": {"ico": "36038351"}}]
    rows, counts = it.parse_payment_docs(doc)
    assert rows[0]["dodavatel_ico"] == "37712080"       # fallback zabral
    assert counts["rows_with_ico"] == 1 and counts["rows_no_ico"] == 0
