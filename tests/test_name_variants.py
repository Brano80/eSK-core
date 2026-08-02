"""Name-variant dictionary (clean-data Tier 1 #4).

Keeps every distinct spelling per real IČO instead of discarding all but the
modal one. Two things must hold: placeholder IČOs (D-030) never collect variants,
and the modal spelling is marked canonical."""
from pathlib import Path

import duckdb
import pytest

from entity import resolve as er

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def conn():
    c = duckdb.connect(":memory:")
    c.execute("""CREATE TABLE crz_contract (
        crz_id BIGINT, party1_ico VARCHAR, party1_name VARCHAR,
        party2_ico VARCHAR, party2_name VARCHAR)""")
    rows = [
        (1, "36065340", "Firma s.r.o.",   "111", "Dodávateľ A"),
        (2, "36065340", "Firma s.r.o.",   "111", "Dodávateľ A"),
        (3, "36065340", "FIRMA s. r. o.", "111", "Dodávateľ A"),
        (4, "36065340", "Firma",          "111", "Dodávateľ A"),
        (5, "00000000", "Neznáma osoba",  "0",   "Iná osoba"),
        (6, "-",        "Pomlčka s.r.o.", ".",   "Bodka a.s."),
    ]
    c.executemany("INSERT INTO crz_contract VALUES (?,?,?,?,?)", rows)
    c.execute((ROOT / "schema" / "er_v0.sql").read_text(encoding="utf-8"))
    return c


def test_every_spelling_is_kept_with_its_frequency(conn):
    er.build_name_variants(conn)
    got = dict(conn.execute("""SELECT name_variant, n FROM er_name_variant
                               WHERE ico_norm = '36065340'""").fetchall())
    assert got == {"Firma s.r.o.": 2, "FIRMA s. r. o.": 1, "Firma": 1}


def test_the_modal_spelling_is_marked_canonical(conn):
    er.build_name_variants(conn)
    canon = conn.execute("""SELECT name_variant FROM er_name_variant
        WHERE ico_norm = '36065340' AND is_canonical""").fetchone()
    assert canon[0] == "Firma s.r.o."
    one = conn.execute("""SELECT COUNT(*) FROM er_name_variant
        WHERE ico_norm='00000111' AND is_canonical  -- '111' zero-pads""").fetchone()[0]
    assert one == 1


def test_placeholder_icos_collect_no_variants(conn):
    er.build_name_variants(conn)
    for k in ("00000000", "0", "-", "."):
        n = conn.execute("SELECT COUNT(*) FROM er_name_variant WHERE ico_norm=?",
                         [k]).fetchone()[0]
        assert n == 0, f"placeholder {k!r} must not collect variants"


def test_name_norm_is_the_deaccented_match_key(conn):
    er.build_name_variants(conn)
    nn = conn.execute("""SELECT DISTINCT name_norm FROM er_name_variant
        WHERE name_variant = 'FIRMA s. r. o.'""").fetchone()[0]
    assert nn == "firma s. r. o"          # trailing dot stripped by norm_name


def test_rebuild_is_idempotent(conn):
    a = er.build_name_variants(conn)
    b = er.build_name_variants(conn)
    assert a == b
