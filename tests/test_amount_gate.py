"""Tests for engine/amount_gate.py — deterministic, in-memory, no network."""
from pathlib import Path

import duckdb
import pytest

from engine import amount_gate

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def conn():
    c = duckdb.connect(":memory:")
    # minimal crz_contract — the gate reads only these columns
    c.execute("""CREATE TABLE crz_contract (
        crz_id BIGINT PRIMARY KEY, amount_total DOUBLE, amount_contract DOUBLE)""")
    c.execute((ROOT / "schema" / "crz_quality_v0.sql").read_text(encoding="utf-8"))
    rows = [
        (1, 5e5, 5e5),     # ok — small, fields agree
        (2, 2e9, 2e9),     # review — gray zone (1-10 bn), fields agree
        (3, 5e10, 5e10),   # implausible — > 10 bn
        (4, 5e8, 1e5),     # review — 500M total vs 100k contract (>100x) = field divergence
        (5, None, None),   # skipped — no amount
        (6, 0.0, 0.0),     # skipped — zero amount
    ]
    c.executemany("INSERT INTO crz_contract VALUES (?, ?, ?)", rows)
    return c


def _flag(conn, crz_id):
    r = conn.execute(
        "SELECT flag, reason FROM crz_amount_flag WHERE crz_id=?", [crz_id]).fetchone()
    return r


def test_flags_are_assigned_correctly(conn):
    n = amount_gate.flag_amounts(conn)
    assert n == 4                                   # rows 5 and 6 skipped
    assert _flag(conn, 1) == ("ok", "within_bounds")
    assert _flag(conn, 2) == ("review", "gray_zone_megaproject")
    assert _flag(conn, 3) == ("implausible", "exceeds_single_contract_ceiling")
    assert _flag(conn, 4) == ("review", "field_divergence")
    assert _flag(conn, 5) is None
    assert _flag(conn, 6) is None


def test_idempotent_rebuild(conn):
    amount_gate.flag_amounts(conn)
    first = conn.execute("SELECT COUNT(*) FROM crz_amount_flag").fetchone()[0]
    amount_gate.flag_amounts(conn)                  # no duplicate rows / PK blowup
    second = conn.execute("SELECT COUNT(*) FROM crz_amount_flag").fetchone()[0]
    assert first == second == 4


def test_stats_partition_value(conn):
    amount_gate.flag_amounts(conn)
    s = amount_gate.amount_flag_stats(conn)
    assert s["ok"]["contracts"] == 1
    assert s["review"]["contracts"] == 2
    assert s["implausible"]["contracts"] == 1
    # the single implausible row dominates value — the whole point of the gate
    assert s["implausible"]["value_eur"] == 5e10


def test_thresholds_are_sourced_constants():
    assert amount_gate.IMPLAUSIBLE_ABS == 1e10
    assert amount_gate.REVIEW_ABS == 1e9
