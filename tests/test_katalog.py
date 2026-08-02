"""National catalogue discovery — fixtures only, no network.

The fixture reproduces the real SPARQL-results JSON shape returned by
data.slovensko.sk/api/sparql (verified in a browser 2026-07-24), including the
EU file-type URIs the portal uses for formats.
"""
from pathlib import Path

import pytest

from connectors import katalog

FIX = (Path(__file__).parent / "fixtures" / "katalog" / "sparql_faktury.json"
       ).read_text(encoding="utf-8")


def fetch(_url):
    return FIX


def test_query_flattens_sparql_bindings():
    rows = katalog.query("SELECT * WHERE {}", fetcher=fetch)
    assert len(rows) == 6
    assert rows[0]["pub"] == "Ministerstvo dopravy SR"
    assert rows[0]["url"].endswith(".json")


def test_publisher_filter_is_injected_into_the_query():
    seen = {}

    def spy(url):
        seen["url"] = url
        return FIX

    katalog.datasets(publisher_like="dopravy", fetcher=spy)
    assert "dopravy" in seen["url"].lower()
    assert "fakt" in seen["url"].lower()


def test_csv_is_chosen_over_json_for_the_same_dataset():
    """Not cosmetic: the JSON distribution is capped at 500 records (D-033), so
    this choice decides whether the data is complete."""
    best = katalog.best_distributions(katalog.query("q", fetcher=fetch))
    md = [r for r in best if r["title"] == "Faktúry 2025"]
    assert len(md) == 1 and md[0]["url"].endswith(".csv")


def test_one_distribution_per_dataset():
    best = katalog.best_distributions(katalog.query("q", fetcher=fetch))
    titles = [r["title"] for r in best]
    assert len(titles) == len(set(titles)) == 5


def test_coverage_separates_not_published_from_cannot_read_yet():
    """A gap must be attributable: 'nobody published it' and 'we cannot read it'
    are different statements and the twin must not blur them."""
    rows = katalog.query("q", fetcher=fetch)
    cov = katalog.coverage(rows, held_urls=["https://x.sk/md/faktury-2024.csv"])
    assert cov["datasets_published"] == 5
    assert cov["publishers"] == 4
    assert cov["held"] == 1 and cov["held_pct"] == 20.0
    assert cov["readable_now"] == 3            # 2 CSV + 1 XML
    assert cov["needs_new_reader_count"] == 2  # PDF + XLSX
    assert set(cov["needs_new_reader"]) == {"PDF", "XLSX"}


def test_eu_file_type_uris_are_reduced_to_a_bare_format():
    rows = katalog.query("q", fetcher=fetch)
    assert katalog._fmt(rows[0]) == "JSON"     # from the full EU authority URI
    assert katalog._fmt(rows[2]) == "CSV"      # already bare


def test_catalogue_load_skips_unreadable_and_keeps_going_after_a_failure(monkeypatch):
    """One unparseable year must not cost the other nine, and a PDF must be
    reported as skipped rather than attempted."""
    import scripts.sync_faktury as sf

    monkeypatch.setattr(katalog, "datasets", lambda **kw: katalog.query("q", fetcher=fetch))

    attempted, loaded = [], {"n": 0}

    def fake_sync(conn, url, publisher="", publisher_ico=None, fetcher=None):
        attempted.append(url)
        if url.endswith(".xml"):
            raise ValueError("boom")        # one bad dataset
        loaded["n"] += 1
        return 5

    class _C:
        def execute(self, *a, **k):
            class R:
                def fetchone(self_inner): return (10, 100.0)
            return R()
    monkeypatch.setattr(sf.faktury, "sync_dataset", fake_sync)
    monkeypatch.setattr(sf.faktury, "init_schema", lambda *a, **k: None)
    monkeypatch.setattr(sf.duckdb, "connect", lambda *a, **k: _C())

    sf.from_catalogue("x")

    # PDF and XLSX are never fetched; the XML failure did not stop the CSVs
    assert not any(u.endswith((".pdf", ".xlsx")) for u in attempted)
    assert loaded["n"] == 2                  # both CSVs loaded despite the XML error
