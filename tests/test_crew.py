"""Crew tests — deterministic planner routing (SK/EN) + end-to-end over fixtures.
Synthetic persons only. Confirms: no-model path works, model path is used then
falls back, and reports draw no conclusions."""
from pathlib import Path

import duckdb
import pytest

from query import crew

ROOT = Path(__file__).resolve().parents[1]
SCHEMAS = ["er_v0.sql", "crz_v0.sql", "crz_quality_v0.sql",
           "ruz_quality_v0.sql", "rpvs_v0.sql"]


@pytest.fixture
def conn():
    c = duckdb.connect(":memory:")
    for f in SCHEMAS:
        c.execute((ROOT / "schema" / f).read_text(encoding="utf-8"))
    c.execute("CREATE TABLE rpo_entity (rpo_id BIGINT, esa2010_code VARCHAR)")
    c.execute("INSERT INTO rpo_entity VALUES (1001,'11002')")
    c.execute("INSERT INTO er_entity VALUES "
              "(1001,'ACME s.r.o.','00011122',NULL,'x',now())")
    c.execute("INSERT INTO entity_state_dependence VALUES "
              "(1001,'ACME s.r.o.',3,4000000,10000000,50000000,2.5,'ranked',now(),'derived')")
    c.execute("INSERT INTO er_edge VALUES "
              "(1001,'crz_party2',9001,'ico_exact',0.95,'',now()),"
              "(1001,'crz_party2',9002,'ico_exact',0.95,'',now())")
    c.execute("INSERT INTO crz_contract (crz_id, subject, party2_ico, date_signed, "
              "amount_total) VALUES "
              "(9001,'IT services','00011122',DATE '2022-05-01',8000000),"
              "(9002,'gardening','00011122',DATE '2019-03-01',230000000000)")
    c.execute("INSERT INTO crz_amount_flag VALUES "
              "(9001,8000000,'ok','within_bounds',now(),'derived'),"
              "(9002,230000000000,'implausible','exceeds_single_contract_ceiling',now(),'derived')")
    c.execute("INSERT INTO rpvs_pvs (pvs_id, partner_id, ico, platnost_do) "
              "VALUES (1,77,'00011122',NULL)")
    c.execute("INSERT INTO rpvs_kuv (kuv_id, partner_id, meno, priezvisko, "
              "datum_narodenia, je_verejny_cinitel, statna_prislusnost, platnost_do) "
              "VALUES (2,77,'Jan','Synteticky','1970-01-01',TRUE,"
              "'Slovenská republika',NULL)")
    return c


@pytest.mark.parametrize("q,tool", [
    ("kto vlastní 00011122", "owner_chain"),
    ("who owns ACME", "owner_chain"),
    ("konflikt záujmov medzi dodávateľmi", "owner_public_role"),
    ("foreign owners of state suppliers", "foreign_owners"),
    ("najviac zákaziek od štátu", "state_dependence"),
    ("intenzita závislosti na štáte", "state_dependence"),
    ("data quality a pokrytie", "data_quality"),
    ("zmluvy ACME", "contract_evidence"),
    ("ACME s.r.o.", "entity_profile"),
    ("00011122", "entity_profile"),
    ("top state-contract intensity", "state_dependence"),
    ("who are the most state-dependent suppliers", "state_dependence"),
])
def test_planner_routes_sk_and_en(q, tool):
    assert crew.plan(q).tool == tool


def test_run_crew_entity_profile(conn):
    r = crew.run_crew("ACME", conn=conn)
    assert r.tool == "entity_profile" and r.gate_ok
    assert "ACME" in r.report and "intensity" in r.report


def test_run_crew_owner_chain_firm_direction(conn):
    r = crew.run_crew("kto vlastní 00011122", conn=conn)
    assert r.tool == "owner_chain"
    assert "owners of" in r.report and "Jan Synteticky" in r.report


def test_run_crew_contract_evidence_resolves_name(conn):
    r = crew.run_crew("zmluvy ACME", conn=conn)
    assert r.tool == "contract_evidence" and r.gate_ok
    assert "trusted contracts" in r.report and "excluded" in r.report


def test_llm_reporter_used_then_falls_back(conn):
    prose = crew.make_llm_reporter(lambda p: "MODEL PROSE")
    assert crew.run_crew("ACME", conn=conn, reporter=prose).report == "MODEL PROSE"
    fallback = crew.make_llm_reporter(lambda p: None)     # model down
    rep = crew.run_crew("ACME", conn=conn, reporter=fallback).report
    assert rep.startswith("eSK —")                        # deterministic template


def test_report_draws_no_conclusions(conn):
    r = crew.run_crew("konflikt záujmov", conn=conn)
    assert "review items with evidence" in r.report
    for banned in ("guilty", "corrupt", "wrongdoing", "verdict", "accus"):
        assert banned not in r.report.lower()


def test_data_quality_report(conn):
    r = crew.run_crew("data quality", conn=conn)
    assert r.tool == "data_quality"
    assert "coverage" in r.report.lower() and "entities" in r.report.lower()
