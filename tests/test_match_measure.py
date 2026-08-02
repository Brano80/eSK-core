"""The read-only set-based measure must agree with engine.faktura_match.resolve.

Two implementations of the same rule (engine per-row for persistence, SQL set-based
for a fast read-only measurement) will drift unless pinned together. This builds a
tiny DB, classifies each invoice both ways, and asserts 
outcome matches."""
import duckdb

from engine import faktura_match as fm
import scripts.match_faktury as mm


def _db():
    c = duckdb.connect(":memory:")
    c.execute("CREATE TABLE faktura (faktura_uid VARCHAR, objednavatel_ico VARCHAR, "
              "dodavatel_ico VARCHAR, hodnota_eur DOUBLE, datum_uhrady DATE, "
              "objednavatel_nazov VARCHAR)")
    c.execute("CREATE TABLE crz_contract (crz_id BIGINT, party1_ico VARCHAR, "
              "party2_ico VARCHAR, amount_total DOUBLE, date_signed DATE)")
    c.execute("CREATE TABLE crz_amount_flag (crz_id BIGINT, flag VARCHAR)")
    return c


def test_setbased_measure_agrees_with_engine_resolve():
    c = _db()
    c.executemany("INSERT INTO faktura VALUES (?,?,?,?,?,?)", [
        ("A|1", "111", "222", 350.0, "2025-04-24", "Pub A"),   # unique pair
        ("A|2", "111", "333", 500.0, "2025-04-24", "Pub A"),   # tiebreak -> 1
        ("A|3", "111", "444", 100.0, "2025-04-24", "Pub A"),   # no contract
        ("A|4", "111", "555", 100.0, "2025-04-24", "Pub A"),   # ambiguous
        ("A|5", "111", "666", 100.0, None, "Pub A"),           # no payment date
    ])
    contracts = [
        (1, "111", "222", 100000.0, "2024-01-01"),
        (2, "111", "333", 1000000.0, "2024-01-01"),
        (3, "111", "333", 100.0, "2024-01-01"),          # too small
        (4, "333", "111", 1000000.0, "2026-12-31"),      # signed after pay
        (5, "111", "555", 1000000.0, "2024-01-01"),
        (6, "111", "555", 2000000.0, "2024-01-01"),
        (7, "111", "666", 1000000.0, "2024-01-01"),      # unique, no pay date
    ]
    c.executemany("INSERT INTO crz_contract VALUES (?,?,?,?,?)", contracts)
    c.executemany("INSERT INTO crz_amount_flag VALUES (?,?)",
                  [(i, "ok") for i in range(1, 8)])

    mm.measure(c)
    setbased = dict(c.execute("SELECT faktura_uid, method FROM _m").fetchall())

    invoices = c.execute("SELECT faktura_uid, objednavatel_ico, dodavatel_ico, "
                         "hodnota_eur, datum_uhrady FROM faktura").df().to_dict("records")
    for inv in invoices:
        cand = c.execute("""SELECT c.crz_id, c.amount_total, g.flag AS amount_flag,
            c.date_signed FROM crz_contract c
            LEFT JOIN crz_amount_flag g ON g.crz_id = c.crz_id
            WHERE (c.party1_ico=? AND c.party2_ico=?) OR (c.party1_ico=? AND c.party2_ico=?)""",
            [inv["objednavatel_ico"], inv["dodavatel_ico"],
             inv["dodavatel_ico"], inv["objednavatel_ico"]]).df().to_dict("records")
        engine_linked = fm.resolve(inv, cand)["crz_id"] is not None
        sb_linked = setbased[inv["faktura_uid"]].startswith("pair")
        assert engine_linked == sb_linked, (
            f"{inv['faktura_uid']}: engine linked={engine_linked} "
            f"set-based={setbased[inv['faktura_uid']]}")

    # spot-check the exact classes
    assert setbased["A|1"] == "pair_unique"
    assert setbased["A|2"] == "pair_amount_date"
    assert setbased["A|3"] == "none_no_contract"
    assert setbased["A|4"] == "none_ambiguous"
    assert setbased["A|5"] == "pair_unique"      # no pay date, still resolves on pair
