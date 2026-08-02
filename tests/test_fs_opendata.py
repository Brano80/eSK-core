"""Konektor A — Finančná správa opendata. Offline, na REÁLNEJ XML štruktúre
(overená 2026-07-30). Ťažisko: IČO-kľúčovanie cez kanonický normalizér, DPIA
brána (riadok bez IČO sa spočíta, nikdy neuloží — dlžníci nemajú IČO, tak sa
neuloží nič), provenancia + snapshot, a že schéma nemá osobný stĺpec.
"""
import io
import zipfile
from datetime import date
from pathlib import Path

import duckdb
import pytest

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from connectors import fs_opendata as fs          # noqa: E402

SNAP = date(2026, 7, 30)


def _zip_xml(root: str, items: list[str]) -> bytes:
    """Postav ZIP s jedným .xml v reálnom tvare (koreň Zoznam…, záznamy <ITEM>)."""
    body = "".join(f"<ITEM>{it}</ITEM>" for it in items)
    xml = f'<?xml version="1.0" encoding="UTF-8"?><{root}>{body}</{root}>'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("ds.xml", xml.encode("utf-8"))
    return buf.getvalue()


# reálna štruktúra dphz (§52/6)
DPHZ = _zip_xml("ZoznamPlatitelovDPHsDovodomNaZrusenieRegistracie", [
    "<IC_DPH>SK1020007956</IC_DPH><NAZOV>Firma s.r.o.</NAZOV><OBEC>Bratislava</OBEC>"
    "<PSC>81101</PSC><ADRESA>Ulica 1</ADRESA><ROK_PORUSENIA>2020</ROK_PORUSENIA>"
    "<DAT_ZVEREJNENIA>2020-03-15</DAT_ZVEREJNENIA><ICO>37712080</ICO>",
    # druhý záznam bez IČO (napr. FO) → nesmie sa uložiť
    "<IC_DPH>SK9999999999</IC_DPH><NAZOV>osoba</NAZOV><ROK_PORUSENIA>2021</ROK_PORUSENIA>"
    "<DAT_ZVEREJNENIA>2021-01-01</DAT_ZVEREJNENIA>",
])
DPHV = _zip_xml("ZoznamVymazanychPlatitelovDPH", [
    "<IC_DPH>SK1020000938</IC_DPH><NAZOV>Iná a.s.</NAZOV><OBEC>Košice</OBEC>"
    "<PSC>04001</PSC><ADRESA>Nám 2</ADRESA><ROK_PORUSENIA>2020</ROK_PORUSENIA>"
    "<DAT_ZVEREJNENIA>2020-05-10</DAT_ZVEREJNENIA><DAT_VYMAZU>2020-06-01</DAT_VYMAZU>"
    "<ICO>35343630</ICO>",
])
# reálna štruktúra dlžníkov — BEZ IČO
DSDD = _zip_xml("ZoznamDanovychDlznikov", [
    "<NAZOV_SUBJEKTU>Meno Priezvisko</NAZOV_SUBJEKTU><CIASTKA>780.00</CIASTKA>"
    "<ULICA_CISLO>Ulica 3</ULICA_CISLO><PSC>81102</PSC><OBEC>BA</OBEC>",
])


@pytest.fixture
def db():
    c = duckdb.connect(":memory:")
    c.execute((Path(__file__).resolve().parents[1] / "schema" / "fs_v0.sql")
              .read_text(encoding="utf-8"))
    return c


def test_dataset_url_known_and_unknown():
    assert fs.dataset_url("vat_deleted").endswith("ds_dphv.zip")
    with pytest.raises(KeyError):
        fs.dataset_url("nonsense")


def test_iter_items_parses_real_xml_structure():
    rows = list(fs.iter_items(DPHZ))
    assert len(rows) == 2
    assert rows[0]["ICO"] == "37712080" and rows[0]["IC_DPH"] == "SK1020007956"
    assert "NAZOV" in rows[0]                      # tagy bez namespace


def test_vat_dereg_keyed_on_ico_skips_rows_without_ico():
    kept, counts = fs.parse_vat(fs.iter_items(DPHZ), SNAP, fs.dataset_url("vat_dereg"),
                                "dereg_grounds")
    assert [r["ico"] for r in kept] == ["37712080"]      # druhý (bez IČO) preskočený
    assert kept[0]["ic_dph"] == "SK1020007956"
    assert kept[0]["status"] == "dereg_grounds" and kept[0]["delete_date"] is None
    assert kept[0]["publish_date"] == date(2020, 3, 15) and kept[0]["reason_year"] == 2020
    assert counts["rows_total"] == 2 and counts["rows_with_ico"] == 1
    assert counts["rows_fo_no_ico"] == 1
    assert kept[0]["provenance"] == "observed" and kept[0]["snapshot_date"] == SNAP


def test_vat_deleted_carries_delete_date():
    kept, _ = fs.parse_vat(fs.iter_items(DPHV), SNAP, fs.dataset_url("vat_deleted"), "deleted")
    assert kept[0]["ico"] == "35343630" and kept[0]["status"] == "deleted"
    assert kept[0]["delete_date"] == date(2020, 6, 1)


def test_debtors_have_no_ico_so_nothing_is_stored():
    kept, counts = fs.parse_debtors(fs.iter_items(DSDD), SNAP, fs.dataset_url("tax_debtor"))
    assert kept == []                              # DPIA: bez IČO sa neukladá nič
    assert counts["rows_total"] == 1 and counts["rows_with_ico"] == 0
    assert counts["rows_fo_no_ico"] == 1


def test_tag_name_resilient_to_spelling():
    z = _zip_xml("Z", ["<Identifikacne_cislo_organizacie>37712080"
                       "</Identifikacne_cislo_organizacie><ICDPH>SK1</ICDPH>"
                       "<ROK_PORUSENIA>2019</ROK_PORUSENIA>"])
    kept, _ = fs.parse_vat(fs.iter_items(z), SNAP, "u", "dereg_grounds")
    assert kept[0]["ico"] == "37712080" and kept[0]["reason_year"] == 2019


def test_load_roundtrip_and_ingest_log(db):
    kept, counts = fs.parse_vat(fs.iter_items(DPHV), SNAP, fs.dataset_url("vat_deleted"), "deleted")
    assert fs.load_rows(db, "fs_vat_status", kept) == 1
    fs.log_ingest(db, "vat_deleted", counts)
    got = db.execute("SELECT ico, status, delete_date FROM fs_vat_status").fetchone()
    assert got == ("35343630", "deleted", date(2020, 6, 1))
    log = db.execute("SELECT rows_total, rows_with_ico FROM fs_ingest_log").fetchone()
    assert log == (1, 1)


def test_schema_has_no_personal_columns(db):
    banned = ("meno", "priezvisko", "name", "nazov", "adresa", "address", "ulica",
              "obec", "psc", "pobyt", "rodne", "dob")
    rows = db.execute("""SELECT table_name, column_name FROM information_schema.columns
        WHERE table_name LIKE 'fs\\_%' ESCAPE '\\'""").fetchall()
    offenders = [f"{t}.{c}" for t, c in rows if any(b in c.lower() for b in banned)]
    assert offenders == [], f"osobné stĺpce v schéme: {offenders}"


def test_build_fs_harvest_dataset_end_to_end(db):
    """Runner: fetch (fake) -> parse -> load -> ingest_log, do staging DB."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    import build_fs as bf
    counts = bf.harvest_dataset(db, "vat_deleted", SNAP, fetcher=lambda url: DPHV)
    assert counts["rows_with_ico"] == 1
    assert db.execute("SELECT ico, status, delete_date FROM fs_vat_status").fetchone() \
        == ("35343630", "deleted", date(2020, 6, 1))
    assert db.execute("SELECT dataset, rows_with_ico FROM fs_ingest_log").fetchone() \
        == ("vat_deleted", 1)


def test_build_fs_debtors_store_nothing_but_log_audit(db):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    import build_fs as bf
    counts = bf.harvest_dataset(db, "tax_debtor", SNAP, fetcher=lambda url: DSDD)
    assert db.execute("SELECT COUNT(*) FROM fs_tax_debtor").fetchone()[0] == 0   # DPIA
    assert counts["rows_total"] == 1 and counts["rows_fo_no_ico"] == 1           # audit
