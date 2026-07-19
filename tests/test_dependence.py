"""Integration test for engine/dependence.compute_dependence (temporally aligned).
Deterministic, in-memory, no network. Exercises ESA2010 role inference, the
trusted-amount filter, per-year revenue via ruz_revenue_map, period-aligned
recent_state, dep_recent, and bucket classification (incl. the dormant 'flag')."""
from pathlib import Path

import duckdb
import pytest

from engine import dependence

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def conn():
    c = duckdb.connect(":memory:")
    c.execute("CREATE TABLE crz_contract(crz_id BIGINT, amount_total DOUBLE, date_signed DATE)")
    c.execute("CREATE TABLE crz_amount_flag(crz_id BIGINT, flag VARCHAR)")
    c.execute("CREATE TABLE er_edge(entity_id BIGINT, source_table VARCHAR, source_id BIGINT)")
    c.execute("CREATE TABLE rpo_entity(rpo_id BIGINT, esa2010_code VARCHAR)")
    c.execute("CREATE TABLE er_entity(entity_id BIGINT, canonical_name VARCHAR)")
    c.execute("CREATE TABLE ruz_statement(ruz_statement_id BIGINT, ruz_unit_id BIGINT, period_to VARCHAR)")
    c.execute("CREATE TABLE ruz_report(ruz_report_id BIGINT, ruz_statement_id BIGINT, template_id INTEGER)")
    c.execute("CREATE TABLE ruz_report_value(ruz_report_id BIGINT, table_idx INTEGER, position INTEGER, value_num DOUBLE)")
    c.execute((ROOT / "schema" / "ruz_quality_v0.sql").read_text(encoding="utf-8"))

    # 1 = state body (S.13); 100 = BigDep (recently dependent); 200 = Dormant (Bellafino-like)
    c.executemany("INSERT INTO rpo_entity VALUES (?, ?)",
                  [(1, "13110"), (100, "11002"), (200, "11002")])
    c.executemany("INSERT INTO er_entity VALUES (?, ?)",
                  [(1, "Štát"), (100, "BigDep a.s."), (200, "Dormant s.r.o.")])
    # BigDep: 4M signed 2023 + 6M signed 2024 (both in its revenue years);
    # Dormant: 50M signed 2017 (NOT in its revenue year 2024)
    c.executemany("INSERT INTO crz_contract VALUES (?, ?, ?)",
                  [(1, 4e6, "2023-06-01"), (2, 6e6, "2024-06-01"), (3, 50e6, "2017-06-01")])
    c.executemany("INSERT INTO crz_amount_flag VALUES (?, ?)", [(1, "ok"), (2, "ok"), (3, "ok")])
    c.executemany("INSERT INTO er_edge VALUES (?, ?, ?)", [
        (1, "crz_party1", 1), (100, "crz_party2", 1),
        (1, "crz_party1", 2), (100, "crz_party2", 2),
        (1, "crz_party1", 3), (200, "crz_party2", 3),
        (100, "ruz_unit", 100), (200, "ruz_unit", 200)])
    # BigDep: turnover 10M in 2023 and 2024; Dormant: 1k in 2024. template 699 -> cell (2,0)
    c.executemany("INSERT INTO ruz_statement VALUES (?, ?, ?)",
                  [(1000, 100, "2023-12"), (1001, 100, "2024-12"), (2000, 200, "2024-12")])
    c.executemany("INSERT INTO ruz_report VALUES (?, ?, ?)",
                  [(1, 1000, 699), (2, 1001, 699), (3, 2000, 699)])
    c.executemany("INSERT INTO ruz_report_value VALUES (?, ?, ?, ?)",
                  [(1, 2, 0, 10e6), (2, 2, 0, 10e6), (3, 2, 0, 1000.0)])
    c.execute("INSERT INTO ruz_revenue_map VALUES (699, 2, 0, now(), 'derived')")
    return c


def _row(conn, eid):
    return conn.execute("""SELECT rev_years, recent_revenue, recent_state, lifetime_state,
        dep_recent, bucket FROM entity_state_dependence WHERE entity_id=?""", [eid]).fetchone()


def test_bigdep_ranked_temporally_aligned(conn):
    dependence.compute_dependence(conn, revenue_floor=1e6, flag_min=1e6)
    yrs, rev, rs, lt, dep, bucket = _row(conn, 100)
    assert yrs == 2
    assert rev == 20e6            # 10M (2023) + 10M (2024)
    assert rs == 10e6             # 4M (2023) + 6M (2024), both aligned years
    assert lt == 10e6
    assert round(dep, 3) == 0.5   # 10M / 20M
    assert bucket == "ranked"


def test_dormant_drops_out_and_is_flagged(conn):
    dependence.compute_dependence(conn, revenue_floor=1e6, flag_min=1e6)
    yrs, rev, rs, lt, dep, bucket = _row(conn, 200)
    assert rev == 1000.0
    assert rs == 0.0              # 2017 contract NOT in revenue year 2024 -> aligned share 0
    assert lt == 50e6            # lifetime still shows the history
    assert dep == 0.0
    assert bucket == "flag"       # low recent turnover + big lifetime -> review


def test_buckets_stat(conn):
    stats = dependence.compute_dependence(conn, revenue_floor=1e6, flag_min=1e6)
    assert stats.get("ranked") == 1
    assert stats.get("flag") == 1
