"""The IČO check digit. A typo detector, explicitly not an authority."""
import duckdb
import pytest

from entity.ico_check import ico_checksum_ok, sql_ico_checksum_ok


@pytest.mark.parametrize("ico", [
    "35914939",   # Železničná spoločnosť Slovensko
    "35914921",   # ZSSK Cargo
    "31364501",   # Železnice SR
    "36631124",   # Slovenská pošta
    "00151742",   # a leading-zero IČO
])
def test_real_icos_pass(ico):
    assert ico_checksum_ok(ico)


@pytest.mark.parametrize("ico", [
    "35914839",   # digits transposed — seen once in CRZ under ZSSK's name
    "35914959",
    "03591493",   # shifted
])
def test_mangled_icos_are_caught(ico):
    assert not ico_checksum_ok(ico)


@pytest.mark.parametrize("bad", [None, "", "3591493", "359149399", "3591493X", "ABCDEFGH"])
def test_non_eight_digit_input_is_false_not_an_exception(bad):
    """The caller normalises first; this must never raise on junk."""
    assert ico_checksum_ok(bad) is False


def test_python_and_sql_twins_agree():
    c = duckdb.connect(":memory:")
    vals = ["35914939", "35914921", "35914839", "03591493", "00151742", "36631124",
            "00000000", "12345678", "1234567", None, "ABCDEFGH", "35914959"]
    c.execute("CREATE TABLE t AS SELECT * FROM (VALUES " +
              ",".join("(?)" for _ in vals) + ") v(x)", vals)
    for raw, sql in c.execute(f"SELECT x, {sql_ico_checksum_ok('x')} FROM t").fetchall():
        assert sql == ico_checksum_ok(raw), f"twin mismatch on {raw!r}"


def test_a_failed_checksum_is_a_signal_not_a_verdict():
    """22 of 34,117 real RPO entities fail it. If this test ever needs changing to
    let code DELETE or REJECT a record on a checksum failure, the change is wrong."""
    assert ico_checksum_ok("00006106") in (True, False)   # documented, not enforced
