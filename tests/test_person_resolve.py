"""Person-resolution v1 tests — deterministic, in-memory. Verifies name+DOB
merging across firms, DOB as disambiguator, and the never-silently-merge rule for
bare names (flagged when DOB-bearing homonyms exist)."""
from pathlib import Path

import duckdb
import pytest

from entity import person_resolve as pr

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def conn():
    c = duckdb.connect(":memory:")
    c.execute("CREATE TABLE rpvs_kuv(kuv_id BIGINT, meno VARCHAR, priezvisko VARCHAR, datum_narodenia VARCHAR)")
    c.execute((ROOT / "schema" / "person_v0.sql").read_text(encoding="utf-8"))
    c.executemany("INSERT INTO rpvs_kuv VALUES (?, ?, ?, ?)", [
        (1, "Ján", "Novák", "1970-01-01T00:00:00+01:00"),   # firm A
        (2, "Ján", "Novák", "1970-01-01T00:00:00+01:00"),   # firm B -> same person as 1
        (3, "Ján", "Novák", None),                            # name-only, homonym w/ DOB exists
        (4, "Ján", "Novák", "1985-05-05T00:00:00+02:00"),   # different person (different DOB)
        (5, "Peter", "Kováč", None),                          # name-only, no DOB homonym
        (6, None, "Bezmena", "1990-01-01T00:00:00+01:00"),   # missing forename -> skipped
    ])
    return c


def _p(conn, sur, fore, dob):
    return conn.execute("""SELECT n_records, confidence, method FROM person_entity
        WHERE surname_norm=? AND forename_norm=? AND dob IS NOT DISTINCT FROM ?""",
        [sur, fore, dob]).fetchone()


def test_same_name_dob_merges_across_firms(conn):
    pr.resolve_persons(conn)
    n, conf, method = _p(conn, "novák", "ján", "1970-01-01")
    assert n == 2                 # kuv 1 + 2 = one person, two edges
    assert conf == 0.85
    assert method == "name_dob"


def test_different_dob_is_a_different_person(conn):
    pr.resolve_persons(conn)
    assert _p(conn, "novák", "ján", "1985-05-05")[2] == "name_dob"
    # three distinct Novák Ján persons: 1970, 1985, and the bare-name one
    n = conn.execute("SELECT COUNT(*) FROM person_entity WHERE surname_norm='novák' AND forename_norm='ján'").fetchone()[0]
    assert n == 3


def test_bare_name_is_flagged_not_merged(conn):
    pr.resolve_persons(conn)
    assert _p(conn, "novák", "ján", None)[2] == "name_only_has_dob_homonym"  # DOB homonyms exist
    assert _p(conn, "kováč", "peter", None)[2] == "name_only"                # no DOB homonym


def test_stats_and_skips(conn):
    s = pr.resolve_persons(conn)
    assert s["persons"] == 4      # 1970, 1985, bare Novák, Kováč (row 6 skipped)
    assert s["edges"] == 5        # kuv 1-5
