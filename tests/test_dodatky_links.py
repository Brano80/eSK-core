"""Amendment-link mining — synthetic fixtures, no DB, no network.

The publisher-scoping case is the one that matters: contract numbers repeat
across publishers, so an unscoped match would silently attach an amendment to a
stranger's contract. Measured on the live register 2026-07-21: unscoped leaves
7,708 ambiguous rows, scoped leaves 295.
"""
from pathlib import Path

import duckdb
import pytest

from engine import dodatky

ROOT = Path(__file__).resolve().parents[1]

COLS = ("crz_id, contract_number, subject, party1_ico, ref, amount_total, "
        "date_signed")


@pytest.fixture
def conn():
    c = duckdb.connect(":memory:")
    c.execute(f"""CREATE TABLE crz_contract (
        crz_id BIGINT, contract_number VARCHAR, subject VARCHAR,
        party1_ico VARCHAR, ref VARCHAR, amount_total DOUBLE,
        date_signed DATE)""")
    rows = [
        # parent + child linked by crz_id in ref
        (1, "A-1", "Zmluva o dielo", "111", None, 1000.0, "2024-01-01"),
        (2, "A-1/d1", "Dodatok č. 1", "111", "1", 100.0, "2024-03-01"),
        # parent + child linked by contract_number in ref, same publisher
        (3, "B-7", "Rámcová zmluva", "222", None, 5000.0, "2024-02-01"),
        (4, "B-7/d1", "Dodatok č. 1", "222", "B-7", -250.0, "2024-05-01"),
        # DECOY: another publisher reuses contract number B-7
        (5, "B-7", "Úplne iná zmluva", "999", None, 42.0, "2024-02-02"),
        # self-reference -> quarantine
        (6, "C-9", "Zmluva", "333", "C-9", 10.0, "2024-01-05"),
        # ref points nowhere -> quarantine
        (7, "D-2", "Dodatok č. 2", "444", "NEEXISTUJE", 7.0, "2024-01-06"),
        # ambiguous WITHIN one publisher -> quarantine
        (8, "E-5", "Zmluva", "555", None, 1.0, "2024-01-07"),
        (9, "E-5", "Zmluva rovnakého čísla", "555", None, 2.0, "2024-01-08"),
        (10, "E-5/d1", "Dodatok", "555", "E-5", 3.0, "2024-01-09"),
    ]
    c.executemany(f"INSERT INTO crz_contract ({COLS}) VALUES (?,?,?,?,?,?,?)", rows)
    dodatky.init_schema(c, ROOT / "schema" / "dodatok_v0.sql")
    return c


def test_links_by_crz_id_and_by_number(conn):
    dodatky.build_dodatok_links(conn)
    got = dict(conn.execute("SELECT dodatok_crz_id, parent_crz_id "
                            "FROM crz_dodatok").fetchall())
    assert got == {2: 1, 4: 3}


def test_publisher_scoping_ignores_another_publishers_identical_number(conn):
    """The decoy (crz_id 5) reuses 'B-7' under a different IČO and must not win."""
    dodatky.build_dodatok_links(conn)
    parent, = conn.execute("SELECT parent_crz_id FROM crz_dodatok "
                           "WHERE dodatok_crz_id = 4").fetchone()
    assert parent == 3


def test_unusable_refs_are_quarantined_with_a_reason(conn):
    dodatky.build_dodatok_links(conn)
    got = dict(conn.execute("SELECT dodatok_crz_id, reason "
                            "FROM crz_dodatok_unresolved").fetchall())
    assert got == {6: "self_reference", 7: "no_candidate", 10: "ambiguous"}


def test_confidence_is_never_certain(conn):
    dodatky.build_dodatok_links(conn)
    assert all(0 < c < 1.0 for (c,) in
               conn.execute("SELECT confidence FROM crz_dodatok").fetchall())


def test_rebuild_is_idempotent(conn):
    a = dodatky.build_dodatok_links(conn)
    b = dodatky.build_dodatok_links(conn)
    assert a == b and a["resolved"] == 2 and a["rejected"] == 3


def test_stats_state_coverage(conn):
    s = dodatky.build_dodatok_links(conn)
    assert s["by_method"] == {"ref_id": 1, "ref_number_publisher": 1}
    assert abs(s["coverage_of_ref"] - 2 / 5) < 1e-9


def test_the_amount_formula_refuses_what_it_cannot_explain():
    """Was a D-013 guard asserting no formula existed while semantics were
    unmeasured. Measured 2026-07-22 on 109 contracts, so the rule now exists —
    but the guard survives in its real form: it must REFUSE, not approximate."""
    assert dodatky.amount_effective(100.0, [5.0], 999.0) == (None, None, None)
    assert dodatky.amount_effective(100.0, [5.0], 105.0)[1] == "delta"


def test_classify_scraped_annotates_and_separates_unexplained_from_not_delta():
    """D-025. `reconciles` is the DELTA check alone, so it reported 57 of 109
    scraped contracts as failing when only 37 are genuinely unexplained — the
    other 20 follow restatement / not_recomputed / undisclosed. The stored
    classification has to tell those apart or a reader draws the wrong conclusion."""
    import duckdb
    from connectors import crz_dodatky as cd
    c = duckdb.connect(":memory:")
    cd.init_schema(c, ROOT / "schema" / "dodatok_page_v0.sql")
    rows = [
        # delta: 100 + 5 = 105
        (1, 100.0, 105.0, 1, 5.0, [5.0]),
        # restatement: total equals the last non-zero amendment
        (2, 900.0, 700.0, 2, 1300.0, [600.0, 700.0]),
        # not recomputed: total still equals the base
        (3, 400.0, 400.0, 1, 50.0, [50.0]),
        # nothing explains it
        (4, 10.0, 999.0, 1, 5.0, [5.0]),
    ]
    for cid, base, celk, n, s, amts in rows:
        c.execute("INSERT INTO crz_contract_page (crz_id, zmluvne_dohodnuta, celkova,"
                  " n_dodatkov, sum_dodatkov, residual, reconciles, fetched_at,"
                  " provenance) VALUES (?,?,?,?,?,?,?, now(), 'observed')",
                  [cid, base, celk, n, s, celk - (base + s), abs(celk - (base + s)) < 0.02])
        for i, a in enumerate(amts, 1):
            c.execute("INSERT INTO crz_dodatok_page (parent_crz_id, poradie,"
                      " amount_eur, provenance) VALUES (?,?,?, 'observed')", [cid, i, a])

    dodatky.classify_scraped(c)
    got = dict(c.execute("SELECT crz_id, value_rule FROM crz_contract_page").fetchall())
    assert got == {1: "delta", 2: "restatement", 3: "not_recomputed", 4: None}

    # only the trustworthy rules yield a number; the others yield nothing
    vals = dict(c.execute("SELECT crz_id, value_eur FROM crz_contract_page").fetchall())
    assert vals[1] == 105.0 and vals[2] == 700.0
    assert vals[3] is None and vals[4] is None

    # and the point of the defect: `reconciles` is FALSE on 3 contracts,
    # but only ONE of them is actually unexplained
    not_delta, = c.execute("SELECT COUNT(*) FROM crz_contract_page "
                           "WHERE NOT reconciles").fetchone()
    unexplained, = c.execute("SELECT COUNT(*) FROM crz_contract_page "
                             "WHERE value_rule IS NULL").fetchone()
    assert not_delta == 3 and unexplained == 1


def test_wilson_interval_is_honest_at_the_edges():
    """A normal approximation gives 0-width intervals at 0/n and n/n, which would
    read as certainty from a handful of observations. Wilson does not."""
    import scripts.scrape_dodatky as sd
    lo, hi = sd._wilson(0, 10)
    assert lo == 0.0 and hi > 0.25          # 0 of 10 is NOT "0%, certainly"
    lo, hi = sd._wilson(10, 10)
    assert hi == 1.0 and lo < 0.8           # 10 of 10 is NOT "100%, certainly"
    lo, hi = sd._wilson(200, 400)
    assert lo < 0.5 < hi and (hi - lo) < 0.12
    assert sd._wilson(0, 0) == (0.0, 0.0)


def test_marker_validation_scores_a_never_firing_marker_as_useless():
    """The reason the check is BALANCED. Only 2.3% of the register is amended, so
    a marker that never fires would be 97.7% 'accurate' on the natural mix. On a
    balanced set its sensitivity is 0 and the uselessness is visible."""
    import scripts.scrape_dodatky as sd
    amended, unamended = 150, 150
    tp, fn = 0, amended               # never fires
    tn, fp = unamended, 0
    sensitivity = tp / (tp + fn)
    specificity = tn / (tn + fp)
    assert sensitivity == 0.0 and specificity == 1.0
    naive_accuracy_on_register = (0 * 2.3 + 100 * 97.7) / 100
    assert naive_accuracy_on_register > 97          # the misleading number
    lo, hi = sd._wilson(tp, tp + fn)
    assert hi < 0.03                                # and the honest one
