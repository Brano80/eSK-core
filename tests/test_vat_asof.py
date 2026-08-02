"""VAT temporal as-of join (refinement A). Offline, in-memory flow_cell × fs_vat_status.
Overuje: rozdelenie platieb after/before podľa roku účinnosti statusu; rok
účinnosti = 'ambiguous' (nehádame); firma s oboma statusmi = dva riadky; najnovší
snapshot vyhráva; dodávateľ bez statusu sa neanotuje.
"""
from datetime import date
from pathlib import Path

import duckdb
import pytest

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine import vat_asof                       # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
NOW = "2026-07-30 00:00:00"


@pytest.fixture
def db():
    c = duckdb.connect(":memory:")
    c.execute((ROOT / "schema" / "flow_v0.sql").read_text(encoding="utf-8"))
    c.execute((ROOT / "schema" / "fs_v0.sql").read_text(encoding="utf-8"))
    # flow_cell: platby po rokoch
    for yr, payee, eur, n in [(2021,"A",100,2),(2023,"A",200,3),(2024,"A",50,1),
                              (2021,"B",300,4),(2022,"C",500,5)]:
        c.execute("INSERT INTO flow_cell VALUES (?,?,?,?,?,?,?,?)",
                  [yr, "P1", payee, None, eur, n, "observed", NOW])
    # fs_vat_status: A vymazaný 2023, B dôvody 2020, C vymazaný 2022 + dôvody 2019
    def vat(ico, status, pub, dele):
        c.execute("INSERT INTO fs_vat_status VALUES (?,?,?,?,?,?,?,?,?,?)",
                  [ico, "SK"+ico, status, pub, None, dele, date(2026,7,30),
                   "u", NOW, "observed"])
    vat("A","deleted", date(2023,2,1), date(2023,6,1))
    vat("B","dereg_grounds", date(2020,1,1), None)
    vat("C","deleted", date(2022,3,1), date(2022,3,1))
    vat("C","dereg_grounds", date(2019,1,1), None)
    return c


def _row(c, ico, status):
    return c.execute("""SELECT eur_after, eur_before, eur_ambiguous, n_after, effective_date
        FROM flow_vat_asof WHERE payee_ico=? AND status=?""", [ico, status]).fetchone()


def test_deleted_splits_payments_by_year(db):
    vat_asof.build_vat_asof(db)
    after, before, amb, n_after, eff = _row(db, "A", "deleted")
    assert after == 50      # 2024 > 2023
    assert before == 100    # 2021 < 2023
    assert amb == 200       # 2023 == rok účinnosti → ambiguous, nehádame
    assert n_after == 1 and eff == date(2023, 6, 1)


def test_dereg_grounds_uses_publish_date(db):
    vat_asof.build_vat_asof(db)
    after, before, amb, n_after, eff = _row(db, "B", "dereg_grounds")
    assert after == 300 and before == 0 and amb == 0     # 2021 > 2020
    assert eff == date(2020, 1, 1)


def test_same_year_is_ambiguous_not_guessed(db):
    vat_asof.build_vat_asof(db)
    after, before, amb, _, _ = _row(db, "C", "deleted")
    assert (after, before, amb) == (0, 0, 500)           # platba 2022 == výmaz 2022


def test_firm_with_both_statuses_gets_two_rows(db):
    vat_asof.build_vat_asof(db)
    n = db.execute("SELECT COUNT(*) FROM flow_vat_asof WHERE payee_ico='C'").fetchone()[0]
    assert n == 2
    # cez dereg_grounds (2019) je tá istá platba 'after'
    after, *_ = _row(db, "C", "dereg_grounds")
    assert after == 500


def test_summary_per_status_and_supplier_without_status_not_annotated(db):
    s = vat_asof.build_vat_asof(db)
    assert s["rows"] == 4
    bs = {r["status"]: r for r in s["by_status"]}
    # deleted: A(after 50) + C(after 0)  → after 50, before 100, amb 200+500=700; 1 dod. po
    assert bs["deleted"]["eur_after"] == 50 and bs["deleted"]["suppliers_after"] == 1
    assert bs["deleted"]["eur_before"] == 100 and bs["deleted"]["eur_ambiguous"] == 700
    # dereg_grounds: B(300) + C(500) → after 800; 2 dod. po (žiadny cross-status double-count)
    assert bs["dereg_grounds"]["eur_after"] == 800 and bs["dereg_grounds"]["suppliers_after"] == 2
    # dodávateľ bez fs_vat_status sa neobjaví
    db.execute("INSERT INTO flow_cell VALUES (2021,'P1','Z',NULL,9,1,'observed',?)", [NOW])
    vat_asof.build_vat_asof(db)
    assert db.execute("SELECT COUNT(*) FROM flow_vat_asof WHERE payee_ico='Z'").fetchone()[0] == 0


def test_latest_snapshot_wins(db):
    # novší snapshot A/deleted s iným dátumom výmazu má prednosť
    db.execute("INSERT INTO fs_vat_status VALUES ('A','SKA','deleted',?,NULL,?,?,?,?,?)",
               [date(2024,1,1), date(2024,5,1), date(2026,8,15), "u", NOW, "observed"])
    vat_asof.build_vat_asof(db)
    _, _, _, _, eff = _row(db, "A", "deleted")
    assert eff == date(2024, 5, 1)                        # z novšieho snapshotu
    after, before, amb, *_ = _row(db, "A", "deleted")
    assert (after, before, amb) == (0, 300, 50)          # eff rok 2024: 2021/2023 pred, 2024 amb
