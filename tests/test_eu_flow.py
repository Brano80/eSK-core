"""E0 — EU tok cez bránu. Offline, in-memory eu_payment_doc + rpo_entity.
Overuje: matica kto-komu, pomenovaná exclusion pile, zdroj=odtok (Σbunky+Σexcl=
Σdoklady), sektorový kolaps (sektor+unknown=cely), a že leak/orphan gate zdvihne.
"""
from pathlib import Path

import duckdb
import pytest

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine import eu_flow                        # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
NOW = "2026-07-31 00:00:00"


@pytest.fixture
def db():
    c = duckdb.connect(":memory:")
    c.execute((ROOT / "schema" / "eu_fund_v0.sql").read_text(encoding="utf-8"))
    c.execute((ROOT / "schema" / "eu_flow_v0.sql").read_text(encoding="utf-8"))
    c.execute("CREATE TABLE rpo_entity (rpo_id BIGINT, ico VARCHAR, esa2010_code VARCHAR)")
    for rid, ico, esa in [(100, "22222222", "11000"), (101, "33333333", "13000")]:
        c.execute("INSERT INTO rpo_entity VALUES (?,?,?)", [rid, ico, esa])
    docs = [  # itms_id, vlastnik, dodavatel, suma
        (1, "11111111", "22222222", 1000.0), (2, "11111111", "22222222", 500.0),
        (3, "11111111", "33333333", 2000.0),
        (4, "11111111", None, 300.0),          # no_payee
        (5, None, "22222222", 400.0),          # no_payer
        (6, "11111111", "22222222", None),     # no_amount
    ]
    for i, vl, do, su in docs:
        c.execute("INSERT INTO eu_payment_doc (itms_id, vlastnik_ico, dodavatel_ico, "
                  "celkova_vyska, fetched_at, provenance) VALUES (?,?,?,?,?,'observed')",
                  [i, vl, do, su, NOW])
    return c


def test_matrix_and_exclusion_pile(db):
    m = eu_flow.build_eu_flow_cells(db)
    cells = dict(db.execute("SELECT payer_ico||'>'||payee_ico, eur FROM eu_flow_cell").fetchall())
    assert cells == {"11111111>22222222": 1500.0, "11111111>33333333": 2000.0}
    assert db.execute("SELECT n_docs FROM eu_flow_cell WHERE payee_ico='22222222'").fetchone()[0] == 2
    assert m["payers"] == 1 and m["payees"] == 2 and m["eur"] == 3500.0
    excl = dict(db.execute("SELECT reason, eur FROM eu_flow_excluded").fetchall())
    assert excl["no_payee"] == 300.0 and excl["no_payer"] == 400.0
    assert "no_amount" in excl                      # spočítaný, suma NULL


def test_source_sink_holds_and_orphan_raises(db):
    eu_flow.build_eu_flow_cells(db)                 # nezdvihne (4200 = 3500 + 700)
    # vlož extra bunku nekrytú dokladmi → Σbunky prekročí Σdoklady → gate zdvihne
    db.execute("INSERT INTO eu_flow_cell VALUES ('11111111','99999999',NULL,9.0,1,"
               "'observed', now())")
    with pytest.raises(AssertionError):
        eu_flow.assert_eu_source_sink(db)


def test_sector_collapse_gated(db):
    eu_flow.build_eu_flow_cells(db)
    eu_flow.build_eu_sector(db)
    by = dict(db.execute("SELECT sector, eur FROM eu_flow_sector").fetchall())
    assert by["S.11"] == 1500.0 and by["S.13"] == 2000.0   # dodávateľ→sektor
    tot = db.execute("SELECT SUM(eur) FROM eu_flow_sector").fetchone()[0]
    assert tot == 3500.0                            # sektor + unknown = cely


def test_sector_unknown_without_rpo(db):
    db.execute("DROP TABLE rpo_entity")
    eu_flow.build_eu_flow_cells(db)
    eu_flow.build_eu_sector(db)
    rows = db.execute("SELECT sector, eur FROM eu_flow_sector").fetchall()
    assert rows == [("unknown", 3500.0)]            # nič sa nestratilo


def test_e0_orchestrator(db):
    r = eu_flow.build_e0(db)
    assert r["matrix"]["cells"] == 2 and r["matrix"]["eur"] == 3500.0
    assert any(x["sector"] == "S.11" for x in r["sector"]["by_sector"])
    # col je súčasť E0; bez dátumov v tomto fixture idú dodávateľské doklady do
    # no_year pile a col os je prázdna — orchestrátor to musí prejsť bez pádu.
    assert r["col"]["by_status"] == {}
    assert r["col"]["excluded"][0]["reason"] == "no_year"


# --------------------------- E-col (stĺpcová identita) --------------------- #
@pytest.fixture
def db_col(db):
    """Rozšíri base fixture o dátumy, ER mapovanie a obraty pre col identitu."""
    db.execute("CREATE TABLE er_entity (entity_id BIGINT, canonical_name VARCHAR, "
               "ico_norm VARCHAR)")
    db.execute("INSERT INTO er_entity VALUES (100,'Alfa s.r.o.','22222222'), "
               "(101,'Beta a.s.','33333333')")
    db.execute("CREATE TABLE entity_state_dependence (entity_id BIGINT, "
               "recent_revenue DOUBLE, rev_years INTEGER)")
    # Alfa: avg ročný obrat = 3000/2 = 1500 ; Beta: 800/1 = 800
    db.execute("INSERT INTO entity_state_dependence VALUES (100,3000.0,2),(101,800.0,1)")
    # datuj doklady 1,2,3 na rok 2018 (Alfa 1000+500=1500 ; Beta 2000)
    db.execute("UPDATE eu_payment_doc SET datum_uhrady = DATE '2018-05-01' "
               "WHERE itms_id IN (1, 2, 3)")
    # dodávateľ bez obratu (nie v ER) → no_control ; a doklad bez dátumu → no_year
    db.execute("INSERT INTO eu_payment_doc (itms_id, vlastnik_ico, dodavatel_ico, "
               "celkova_vyska, datum_uhrady, fetched_at, provenance) VALUES "
               "(7,'11111111','44444444',700.0, DATE '2018-06-01', ?, 'observed'), "
               "(8,'11111111','22222222',900.0, NULL, ?, 'observed')", [NOW, NOW])
    return db


def test_col_statuses(db_col):
    eu_flow.build_eu_col(db_col)
    rows = {ico: (st, rec, tv) for ico, st, rec, tv in db_col.execute(
        "SELECT payee_ico, status, eu_receipts, turnover FROM eu_flow_col").fetchall()}
    assert rows["22222222"] == ("ok", 1500.0, 1500.0)          # 1500 ≤ 1500 → ok
    assert rows["33333333"][0] == "VIOLATION" and rows["33333333"][1] == 2000.0  # 2000 > 800
    assert rows["44444444"] == ("no_control", 700.0, None)     # žiadny obrat
    # rozlíšenie entity + label prešlo
    assert db_col.execute("SELECT payee_entity, payee_label FROM eu_flow_col "
                          "WHERE payee_ico='22222222'").fetchone() == (100, "Alfa s.r.o.")
    assert db_col.execute("SELECT DISTINCT period_year FROM eu_flow_col").fetchall() == [(2018,)]


def test_col_no_year_pile_and_coverage(db_col):
    eu_flow.build_eu_col(db_col)                    # assert_eu_col_coverage beží vnútri
    # col os je PAYER-AGNOSTICKÁ (širšia než matica): stačí dodávateľ+suma. Doklad 5
    # (bez platiteľa, ale s dodávateľom 22222222 + 400) + doklad 8 (900) sú oba bez
    # dátumu → no_year pile = 2 doklady / 1300; nič do 2018 vedra.
    ny = db_col.execute("SELECT n_docs, eur FROM eu_flow_col_excluded "
                        "WHERE reason='no_year'").fetchone()
    assert ny == (2, 1300.0)
    # coverage (drží aj interný assert): Σ col (1500+2000+700=4200) + Σ no_year (1300)
    # = Σ VŠETKÝCH dodávateľských dokladov (1000+500+2000+400+700+900 = 5500)
    placed = db_col.execute("SELECT SUM(eu_receipts) FROM eu_flow_col").fetchone()[0]
    universe = db_col.execute("SELECT SUM(celkova_vyska) FROM eu_payment_doc WHERE "
                              "dodavatel_ico IS NOT NULL AND celkova_vyska IS NOT NULL").fetchone()[0]
    assert placed == 4200.0 and placed + 1300.0 == universe == 5500.0


def test_col_coverage_gate_raises_on_leak(db_col):
    eu_flow.build_eu_col(db_col)
    # vlož riadok nekrytý dokladmi → Σ umiestnené prekročí dodávateľské doklady
    db_col.execute("INSERT INTO eu_flow_col VALUES (2018,'55555555',NULL,NULL,"
                   "9.0,1,NULL,NULL,'no_control','x', now())")
    with pytest.raises(AssertionError):
        eu_flow.assert_eu_col_coverage(db_col)


def test_col_degrades_without_turnover_tables(db):
    """Bez er_entity/entity_state_dependence: col beží, všetko no_control, label=IČO,
    nič sa nevymyslí. (base `db` nemá tie tabuľky, ale doklady bez dátumu → no_year.)"""
    db.execute("UPDATE eu_payment_doc SET datum_uhrady = DATE '2019-01-01' "
               "WHERE itms_id IN (1, 2, 3)")
    eu_flow.build_eu_col(db)
    rows = db.execute("SELECT status, payee_label, turnover FROM eu_flow_col "
                      "ORDER BY payee_ico").fetchall()
    assert rows == [("no_control", "22222222", None), ("no_control", "33333333", None)]


def test_col_year_falls_back_to_datum_vyhotovenia(db):
    """D-064: keď chýba dátum úhrady, rok sa berie z dátumu vyhotovenia."""
    db.execute("UPDATE eu_payment_doc SET datum_uhrady = NULL, "
               "datum_vyhotovenia = DATE '2017-09-01' WHERE itms_id IN (1, 2)")
    eu_flow.build_eu_col(db)
    row = db.execute("SELECT period_year, eu_receipts FROM eu_flow_col "
                     "WHERE payee_ico='22222222'").fetchone()
    assert row == (2017, 1500.0)                     # rok z vyhotovenia, nie no_year


def test_col_out_of_range_year_goes_to_no_year(db):
    """D-066: zdrojový dátum s nemožným rokom (7202, druhý dátum tiež mimo okna) sa
    nesmie sparsovať do rok-bucketu — doklad padne do no_year pile."""
    db.execute("UPDATE eu_payment_doc SET datum_uhrady = DATE '2018-05-01' WHERE itms_id = 2")
    db.execute("UPDATE eu_payment_doc SET datum_uhrady = DATE '7202-01-01', "
               "datum_vyhotovenia = DATE '1922-01-01' WHERE itms_id = 1")
    eu_flow.build_eu_col(db)
    # jediný bucket: dodávateľ 22222222 rok 2018 = 500 (doklad 2). Doklad 1 (1000, oba
    # dátumy mimo okna) doň NEsmie spadnúť.
    rows = db.execute("SELECT payee_ico, period_year, eu_receipts FROM eu_flow_col").fetchall()
    assert rows == [("22222222", 2018, 500.0)]
    # doklad 1 (1000, out-of-range) + doklad 3 (2000, bez dátumu) + doklad 5 (400, bez
    # dátumu) → no_year, nie do vedra
    assert db.execute("SELECT n_docs, eur FROM eu_flow_col_excluded "
                      "WHERE reason='no_year'").fetchone() == (3, 3400.0)
    # žiadny riadok v eu_flow_col nemá rok mimo okna
    assert db.execute(
        "SELECT COUNT(*) FROM eu_flow_col WHERE period_year NOT BETWEEN ? AND ?",
        [eu_flow.EU_YEAR_MIN, eu_flow.EU_YEAR_MAX]).fetchone()[0] == 0


def test_col_recovers_year_from_plausible_vyhotovenie(db):
    """D-066: keď datum_uhrady má nemožný rok ale datum_vyhotovenia je v okne, vezme
    sa vyhotovenie (recovery), nie no_year."""
    db.execute("UPDATE eu_payment_doc SET datum_uhrady = DATE '7202-01-01', "
               "datum_vyhotovenia = DATE '2019-09-01' WHERE itms_id IN (1, 2)")
    eu_flow.build_eu_col(db)
    row = db.execute("SELECT period_year, eu_receipts FROM eu_flow_col "
                     "WHERE payee_ico='22222222'").fetchone()
    assert row == (2019, 1500.0)          # rok z vyhotovenia (úhrada mimo okna), 1000+500


def test_date_merge_sql_populates_and_coalesces():
    """Zdieľaný merge SQL (harvest_eu_dates.merge_sql): naplní vyhotovenie, a
    datum_uhrady cez COALESCE nikdy neprepíše existujúci reálny dátum NULLom."""
    from scripts.harvest_eu_dates import merge_sql
    c = duckdb.connect(":memory:")
    c.execute((ROOT / "schema" / "eu_fund_v0.sql").read_text(encoding="utf-8"))
    c.execute("INSERT INTO eu_payment_doc (itms_id, celkova_vyska, datum_uhrady, "
              "fetched_at, provenance) VALUES (1, 10, NULL, ?, 'observed'), "
              "(2, 20, DATE '2020-01-01', ?, 'observed')", [NOW, NOW])
    c.execute("CREATE TABLE eu_doc_date (itms_id BIGINT, datum_uhrady DATE, "
              "datum_vyhotovenia DATE, fetched_at TIMESTAMP)")
    c.execute("INSERT INTO eu_doc_date VALUES (1, DATE '2018-03-03', DATE '2018-02-02', ?), "
              "(2, NULL, DATE '2019-05-05', ?)", [NOW, NOW])
    c.execute(merge_sql("eu_doc_date"))
    r1 = c.execute("SELECT datum_uhrady, datum_vyhotovenia FROM eu_payment_doc "
                   "WHERE itms_id=1").fetchone()
    r2 = c.execute("SELECT datum_uhrady, datum_vyhotovenia FROM eu_payment_doc "
                   "WHERE itms_id=2").fetchone()
    from datetime import date
    assert r1 == (date(2018, 3, 3), date(2018, 2, 2))     # doklad 1 sa naplnil
    assert r2 == (date(2020, 1, 1), date(2019, 5, 5))     # COALESCE nechal existujúci
