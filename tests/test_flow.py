"""M0 — the smallest gated money-flow. The gate is the point of the whole layer,
so these tests hold its contract: a body reconciles against its budget with a
labelled residual; an over-margin body is FLAGGED, not clamped; a payment with no
source or no sink never becomes a cell; observed and derived euros stay apart.

All in-memory. See docs/reconciliation-milestone.md §5.
"""
import duckdb
import pytest

from engine import flow


@pytest.fixture
def db():
    c = duckdb.connect(":memory:")
    # Only the layer under test comes from its real schema; the upstream tables are
    # defined minimally here so the fixture is small and independent of their
    # (constraint-heavy) production schemas.
    c.execute(open("schema/flow_v0.sql").read())
    c.execute("""CREATE TABLE faktura (faktura_uid VARCHAR,
        objednavatel_ico VARCHAR, objednavatel_nazov VARCHAR, dodavatel_ico VARCHAR,
        dodavatel_nazov VARCHAR, hodnota_eur DOUBLE, datum_uhrady DATE,
        datum_uctovania DATE, datum_dorucenia DATE, source_url VARCHAR,
        storno BOOLEAN)""")
    c.execute("CREATE TABLE faktura_raw (url VARCHAR, publisher VARCHAR)")
    c.execute("""CREATE TABLE er_entity (entity_id BIGINT,
        canonical_name VARCHAR, ico_norm VARCHAR, terminated DATE)""")
    c.execute("""CREATE TABLE er_name_variant (ico_norm VARCHAR,
        name_variant VARCHAR, name_norm VARCHAR, n BIGINT, is_canonical BOOLEAN)""")
    c.execute("""CREATE TABLE entity_state_dependence (
        entity_id BIGINT, recent_revenue DOUBLE, rev_years INTEGER)""")
    c.execute("""CREATE TABLE faktura_supplier_link (
        faktura_uid VARCHAR, dodavatel_ico VARCHAR, method VARCHAR,
        confidence DOUBLE)""")
    # M2.0: ESA2010 sector lives on rpo_entity (rpo_id == er_entity.entity_id)
    c.execute("CREATE TABLE rpo_entity (rpo_id BIGINT, esa2010_code VARCHAR)")
    c.executemany("INSERT INTO rpo_entity (rpo_id, esa2010_code) VALUES (?,?)", [
        (1, "11002"),    # Alfa  -> S.11 non-financial corporation
        (2, "14100"),    # Beta  -> S.14 household / sole trader
    ])

    # Named columns everywhere (the schemas may carry extra columns; a positional
    # INSERT would be the very D-024 bug the engine guards against).
    # --- entities ---
    c.executemany("INSERT INTO er_entity (entity_id, canonical_name, ico_norm) "
                  "VALUES (?,?,?)", [
        (1, "Firma Alfa s.r.o.", "36000001"),   # supplier, turnover 500
        (2, "Firma Beta a.s.", "36000002"),      # supplier, no turnover on record
        # the two paying bodies, so the chapter→IČO mapper can ground on a payer
        (10, "Ministerstvo Clean SR", "30000011"),
        (20, "Ministerstvo Over SR", "30000022"),
    ])
    # rev_years=1 so avg annual turnover (D-055) == recent_revenue for the test
    c.execute("INSERT INTO entity_state_dependence "
              "(entity_id, recent_revenue, rev_years) VALUES (1, 500.0, 1)")

    # --- invoices ---
    c.executemany("""INSERT INTO faktura (faktura_uid, objednavatel_ico,
        objednavatel_nazov, dodavatel_ico, dodavatel_nazov, hodnota_eur,
        datum_uhrady, storno) VALUES (?,?,?,?,?,?,?,?)""", [
        # Clean body (11111...->30000011): budget 1000, observed 600 -> residual 400
        ("a1", "30000011", "MC", "36000001", "Alfa", 400.0, "2025-03-01", False),
        ("a2", "30000011", "MC", "36000001", "Alfa", 200.0, "2025-05-01", False),
        # Over-margin body: budget 100, observed 300 -> VIOLATION
        ("b1", "30000022", "MO", "36000002", "Beta", 300.0, "2025-04-01", False),
        # a DERIVED euro: no published IČO, bridged by name to Alfa
        ("a3", "30000011", "MC", None, "Alfa s.r.o.", 100.0, "2025-06-01", False),
        # storno excluded
        ("a4", "30000011", "MC", "36000001", "Alfa", 9999.0, "2025-06-01", True),
        # no PAYER at all (junk ico AND no buyer name) -> excluded, never a cell
        ("x1", "0", None, "36000001", "Alfa", 50.0, "2025-06-01", False),
        # no PAYEE (no ico, no bridge) -> excluded
        ("x2", "30000011", "MC", None, "Nikto", 70.0, "2025-06-01", False),
        # no YEAR (null payment date) -> excluded from reconciliation
        ("x3", "30000011", "MC", "36000001", "Alfa", 30.0, None, False),
    ])
    c.execute("""INSERT INTO faktura_supplier_link
        (faktura_uid, dodavatel_ico, method, confidence)
        VALUES ('a3','36000001','name_exact',0.85)""")

    chapter_rows = [
        {"chapter_code": "11", "chapter_name": "Ministerstvo Clean SR",
         "expenditure_actual": 1000.0},
        {"chapter_code": "22", "chapter_name": "Ministerstvo Over SR",
         "expenditure_actual": 100.0},
    ]
    # org tree: each ministry is its own chapter; a sub-org rolls up in a later test
    org_rows = [
        {"org_name": "Ministerstvo Clean SR", "chapter_code": "11",
         "chapter_name": "Ministerstvo Clean SR"},
        {"org_name": "Ministerstvo Over SR", "chapter_code": "22",
         "chapter_name": "Ministerstvo Over SR"},
    ]
    return c, chapter_rows, org_rows


def test_a_clean_body_reconciles_with_a_labelled_residual(db):
    c, ch, org = db
    flow.build_m0(c, 2025, ch, org)
    row = c.execute("""SELECT observed, control, residual, status
        FROM flow_reconciliation
        WHERE axis='row' AND key_ico='11'""").fetchone()
    observed, control, residual, status = row
    assert observed == 700.0            # 400 + 200 observed + 100 name-bridged
    assert control == 1000.0
    assert residual == 300.0            # exactly control - observed, not clamped
    assert status == "ok"


def test_m1_bounds_observed_by_the_invoiceable_budget_line(db):
    """M1: invoices reconcile against goods/services + capital (what is invoiced),
    not total expenditure. The residual becomes 'unobserved invoiced spend', and
    payroll/transfers are correctly outside the comparison."""
    c, ch, org = db
    purchasable = {"11": {"goods_services": 500.0, "capital": 300.0},   # 800 of 1000
                   "22": {"goods_services": 40.0, "capital": 10.0}}
    flow.build_m0(c, 2025, ch, org, purchasable)
    ctrl, ctot, basis, residual, status = c.execute("""SELECT control,
        control_total, control_basis, residual, status FROM flow_reconciliation
        WHERE axis='row' AND key_ico='11'""").fetchone()
    assert ctrl == 800.0                 # bound is the invoiceable line, not 1000
    assert ctot == 1000.0                # total still carried for context
    assert basis == "purchasable"
    assert residual == 100.0             # 800 invoiceable - 700 observed
    assert status == "ok"


def test_m1_flags_ekv_split_exceeding_total(db):
    """D-054: goods/services + capital cannot exceed total expenditure. When
    rozpocet's own endpoints disagree (MIRRI, live), fall back to the total as the
    bound and flag it — never present an impossible 'parts > whole' as ok."""
    c, ch, org = db
    # chapter 11 total is 1000 (fixture); make the EKV parts exceed it
    purchasable = {"11": {"goods_services": 800.0, "capital": 500.0}}  # 1300 > 1000
    flow.build_m0(c, 2025, ch, org, purchasable)
    ctrl, ctot, basis, status = c.execute("""SELECT control, control_total,
        control_basis, status FROM flow_reconciliation
        WHERE axis='row' AND key_ico='11'""").fetchone()
    assert ctrl == 1000.0                       # bound fell back to the total
    assert ctot == 1000.0
    assert basis == "total_ekv_inconsistent"    # and it is FLAGGED, not hidden
    assert status == "ok"                        # 700 observed <= 1000, still ok


def test_m1_falls_back_to_total_when_no_ekv_split_is_loaded(db):
    c, ch, org = db
    flow.build_m0(c, 2025, ch, org)      # no purchasable
    ctrl, basis = c.execute("""SELECT control, control_basis
        FROM flow_reconciliation WHERE axis='row' AND key_ico='11'""").fetchone()
    assert ctrl == 1000.0 and basis == "total"


def test_an_over_margin_body_is_flagged_not_clamped(db):
    c, ch, org = db
    flow.build_m0(c, 2025, ch, org)
    observed, control, residual, status = c.execute("""SELECT observed, control,
        residual, status FROM flow_reconciliation
        WHERE axis='row' AND key_ico='22'""").fetchone()
    assert observed == 300.0
    assert control == 100.0
    assert status == "VIOLATION"        # surfaced
    assert residual == -200.0           # the overshoot is shown, not hidden


def test_observed_and_derived_euros_stay_separable(db):
    c, ch, org = db
    flow.build_m0(c, 2025, ch, org)
    # in the cell: two provenance rows for the same payer->payee
    provs = dict(c.execute("""SELECT provenance, eur FROM flow_cell
        WHERE payer_ico='30000011' AND payee_ico='36000001'
        ORDER BY provenance""").fetchall())
    assert provs == {"observed": 600.0, "name_match": 100.0}
    # wait: observed 600 includes a1+a2; the clean-body reconciliation observed is 700
    # (600 observed + 100 derived). Re-check the row line reflects both, split out.
    obs, der = c.execute("""SELECT observed, observed_derived FROM flow_reconciliation
        WHERE axis='row' AND key_ico='11'""").fetchone()
    assert obs == 700.0 and der == 100.0


def test_a_payment_with_no_source_or_sink_never_becomes_a_cell(db):
    c, ch, org = db
    rep = flow.build_m0(c, 2025, ch, org)["cells"]
    assert rep["excluded_no_payer"] == 1     # x1
    assert rep["excluded_no_payee"] == 1     # x2
    assert rep["excluded_no_year"] == 1      # x3
    # none of them leaked into the matrix
    leaked = c.execute("""SELECT COUNT(*) FROM flow_cell
        WHERE payer_ico IS NULL OR payee_ico IS NULL OR period_year IS NULL"""
        ).fetchone()[0]
    assert leaked == 0


def test_col_bound_is_average_annual_not_the_multiyear_sum(db):
    """D-055: recent_revenue is a MULTI-YEAR sum. The column bound must be the
    AVERAGE annual turnover (÷ rev_years), or a one-year receipt is compared to
    several years of revenue and never flags."""
    c, ch, org = db
    # entity 2 files €900 over 3 years -> avg €300/yr; it receives 700 in 2025
    c.execute("INSERT INTO entity_state_dependence "
              "(entity_id, recent_revenue, rev_years) VALUES (2, 900.0, 3)")
    c.execute("""INSERT INTO faktura (faktura_uid, objednavatel_ico,
        objednavatel_nazov, dodavatel_ico, dodavatel_nazov, hodnota_eur,
        datum_uhrady, storno) VALUES
        ('e1','30000011','MC','36000002','Beta', 700.0, '2025-05-01', FALSE)""")
    flow.build_m0(c, 2025, ch, org)
    ctrl, status = c.execute("""SELECT control, status FROM flow_reconciliation
        WHERE axis='col' AND key_entity=2""").fetchone()
    assert ctrl == 300.0                 # 900 / 3 years, NOT 900
    assert status == "VIOLATION"         # 700 received > 300 avg annual turnover


def test_the_column_identity_flags_receipts_above_turnover(db):
    c, ch, org = db
    flow.build_m0(c, 2025, ch, org)
    # Alfa (entity 1) gets 700 (600 observed + 100 derived) but files turnover 500
    observed, control, status = c.execute("""SELECT observed, control, status
        FROM flow_reconciliation WHERE axis='col' AND key_entity=1""").fetchone()
    assert observed == 700.0
    assert control == 500.0
    assert status == "VIOLATION"         # state receipts exceed filed turnover


def test_the_gate_holds_source_equals_sink(db):
    """assert_source_sink runs inside reconcile; if the matrix leaked it would have
    raised. Confirm the three totals agree explicitly too."""
    c, ch, org = db
    flow.build_m0(c, 2025, ch, org)
    cells = c.execute("SELECT SUM(eur) FROM flow_cell WHERE period_year=2025").fetchone()[0]
    rows = c.execute("""SELECT SUM(observed) FROM flow_reconciliation
        WHERE period_year=2025 AND axis='row'""").fetchone()[0]
    cols = c.execute("""SELECT SUM(observed) FROM flow_reconciliation
        WHERE period_year=2025 AND axis='col'""").fetchone()[0]
    assert cells == rows == cols == 1000.0    # 600 + 100 + 300


def test_the_schema_forbids_a_source_or_sink_less_cell(db):
    """First line of defence: the DB itself refuses a cell with no payer/payee."""
    c, _, _ = db
    with pytest.raises(duckdb.ConstraintException):
        c.execute("""INSERT INTO flow_cell (period_year, payer_ico, payee_ico,
            payee_entity, eur, n_invoices, provenance, derived_at)
            VALUES (2025, NULL, '36000001', 1, 5.0, 1, 'observed', now())""")


def test_a_cell_added_after_reconcile_makes_the_gate_raise(db):
    """Second line: if the matrix changes under the reconciliation, source≠sink and
    the gate refuses to certify it stale."""
    c, ch, org = db
    flow.build_m0(c, 2025, ch, org)
    c.execute("""INSERT INTO flow_cell (period_year, payer_ico, payee_ico,
        payee_entity, eur, n_invoices, provenance, derived_at)
        VALUES (2025, '30000011', '36000002', 2, 5.0, 1, 'observed', now())""")
    with pytest.raises(AssertionError, match="leaked"):
        flow.assert_source_sink(c, 2025)


def test_a_supplier_ico_with_several_entity_rows_makes_one_cell(db):
    """D-048: er_entity.ico_norm is not unique. Two entity rows for Alfa's IČO must
    not fan the invoices out and multiply the euros — one cell, correct sum."""
    c, ch, org = db
    c.execute("INSERT INTO er_entity (entity_id, canonical_name, ico_norm) "
              "VALUES (99, 'Firma Alfa (zaniknutá pobočka)', '36000001')")
    flow.build_m0(c, 2025, ch, org)
    cells = c.execute("""SELECT COUNT(*), SUM(eur) FROM flow_cell
        WHERE payee_ico='36000001' AND provenance='observed'""").fetchone()
    assert cells == (1, 600.0)          # one cell, euros NOT doubled by the 2 entities
    # source=sink still holds (reconcile would have raised otherwise)
    total = c.execute("SELECT SUM(eur) FROM flow_cell WHERE period_year=2025").fetchone()[0]
    assert total == 1000.0


def test_chapter_matches_a_body_across_the_SR_abbreviation(db):
    """D-049 follow-up: the budget writes '… SR', the register '… Slovenskej
    republiky'. A ministry paying under the long form must still map to its
    short-form chapter."""
    c, _, _ = db
    # a third body that pays, whose registered name uses the long form
    c.execute("INSERT INTO er_entity (entity_id, canonical_name, ico_norm) "
              "VALUES (30, 'Ministerstvo Longform Slovenskej republiky', '30000033')")
    c.execute("""INSERT INTO faktura (faktura_uid, objednavatel_ico,
        objednavatel_nazov, dodavatel_ico, dodavatel_nazov, hodnota_eur,
        datum_uhrady, storno) VALUES
        ('c1','30000033','ML','36000001','Alfa',10.0,'2025-02-01',FALSE)""")
    ch = [{"chapter_code": "33", "chapter_name": "Ministerstvo Longform SR",
           "expenditure_actual": 50.0}]
    org = [{"org_name": "Ministerstvo Longform SR", "chapter_code": "33",
            "chapter_name": "Ministerstvo Longform SR"}]
    flow.build_m0(c, 2025, ch, org)
    row = c.execute("""SELECT control, status FROM flow_reconciliation
        WHERE axis='row' AND key_ico='33'""").fetchone()
    assert row == (50.0, "ok")          # matched despite SR vs Slovenskej republiky


def test_suborg_payments_roll_up_into_the_parent_chapter(db):
    """M0.1: a subordinate org (DataCentrum) pays under its OWN IČO. Its euros must
    land on the parent chapter's line (via the org tree), not vanish as unmatched —
    this is the whole point of the rollup."""
    c, ch, org = db
    # DataCentrum, a sub-org of chapter 11 (Clean), paying its own supplier
    c.execute("INSERT INTO er_entity (entity_id, canonical_name, ico_norm) "
              "VALUES (40, 'DataCentrum', '30000040')")
    c.execute("""INSERT INTO faktura (faktura_uid, objednavatel_ico,
        objednavatel_nazov, dodavatel_ico, dodavatel_nazov, hodnota_eur,
        datum_uhrady, storno) VALUES
        ('d1','30000040','DataCentrum','36000001','Alfa',150.0,'2025-03-01',FALSE)""")
    org = org + [{"org_name": "DataCentrum", "chapter_code": "11",
                  "chapter_name": "Ministerstvo Clean SR"}]
    flow.build_m0(c, 2025, ch, org)
    # chapter 11 observed = ministry 700 + DataCentrum 150 = 850, against budget 1000
    observed, control, residual = c.execute("""SELECT observed, control, residual
        FROM flow_reconciliation WHERE axis='row' AND key_ico='11'""").fetchone()
    assert observed == 850.0
    assert control == 1000.0
    assert residual == 150.0
    # and DataCentrum did NOT appear as its own unmapped line
    solo = c.execute("""SELECT COUNT(*) FROM flow_reconciliation
        WHERE axis='row' AND key_ico='30000040'""").fetchone()[0]
    assert solo == 0


def test_no_payment_date_falls_back_to_the_accounting_date(db):
    """D-051: the Ministry of Defence feed has no datum_uhrady. A cell still needs a
    year, so it falls back to the receipt/accounting date rather than dropping."""
    c, ch, org = db
    c.execute("""INSERT INTO faktura (faktura_uid, objednavatel_ico,
        objednavatel_nazov, dodavatel_ico, dodavatel_nazov, hodnota_eur,
        datum_uhrady, datum_dorucenia, storno) VALUES
        ('p1','30000011','MC','36000001','Alfa', 45.0, NULL, '2025-07-15', FALSE)""")
    rep = flow.build_m0(c, 2025, ch, org)
    assert rep["cells"]["excluded_no_year"] == 1     # only x3 (no date at all)
    yr = c.execute("SELECT SUM(eur) FROM flow_cell WHERE period_year=2025 "
                   "AND payee_ico='36000001'").fetchone()[0]
    assert yr == 745.0                                # 700 + the 45 dated by receipt


def test_unmatched_subunit_rolls_up_via_its_feed_publisher(db):
    """D-052: a sub-unit whose OWN name isn't in the org tree (the tree lists it
    under a different spelling) still rolls up, because its feed publisher — the
    ministry — IS a chapter. This is what pulls the Ministry of Defence feed's
    hundreds of sub-units into chapter 11 without matching each name."""
    c, ch, org = db
    c.execute("""INSERT INTO faktura (faktura_uid, objednavatel_ico,
        objednavatel_nazov, dodavatel_ico, dodavatel_nazov, hodnota_eur,
        datum_uhrady, source_url, storno) VALUES
        ('q1', NULL, 'Nejaká vojenská podjednotka', '36000001', 'Alfa', 60.0,
         '2025-04-01', 'http://feed/clean', FALSE)""")
    c.execute("INSERT INTO faktura_raw (url, publisher) "
              "VALUES ('http://feed/clean', 'Ministerstvo Clean SR')")
    flow.build_m0(c, 2025, ch, org)
    observed = c.execute("""SELECT observed FROM flow_reconciliation
        WHERE axis='row' AND key_ico='11'""").fetchone()[0]
    assert observed == 760.0                      # 700 ministry + 60 via publisher
    prov = c.execute("""SELECT provenance FROM flow_payer_chapter
        WHERE chapter_code = '11' AND matched_name LIKE '%vojenska%'""").fetchone()
    assert prov[0] == "publisher+tree"            # resolved by feed, not by own name


def test_no_ico_buyer_rolls_up_by_name(db):
    """D-050: the Ministry of Defence feed publishes its buyer as a sub-unit NAME
    with no IČO. Such rows must still enter the matrix and roll up to their chapter
    by name, not fall out as 'no payer'."""
    c, ch, org = db
    # a defence sub-unit paying, with NO buyer IČO — only the name
    c.execute("""INSERT INTO faktura (faktura_uid, objednavatel_ico,
        objednavatel_nazov, dodavatel_ico, dodavatel_nazov, hodnota_eur,
        datum_uhrady, storno) VALUES
        ('m1', NULL, 'Akadémia OS SR', '36000001', 'Alfa', 90.0, '2025-05-01', FALSE)""")
    org = org + [{"org_name": "Akadémia OS SR", "chapter_code": "11",
                  "chapter_name": "Ministerstvo Clean SR"}]
    rep = flow.build_m0(c, 2025, ch, org)
    # it did NOT count as no-payer
    assert rep["cells"]["excluded_no_payer"] == 1     # only the true-null x1
    # and its euros rolled into chapter 11
    observed = c.execute("""SELECT observed FROM flow_reconciliation
        WHERE axis='row' AND key_ico='11'""").fetchone()[0]
    assert observed == 790.0                          # 700 ministry + 90 sub-unit


def test_sector_collapse_splits_by_esa_and_loses_no_euro(db):
    """M2.0: the observed matrix collapsed onto counterparty ESA2010 sector. The
    sector totals must equal the observed cell total — the collapse loses no euro."""
    c, ch, org = db
    flow.build_m0(c, 2025, ch, org)
    secs = dict(c.execute("""SELECT sector, SUM(eur) FROM flow_sector
        WHERE period_year=2025 GROUP BY 1""").fetchall())
    total = c.execute("SELECT SUM(eur) FROM flow_cell WHERE period_year=2025").fetchone()[0]
    assert round(sum(secs.values()), 2) == round(total, 2) == 1000.0
    assert secs["S.11"] == 700.0        # Alfa: 600 observed + 100 name-bridged
    assert secs["S.14"] == 300.0        # Beta
    # derived euros stay visible in the sector table too
    der = c.execute("""SELECT SUM(eur_derived) FROM flow_sector
        WHERE period_year=2025 AND sector='S.11'""").fetchone()[0]
    assert der == 100.0


def test_a_supplier_with_no_sector_lands_in_unknown_not_dropped(db):
    """A payee not in the RPO mirror has no ESA sector; its euros go to 'unknown',
    a named gap, and the sink invariant still holds."""
    c, ch, org = db
    # entity 2 (Beta) loses its rpo_entity row -> no sector
    c.execute("DELETE FROM rpo_entity WHERE rpo_id = 2")
    flow.build_m0(c, 2025, ch, org)
    unknown = c.execute("""SELECT SUM(eur) FROM flow_sector
        WHERE period_year=2025 AND sector='unknown'""").fetchone()[0]
    assert unknown == 300.0             # Beta's euros, not lost
    total = c.execute("SELECT SUM(eur) FROM flow_sector WHERE period_year=2025").fetchone()[0]
    assert total == 1000.0              # still adds up


def test_a_cell_added_after_the_sector_collapse_makes_it_raise(db):
    c, ch, org = db
    flow.build_m0(c, 2025, ch, org)
    c.execute("""INSERT INTO flow_cell (period_year, payer_ico, payee_ico,
        payee_entity, eur, n_invoices, provenance, derived_at)
        VALUES (2025, '30000011', '36000002', 2, 5.0, 1, 'observed', now())""")
    with pytest.raises(AssertionError, match="sector collapse lost euros"):
        flow.assert_sector_sink(c, 2025)


def test_m21_macro_bond_reports_coverage_and_gap(db):
    """M2.1: observed §5b total vs macro government purchases (P.2+P.51g). observed
    is the visible SHARE; the residual is the unobserved part."""
    c, ch, org = db
    flow.build_m0(c, 2025, ch, org, macro_purchases=2000.0)   # observed is 1000
    r = c.execute("""SELECT observed, macro_purchases, residual, coverage, status
        FROM flow_macro WHERE period_year=2025""").fetchone()
    assert r[0] == 1000.0 and r[1] == 2000.0
    assert r[2] == 1000.0           # residual = macro - observed
    assert abs(r[3] - 0.5) < 1e-9   # 50% coverage
    assert r[4] == "ok"


def test_m21_observed_exceeding_macro_is_a_violation(db):
    c, ch, org = db
    flow.build_m0(c, 2025, ch, org, macro_purchases=500.0)    # observed 1000 > 500
    status = c.execute("""SELECT status FROM flow_macro
        WHERE period_year=2025""").fetchone()[0]
    assert status == "VIOLATION"


def test_m21_no_macro_series_ships_no_control_not_a_fabricated_total(db):
    c, ch, org = db
    flow.build_m0(c, 2025, ch, org, macro_purchases=None)
    r = c.execute("""SELECT macro_purchases, status FROM flow_macro
        WHERE period_year=2025""").fetchone()
    assert r == (None, "no_control")


def test_row_identity_ships_no_control_when_no_budget_is_loaded(db):
    c, _, org = db
    flow.build_m0(c, 2025, chapter_rows=None, org_rows=org)   # no budget
    statuses = {s for (s,) in c.execute("""SELECT DISTINCT status
        FROM flow_reconciliation WHERE axis='row'""").fetchall()}
    assert statuses == {"no_control"}           # honest partial, not a fabricated total
