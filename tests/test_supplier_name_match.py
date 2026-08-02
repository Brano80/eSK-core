"""Name-based supplier resolution for feeds that publish no IČO.

Ministerstvo obrany ships ~400k invoices with an empty ICO field. Without this
bridge those rows land in the database and never reach an answer, because the
payment layer aggregates on dodavatel_ico.

Two implementations exist (per-row Python, set-based SQL) and a test pins them
together — the same drift risk as the payment matcher.
"""
import duckdb
import pytest

from engine.supplier_name_match import (resolve_supplier, norm_name,
                                        sql_resolve_invoice_suppliers)


def V(ico, name):
    return {"ico_norm": ico, "name_variant": name, "n": 5, "is_canonical": False}


def test_exact_spelling_scores_higher_than_a_normalised_match():
    a = resolve_supplier("FCC Slovensko, s.r.o.", [V("36000001", "FCC Slovensko, s.r.o.")])
    b = resolve_supplier("FCC SLOVENSKO, S.R.O.", [V("36000001", "FCC Slovensko, s.r.o.")])
    assert a["ico"] == b["ico"] == "36000001"
    assert a["confidence"] > b["confidence"]
    assert a["method"] == "name_exact" and b["method"] == "name_norm"


def test_a_name_used_by_several_entities_is_refused():
    """Picking the most frequent would be a guess dressed as a match."""
    r = resolve_supplier("Progres s.r.o.",
                         [V("11111111", "Progres s.r.o."), V("22222222", "Progres s.r.o.")])
    assert r["ico"] is None and r["confidence"] is None
    assert "2 different" in r["evidence"]


def test_unknown_and_missing_names_are_stated_not_guessed():
    assert resolve_supplier("Neznáma firma", [])["ico"] is None
    assert resolve_supplier(None, [])["method"] == "none"


def test_confidence_is_never_certain():
    r = resolve_supplier("FCC", [V("36000001", "FCC")])
    assert 0 < r["confidence"] < 1.0


def test_normaliser_matches_the_dictionary_builder():
    """A name must key the same way here as when er_name_variant is built."""
    from entity.resolve import norm_name as er_norm
    for s in ("FCC Slovensko, s.r.o.", "ÚRAD  PRÁCE", "Firma s.r.o..", None, "  "):
        assert norm_name(s) == er_norm(s)


def test_sql_and_python_agree_on_the_same_data():
    c = duckdb.connect(":memory:")
    c.execute("""CREATE TABLE faktura (faktura_uid VARCHAR, dodavatel_ico VARCHAR,
                 dodavatel_nazov VARCHAR)""")
    c.execute("""CREATE TABLE er_name_variant (ico_norm VARCHAR, name_variant VARCHAR,
                 name_norm VARCHAR, n INTEGER, is_canonical BOOLEAN,
                 derived_at TIMESTAMP)""")
    c.executemany("INSERT INTO faktura VALUES (?,?,?)", [
        ("u1", None, "FCC Slovensko, s.r.o."),      # exact
        ("u2", None, "FCC SLOVENSKO, S.R.O."),      # normalised
        ("u3", None, "Progres s.r.o."),             # ambiguous
        ("u4", None, "Neznáma firma"),              # unknown
        ("u5", "36000009", "Má IČO, s.r.o."),       # has an IČO -> untouched
    ])
    c.executemany("INSERT INTO er_name_variant VALUES (?,?,?,?,?, now())", [
        ("36000001", "FCC Slovensko, s.r.o.", "fcc slovensko, s.r.o", 9, True),
        ("11111111", "Progres s.r.o.", "progres s.r.o", 3, True),
        ("22222222", "Progres s.r.o.", "progres s.r.o", 2, True),
    ])
    c.execute(sql_resolve_invoice_suppliers())
    got = dict(c.execute("SELECT faktura_uid, COALESCE(ico,'-') FROM _sup").fetchall())

    assert got["u1"] == "36000001" and got["u2"] == "36000001"
    assert got["u3"] == "-"                       # ambiguous -> refused
    assert "u4" not in got                        # no dictionary hit at all
    assert "u5" not in got                        # a published IČO always wins

    methods = dict(c.execute("SELECT faktura_uid, method FROM _sup").fetchall())
    assert methods["u1"] == "name_exact" and methods["u2"] == "name_norm"

    # the SQL outcome must match the per-row resolver
    for uid, name in (("u1", "FCC Slovensko, s.r.o."), ("u2", "FCC SLOVENSKO, S.R.O."),
                      ("u3", "Progres s.r.o.")):
        cands = c.execute("""SELECT ico_norm, name_variant FROM er_name_variant
            WHERE name_norm = (SELECT nullif(rtrim(trim(regexp_replace(
              strip_accents(lower(?)), '\\s+', ' ', 'g')), ' .,'), ''))""",
            [name]).df().to_dict("records")
        py = resolve_supplier(name, cands)
        assert (py["ico"] or "-") == got[uid], f"{uid}: py={py['ico']} sql={got[uid]}"


# --- D-044: telling a typo apart from two real firms -------------------------

import duckdb
from engine.supplier_name_match import sql_resolve_invoice_suppliers, CONF


def _bed(variants):
    """A DB holding one IČO-less invoice and a dictionary of name variants."""
    c = duckdb.connect(":memory:")
    c.execute("""CREATE TABLE faktura (faktura_uid VARCHAR, dodavatel_ico VARCHAR,
        dodavatel_nazov VARCHAR)""")
    c.execute("INSERT INTO faktura VALUES ('u1', NULL, 'Železničná spoločnosť Slovensko, a.s.')")
    c.execute("""CREATE TABLE er_name_variant (ico_norm VARCHAR, name_variant VARCHAR,
        name_norm VARCHAR, n BIGINT, is_canonical BOOLEAN)""")
    c.executemany("INSERT INTO er_name_variant VALUES (?,?,?,?,?)", variants)
    c.execute(sql_resolve_invoice_suppliers())
    return c.execute("SELECT ico, method, confidence FROM _sup").fetchone()


NAME = "Železničná spoločnosť Slovensko, a.s."
NORM = "zeleznicna spolocnost slovensko, a.s"


def test_a_mangled_rival_is_ruled_out_not_voted_down():
    """The live case: the real IČO alongside four digit-manglings seen once each.
    They lose because their check digit fails and the register barely knows them —
    not because they are outnumbered."""
    ico, method, conf = _bed([
        ("35914939", NAME, NORM, 11553, True),
        ("35914839", NAME, NORM, 1, True),      # checksum invalid
        ("03591493", NAME, NORM, 1, True),      # checksum invalid
    ])
    assert ico == "35914939"
    assert method == "name_rivals_ruled_out"
    assert conf == CONF["name_rivals_ruled_out"] < CONF["name_norm"]


def test_two_credible_firms_with_one_name_stay_refused():
    """Both check out and both are well known: that is real ambiguity, and no
    amount of frequency difference may resolve it."""
    ico, method, _ = _bed([
        ("35914939", NAME, NORM, 11553, True),
        ("35914921", NAME, NORM, 40, True),     # ZSSK Cargo: valid checksum, known
    ])
    assert ico is None and method == "none"


def test_a_lone_candidate_with_a_bad_check_digit_is_linked_but_flagged():
    """A failed checksum is a signal, not a conclusion — 22 real RPO entities fail it.
    So the link stands, at a confidence that says the identifier is suspect."""
    ico, method, conf = _bed([("35914839", NAME, NORM, 12, True)])
    assert ico == "35914839"
    assert method == "name_ico_unchecked"
    assert conf == CONF["name_ico_unchecked"] < CONF["name_norm"]


def test_a_rival_seen_three_times_is_still_credible_enough_to_block():
    """The floor is deliberately low. Ruling out a rival is a claim about evidence,
    so the bar to KEEP a rival must be easy to clear."""
    ico, method, _ = _bed([
        ("35914939", NAME, NORM, 11553, True),
        ("35914921", NAME, NORM, 3, True),
        ("35914921", "ZSSK Cargo", "zssk cargo", 7, True),   # all_n = 10
    ])
    assert ico is None and method == "none"


def test_link_insert_names_its_columns():
    """D-024, third occurrence (D-046). ALTER TABLE appends a column at the END, so
    the table an older run built has a different column ORDER than the SELECT that
    feeds it. Positional INSERT then writes a boolean into a timestamp. Any INSERT
    that feeds a derived table must list its columns."""
    import pathlib
    import re
    root = pathlib.Path(__file__).resolve().parents[1]
    offenders = []
    # Repo-wide, not just this script. The first fix (D-024) covered connectors
    # only, which is why it came back in scripts/ — and widening the check found 9
    # more in the engine's spine (er_entity, er_edge, crz_dodatok). D-046 then found
    # the check ITSELF was blind to `INSERT INTO t WITH cte SELECT`: the CTE sits
    # between the table name and SELECT, so the old regex skipped two positional
    # INSERTs (entity_state_dependence, er_name_variant). The `(?:WITH .*?)?` with
    # DOTALL now spans it. A narrow check is how a defect returns.
    files = [f for d in ("scripts", "connectors", "engine", "entity", "query",
                         "dashboard") for f in (root / d).rglob("*.py")]
    # table name NOT followed by '(' ... optionally a WITH-block ... then SELECT/VALUES
    rx = re.compile(r"INSERT\s+INTO\s+(\w+)\s+(?!\()(?:WITH\b.*?\s)?(SELECT|VALUES)\b",
                    re.IGNORECASE | re.DOTALL)
    for f in files:
        src = f.read_text(encoding="utf-8")
        for m in rx.finditer(src):
            # a named INSERT has '(' before SELECT/VALUES; guard against DOTALL
            # greedily jumping a named INSERT to a later bare one by rejecting a
            # match whose span contains an opening paren before the keyword
            head = src[m.start():m.start(2)]
            if "(" in head:
                continue
            offenders.append(f"{f.name}: INSERT INTO {m.group(1)} without a column list")
    assert not offenders, "\n".join(offenders)


def test_the_insert_check_actually_catches_a_with_prefixed_insert(tmp_path):
    """D-046 negative test: the check must fail on `INSERT INTO t WITH q SELECT`,
    the exact shape that slipped past it. Without this, the widening is unverified."""
    import re
    rx = re.compile(r"INSERT\s+INTO\s+(\w+)\s+(?!\()(?:WITH\b.*?\s)?(SELECT|VALUES)\b",
                    re.IGNORECASE | re.DOTALL)
    bad = "conn.execute('INSERT INTO t WITH q AS (SELECT 1) SELECT * FROM q')"
    good = "conn.execute('INSERT INTO t (a, b) WITH q AS (SELECT 1) SELECT * FROM q')"
    assert rx.search(bad), "must flag a WITH-prefixed positional INSERT"
    m = rx.search(good)
    assert (m is None) or ("(" in good[m.start():m.start(2)]), "must accept a named INSERT"
