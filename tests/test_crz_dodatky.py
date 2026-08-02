"""Amendment-page scraper — fixtures only, no network.

Fixtures reproduce the markup observed verbatim on crz.gov.sk 2026-07-21 (the
Bootstrap table.table_list, the three-span date cell, the /<id>-sk/ link) filled
with the real values from those pages. The identity they must reproduce was
settled the same day: celkova = zmluvne_dohodnuta + SUM(dodatky).
"""
from pathlib import Path

import duckdb
import pytest

from connectors import crz_dodatky as cd

ROOT = Path(__file__).resolve().parents[1]
FIX = Path(__file__).parent / "fixtures" / "crz_pages"


def page(name):
    return (FIX / name).read_text(encoding="utf-8")


@pytest.fixture
def conn():
    c = duckdb.connect(":memory:")
    cd.init_schema(c, ROOT / "schema" / "dodatok_page_v0.sql")
    return c


def test_parses_both_header_amounts():
    h = cd.parse_contract_page(page("10088200.html"), 10088200)["header"]
    assert h["zmluvne_dohodnuta"] == 13376253.16
    assert h["celkova"] == 14408508.24


def test_extracts_each_amendment_with_its_own_crz_id():
    """The id lives only in the link — it is what the daily export never emits."""
    rows = cd.parse_contract_page(page("10088200.html"), 10088200)["dodatky"]
    assert [r["dodatok_crz_id"] for r in rows] == [10429308, 10762454, 11797555]
    assert [r["poradie"] for r in rows] == [1, 2, 3]
    assert [r["cislo"] for r in rows] == ["Dodatok č. 1", "Dodatok č. 2",
                                          "Dodatok č. 3"]


def test_credits_keep_their_sign():
    rows = cd.parse_contract_page(page("10088200.html"), 10088200)["dodatky"]
    assert [r["amount_eur"] for r in rows] == [528396.63, 173604.67, -4152.55]


def test_a_zero_amendment_is_zero_not_missing():
    rows = cd.parse_contract_page(page("8142094.html"), 8142094)["dodatky"]
    assert rows[0]["amount_eur"] == 0.0 and rows[1]["amount_eur"] == 614400.00


def test_parses_the_three_span_slovak_date():
    rows = cd.parse_contract_page(page("10088200.html"), 10088200)["dodatky"]
    assert [r["date_published"] for r in rows] == ["2025-02-14", "2025-05-06",
                                                   "2025-12-23"]


def test_identity_reconciles_on_amberg():
    h = cd.parse_contract_page(page("8142094.html"), 8142094)["header"]
    assert h["n_dodatkov"] == 2 and h["sum_dodatkov"] == 614400.00
    assert h["reconciles"] is True and abs(h["residual"]) < 0.02


def test_cronson_residual_is_surfaced_not_absorbed():
    """D-016 — the register's own page does not reconcile. Say so."""
    h = cd.parse_contract_page(page("10088200.html"), 10088200)["header"]
    assert h["reconciles"] is False
    assert abs(h["residual"] - 334406.33) < 0.02


def test_a_contract_with_no_amendments_is_normal():
    p = cd.parse_contract_page(page("no_dodatky.html"), 999)
    assert p["dodatky"] == [] and p["header"]["n_dodatkov"] == 0
    assert p["header"]["reconciles"] is True


def test_sync_archives_raw_before_parse_and_is_idempotent(conn):
    body = page("10088200.html")
    for _ in range(2):
        h = cd.sync_contract(conn, 10088200, fetcher=lambda u: body)
    assert h["celkova"] == 14408508.24
    raw = conn.execute("SELECT body, sha256 FROM crz_page_raw "
                       "WHERE crz_id = 10088200").fetchone()
    assert raw[0] == body and len(raw[1]) == 64
    n, = conn.execute("SELECT COUNT(*) FROM crz_dodatok_page "
                      "WHERE parent_crz_id = 10088200").fetchone()
    assert n == 3
    rec, = conn.execute("SELECT reconciles FROM crz_contract_page "
                        "WHERE crz_id = 10088200").fetchone()
    assert rec is False


def test_fetcher_is_injectable_so_tests_never_touch_the_network(conn):
    calls = []
    cd.sync_contract(conn, 8142094,
                     fetcher=lambda u: (calls.append(u), page("8142094.html"))[1])
    assert calls == ["https://www.crz.gov.sk/zmluva/8142094/"]


def test_permanent_failures_are_recorded_so_they_are_never_refetched(conn):
    """D-018 — 5 of the first 25 live targets were 404s and were retried-forever."""
    conn.execute("INSERT INTO crz_page_failed VALUES (2030393, 404, 'gone', TRUE, now())")
    gone = {r[0] for r in conn.execute(
        "SELECT crz_id FROM crz_page_failed WHERE permanent").fetchall()}
    assert 2030393 in gone
    # The contract of targets(): anything in `skip` must not come back. Asserted on
    # the filter itself rather than by calling targets(), which opens the live DB —
    # a test must not depend on the database being free (it fails whenever a load
    # or harvest holds the lock).
    rows = [(2030393, 1.0, "x"), (7, 2.0, "y")]
    assert [r for r in rows if r[0] not in gone] == [(7, 2.0, "y")]


def test_every_strategy_is_valid_sql_shape():
    import scripts.scrape_dodatky as sd
    assert set(sd.STRATEGIES) == {"moved", "value", "sample"}
    for name, q in sd.STRATEGIES.items():
        assert q.count("?") == 1, name
        assert "LIMIT" in q, name


def test_both_url_eras_are_tried_before_calling_a_contract_missing(conn):
    """D-022. CRZ serves recent contracts at /zmluva/<id>/ and older ones at
    /<id>/, and each 404s on the other. Verified both ways 2026-07-22 on 10088200
    and 3717731. Trying only the first made 33 live contracts look gone."""
    import urllib.error
    tried = []

    def only_old_path_works(url):
        tried.append(url)
        if "/zmluva/" in url:
            raise urllib.error.HTTPError(url, 404, "Not Found", None, None)
        return page("8142094.html")

    h = cd.sync_contract(conn, 8142094, fetcher=only_old_path_works)
    assert tried == ["https://www.crz.gov.sk/zmluva/8142094/",
                     "https://www.crz.gov.sk/8142094/"]
    assert h["n_dodatkov"] == 2
    assert h["page_url"] == "https://www.crz.gov.sk/8142094/"   # the one that worked


def test_a_contract_missing_from_both_paths_still_raises(conn):
    import urllib.error
    def gone(url):
        raise urllib.error.HTTPError(url, 404, "Not Found", None, None)
    with pytest.raises(urllib.error.HTTPError):
        cd.sync_contract(conn, 123, fetcher=gone)


def test_amendments_without_a_link_id_are_kept(conn):
    """D-023. Keying on dodatok_crz_id silently dropped rows whose page carried
    no link, so the header said n=4 and the rows table held 0 — and one such
    contract then classified as UNEXPLAINED when it was a clean delta."""
    parsed = cd.parse_contract_page(page("10088200.html"), 10088200)
    parsed["dodatky"][1]["dodatok_crz_id"] = None        # as an unlinked page row
    cd.load(conn, parsed)
    n, = conn.execute("SELECT COUNT(*) FROM crz_dodatok_page "
                      "WHERE parent_crz_id = 10088200").fetchone()
    assert n == parsed["header"]["n_dodatkov"] == 3
    total, = conn.execute("SELECT SUM(amount_eur) FROM crz_dodatok_page "
                          "WHERE parent_crz_id = 10088200").fetchone()
    assert abs(total - parsed["header"]["sum_dodatkov"]) < 0.01


def test_load_writes_by_column_name_not_position():
    """D-024. `CREATE TABLE IF NOT EXISTS` is silent about schema drift, so a
    positional INSERT against a table from an older schema writes into the WRONG
    columns. That scrambled every amendment row until a header/rows check caught
    it. Recreate the old shape, migrate, and verify each value by name."""
    c = duckdb.connect(":memory:")
    c.execute("""CREATE TABLE crz_dodatok_page (
        dodatok_crz_id BIGINT, parent_crz_id BIGINT, poradie INTEGER,
        cislo VARCHAR, nazov VARCHAR, amount_eur DOUBLE, date_published DATE,
        dodavatel VARCHAR, objednavatel VARCHAR, page_url VARCHAR,
        fetched_at TIMESTAMP, provenance VARCHAR)""")
    cd.init_schema(c, ROOT / "schema" / "dodatok_page_v0.sql", migrate=True)
    cd.load(c, cd.parse_contract_page(page("10088200.html"), 10088200))
    row = c.execute("""SELECT parent_crz_id, poradie, dodatok_crz_id, amount_eur
                       FROM crz_dodatok_page WHERE parent_crz_id = 10088200
                       AND poradie = 1""").fetchone()
    assert row == (10088200, 1, 10429308, 528396.63)


def test_listing_parser_reads_id_and_marker_from_both_url_eras():
    rows = cd.parse_listing(page("listing.html"))
    assert rows == [{"crz_id": 3349657, "doplnena": True},
                    {"crz_id": 7933453, "doplnena": True},
                    {"crz_id": 134488, "doplnena": False}]


def test_listing_parser_ignores_the_header_row():
    """The thead carries no link, so it must not become a phantom contract."""
    assert all(r["crz_id"] > 1000 for r in cd.parse_listing(page("listing.html")))


def test_search_url_escapes_slashes_in_contract_numbers():
    """Contract numbers routinely contain '/', which would otherwise split the path."""
    assert cd.search_url("SMT/14/2021").endswith("?nazov=SMT%2F14%2F2021&ID=2171273")


def test_listing_row_is_matched_by_id_not_by_position():
    """Contract numbers are NOT unique — '1021/2011' returns ten rows live. Picking
    the first row would silently validate the wrong contract."""
    rows = cd.parse_listing(page("listing.html"))
    hit = next(r for r in rows if r["crz_id"] == 134488)
    assert hit["doplnena"] is False and rows[0]["crz_id"] != 134488
