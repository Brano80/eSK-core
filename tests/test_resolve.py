"""Placeholder-IČO quarantine (D-030) + Python/SQL twin equivalence.

'0' and '00000000' both zero-pad to '00000000' under the old rule, welding every
party that carried a junk IČO into one fake shared entity — 5,750 names on
00000000 alone, measured 2026-07-22. The two normalisers (Python for scripts, SQL
for the set-based resolver) must agree exactly, or a row resolves one way in a
test and another in production (lesson 2026-07-13)."""
import duckdb
import pytest

from entity.resolve import norm_ico, _SQL_ICO


@pytest.mark.parametrize("raw,expected", [
    ("0", None), ("00", None), ("00000000", None), ("000000000", None),
    ("-", None), (".", None), ("/", None), ("--", None), ("", None), ("   ", None),
    ("00151866", "00151866"),      # real IČO with leading zeros — preserved
    ("36065340", "36065340"),
    ("1234", "00001234"),          # short numeric — still zero-padded
    # D-042: a foreign VAT id is NOT an IČO. Letting it through made it a join key
    # in the IČO space. Measured cost of quarantining it: 70 distinct tokens, 106
    # mentions, and ZERO entities were keyed on one — so nothing real is lost.
    ("SK12345678", None),
    ("IČO:37813277", "37813277"),   # the label left in the field
    (".36038351", "36038351"),      # stray edge punctuation
    ("037813501", "37813501"),      # 9 digits, leading zero: the Excel text artifact
    ("620707/7", None),             # birth number — padding would FABRICATE an IČO
    ("29.6.1957", None),            # a date
    ("306-1815", None),             # a document number
    ("3668997O", None),             # letter O where a zero belongs
    ("viďdolu", None),              # 'see below'
    ("FOnepodnikateľ", None),       # a class of party, not an entity
    ("972417831", None),            # 9+ digits, no leading zero: foreign/concatenated
    ("34 000\xa0666", "34000666"),  # non-breaking space inside the number
    ("\u200b5621354", "05621354"),  # zero-width space
])
def test_placeholder_keys_are_quarantined_real_icos_kept(raw, expected):
    assert norm_ico(raw) == expected


def test_zero_and_explicit_placeholder_no_longer_collide():
    """The specific false-merge: both used to become '00000000'."""
    assert norm_ico("0") is None and norm_ico("00000000") is None


def test_python_and_sql_twins_agree_on_placeholders():
    c = duckdb.connect(":memory:")
    for raw in ("0", "00000000", "-", ".", "", "36065340", "00151866", "SK9",
                "IČO:37813277", ".36038351", "037813501", "620707/7", "3668997O",
                "34 000\xa0666", "\u200b5621354", "\u034f37813129", "FO"):
        sql = c.execute(
            f"SELECT (SELECT {_SQL_ICO} FROM "
            f"(SELECT trim(replace(coalesce(?, ''),' ','')) AS x))", [raw]).fetchone()[0]
        assert sql == norm_ico(raw), f"twin mismatch on {raw!r}: sql={sql} py={norm_ico(raw)}"


def test_no_adhoc_ico_normalisation_outside_the_canonical_helper():
    """D-047: normalising an IČO ad-hoc IS the bug (D-030, D-042, D-043 were all
    this). Outside entity/resolve.py and entity/ico_check.py, no module may build
    an IČO key with its own lpad(regexp_replace(...)) or zfill(8) — it must call
    sql_norm_ico / norm_ico, so every layer keys the same way er_entity does."""
    import pathlib
    import re
    root = pathlib.Path(__file__).resolve().parents[1]
    allowed = {root / "entity" / "resolve.py", root / "entity" / "ico_check.py"}
    offenders = _adhoc_ico_offenders(root, allowed)
    assert not offenders, (
        "ad-hoc IČO normalisation — route through sql_norm_ico/norm_ico:\n"
        + "\n".join(sorted(set(offenders))))


def _adhoc_ico_offenders(root, allowed):
    import re
    lpad_ico = re.compile(r"lpad\(\s*regexp_replace\([^)]*ico", re.IGNORECASE)
    offenders = []
    for d in ("connectors", "engine", "entity", "query", "dashboard", "scripts"):
        for f in (root / d).rglob("*.py"):
            if f in allowed or f.name.startswith("test_"):
                continue
            src = f.read_text(encoding="utf-8")
            if lpad_ico.search(src):
                offenders.append(f"{f.name}: lpad(regexp_replace(...ico...))")
            if ".zfill(8)" in src and "ico" in src.lower():
                offenders.append(f"{f.name}: .zfill(8) on an IČO")
    return offenders


def test_the_adhoc_ico_check_actually_catches_a_violation(tmp_path):
    """A check that only ever passes proves nothing (the D-046 lesson). Plant both
    shapes and confirm each is flagged."""
    (tmp_path / "engine").mkdir()
    (tmp_path / "engine" / "bad1.py").write_text(
        "sql = \"lpad(regexp_replace(ico,'[^0-9]','','g'),8,'0')\"\n", encoding="utf-8")
    (tmp_path / "engine" / "bad2.py").write_text(
        "key = str(ico).zfill(8)\n", encoding="utf-8")
    found = _adhoc_ico_offenders(tmp_path, set())
    assert any("bad1.py" in x for x in found)
    assert any("bad2.py" in x for x in found)


def test_no_frozen_sql_norm_ico_copies_outside_the_helper(tmp_path):
    """D-053: a build step that evaluates sql_norm_ico() at edit time bakes its
    expansion in as a literal — a frozen copy that drifts if the helper changes.
    The tell is the expansion's own text ('strip_accents(' with the \\p{Z} class)
    appearing anywhere but entity/resolve.py."""
    import pathlib as _p
    root = _p.Path(__file__).resolve().parents[1]
    allowed = {root / "entity" / "resolve.py"}
    offenders = _frozen_norm_offenders(root, allowed)
    assert not offenders, ("frozen sql_norm_ico copies — call the helper at runtime:\n"
                           + "\n".join(sorted(offenders)))


def _frozen_norm_offenders(root, allowed):
    offenders = []
    for d in ("connectors", "engine", "entity", "query", "dashboard", "scripts"):
        for f in (root / d).rglob("*.py"):
            if f in allowed or f.name.startswith("test_"):
                continue
            src = f.read_text(encoding="utf-8")
            if "p{Z}" in src and "strip_accents(" in src:
                offenders.append(f.name)
    return offenders


def test_the_frozen_copy_check_actually_catches_one(tmp_path):
    (tmp_path / "engine").mkdir()
    (tmp_path / "engine" / "bad.py").write_text(
        "sql = \"regexp_replace(strip_accents(x), '[\\\\s\\\\p{Z}]', '', 'g')\"\n",
        encoding="utf-8")
    assert any("bad.py" in o for o in _frozen_norm_offenders(tmp_path, set()))
