"""Eurostat macro connector (via DBnomics) — the M2.1 control.

Injectable fetcher: a test that hits DBnomics is not a test. The load-bearing check
is that a missing/empty series degrades to None so the macro reconciliation ships
no_control, never a fabricated total."""
from connectors import eurostat as es


DOC = '{"series":{"docs":[{"period":["2021","2022","2023"],"value":[5000.0,5500.0,6010.5]}]}}'
EMPTY = '{"series":{"docs":[]}}'


def test_parse_series_converts_mio_eur_to_eur():
    d = es.parse_series(DOC)
    assert d[2023] == 6010.5 * 1_000_000


def test_parse_skips_missing_values():
    doc = '{"series":{"docs":[{"period":["2022","2023"],"value":["NA",6000.0]}]}}'
    d = es.parse_series(doc)
    assert 2022 not in d and d[2023] == 6000.0 * 1_000_000


def test_purchases_sum_p2_and_p51g():
    gov = {"P2": {2023: 5000e6}, "P51G": {2023: 1000e6}}
    assert es.purchases_for_year(gov, 2023) == 6000e6


def test_fetch_returns_none_when_all_series_empty():
    """Both series empty -> None -> caller ships no_control."""
    got = es.fetch_gov_purchases(fetcher=lambda url: EMPTY)
    assert got is None


def test_fetch_is_injectable_and_keys_by_na_item():
    def fake(url):
        return DOC if "P2" in url else EMPTY
    got = es.fetch_gov_purchases(fetcher=fake)
    assert got["P2"][2023] == 6010.5e6 and got["P51G"] == {}


def test_series_url_targets_gov_10a_main_S13():
    u = es.series_url("P51G")
    assert "Eurostat/gov_10a_main" in u and "P51G" in u and "S13" in u
