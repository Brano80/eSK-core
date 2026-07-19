"""registeruz connector tests — fixtures only, NO live calls.

Real payloads pulled live 2026-07-11. They encode the source's split brain:
  * ESET (IFRS filer): vykaz.obsah == {} — numbers only in PDF attachments.
  * Arca (Slovak-GAAP POD filer): structured positional tables, and the
    balance identity Assets-netto == Liabilities-total holds in the raw data.
"""
import json
import sys
from pathlib import Path

import duckdb
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from connectors import registeruz as ruz  # noqa: E402
from connectors import rpo  # noqa: E402

FIX = Path(__file__).parent / "fixtures" / "ruz"
FIX_RPO = Path(__file__).parent / "fixtures" / "rpo"
SCHEMA_RUZ = Path(__file__).resolve().parents[1] / "schema" / "ruz_v0.sql"
SCHEMA_RPO = Path(__file__).resolve().parents[1] / "schema" / "entity_v0.sql"


def fixture_fetcher(url: str) -> str:
    mapping = {
        ruz.units_url(ico="31333532", **{"zmenene-od": "2000-01-01",
                                         "max-zaznamov": 10}):
            "search_ico_31333532.json",
        ruz.units_url(ico="35868856", **{"zmenene-od": "2000-01-01",
                                         "max-zaznamov": 10}):
            "search_ico_35868856.json",
        ruz.unit_url(154048): "unit_154048_eset.json",
        ruz.unit_url(272814): "unit_272814_arca.json",
        ruz.statement_url(6500234): "zavierka_6500234_eset_indiv.json",
        ruz.statement_url(6968954): "zavierka_6968954_arca.json",
        ruz.report_url(9719646): "vykaz_9719646_eset_ifrs_pdf.json",
        ruz.report_url(9793753): "vykaz_9793753_eset_vybrane.json",
        ruz.report_url(9793754): "vykaz_9793754_eset_audit.json",
        ruz.report_url(10269566): "vykaz_10269566_arca_pod.json",
    }
    if url not in mapping:
        raise AssertionError(f"test tried unexpected URL: {url}")
    return (FIX / mapping[url]).read_text(encoding="utf-8")


@pytest.fixture()
def conn():
    c = duckdb.connect(":memory:")
    ruz.init_schema(c, SCHEMA_RUZ)
    return c


# ------------------------------ parsing ----------------------------------- #
def test_parse_unit_carries_both_join_keys():
    u = json.loads((FIX / "unit_154048_eset.json").read_text("utf-8"))
    row = ruz.parse_unit(u)
    assert row["ico"] == "31333532" and row["dic"] == "2020317068"
    assert row["nace"] == "62090" and row["legal_form"] == "112"
    assert len(u["idUctovnychZavierok"]) == 26


def test_statement_consolidation_flag_defaults_to_individual():
    s = json.loads((FIX / "zavierka_6500234_eset_indiv.json").read_text("utf-8"))
    assert ruz.parse_statement(s)["consolidated"] is False   # flag absent
    s2 = json.loads((FIX / "zavierka_6968954_arca.json").read_text("utf-8"))
    assert ruz.parse_statement(s2)["consolidated"] is False


def test_ifrs_filer_has_no_structured_content_only_pdfs():
    r = json.loads((FIX / "vykaz_9719646_eset_ifrs_pdf.json").read_text("utf-8"))
    parsed = ruz.parse_report(r)
    assert parsed["ruz_report"][0]["has_structured"] is False
    assert parsed["ruz_report"][0]["template_id"] == 709
    assert parsed["ruz_report_value"] == []
    (att,) = parsed["ruz_attachment"]
    assert att["mime_type"] == "application/pdf"
    assert att["digest_sha256"].startswith("6c20122f")


def test_pod_filer_positional_values_and_balance_identity():
    r = json.loads((FIX / "vykaz_10269566_arca_pod.json").read_text("utf-8"))
    parsed = ruz.parse_report(r)
    rep = parsed["ruz_report"][0]
    assert rep["has_structured"] is True and rep["template_id"] == 699
    assert rep["title_ico"] == "35868856"        # cross-check field captured
    vals = parsed["ruz_report_value"]
    tables = {v["table_name_sk"] for v in vals}
    assert tables == {"Strana aktív", "Strana pasív", "Výkaz ziskov a strát"}
    # positional fidelity: assets netto (idx0,pos2) == liabilities total (idx1,pos0)
    def cell(t, p):
        return next(v for v in vals if v["table_idx"] == t and v["position"] == p)
    assert cell(0, 2)["value_num"] == cell(1, 0)["value_num"] == 69259123.0
    # empty strings stay raw='' / num=NULL — never zero
    empties = [v for v in vals if v["value_raw"] == ""]
    assert empties and all(v["value_num"] is None for v in empties)


# ------------------------------ load + sync -------------------------------- #
def test_sync_unit_by_ico_full_chain(conn):
    counts = ruz.sync_unit_by_ico(conn, "35868856",
                                  statement_ids=[6968954],
                                  fetcher=fixture_fetcher)
    assert counts == {"units": 1, "statements": 1, "reports": 1}
    n, = conn.execute("SELECT COUNT(*) FROM ruz_report_value").fetchone()
    assert n == 568                                # 3 tables' cells, verbatim
    nn, = conn.execute("SELECT COUNT(*) FROM ruz_report_value "
                       "WHERE value_num IS NOT NULL").fetchone()
    assert 0 < nn < n                              # numbers AND empties present


def test_sync_is_idempotent(conn):
    for _ in range(2):
        ruz.sync_unit_by_ico(conn, "35868856", statement_ids=[6968954],
                             fetcher=fixture_fetcher)
    for t, expect in (("ruz_unit", 1), ("ruz_statement", 1),
                      ("ruz_report", 1), ("ruz_attachment", 2)):
        n, = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()
        assert n == expect, t


def test_every_row_carries_provenance(conn):
    ruz.sync_unit_by_ico(conn, "35868856", statement_ids=[6968954],
                         fetcher=fixture_fetcher)
    for t in ("ruz_unit", "ruz_statement", "ruz_report",
              "ruz_report_value", "ruz_attachment"):
        bad, = conn.execute(
            f"SELECT COUNT(*) FROM {t} WHERE provenance != 'observed' "
            f"OR source != 'registeruz' OR fetched_at IS NULL").fetchone()
        assert bad == 0, t


# ------------------------------ the join ---------------------------------- #
def test_rpo_ruz_ico_join(conn):
    """The first cross-register join of the twin: RPO entity <-> RUZ unit."""
    ruz.init_schema(conn, SCHEMA_RPO)
    eset = json.loads((FIX_RPO / "entity_937053_eset.json").read_text("utf-8"))
    meta = {"url": "fixture", "fetched_at": "2026-07-11T00:00:00+00:00"}
    rpo.load_entity(conn, rpo.parse_entity(eset), meta)
    for ico in ("31333532", "35868856"):
        ruz.sync_unit_by_ico(conn, ico,
                             statement_ids=[6500234 if ico == "31333532"
                                            else 6968954],
                             fetcher=fixture_fetcher)
    rows = conn.execute("""
        SELECT r.ico, r.esa2010_code, u.dic, u.nace
        FROM rpo_entity r JOIN ruz_unit u USING (ico)
    """).fetchall()
    assert rows == [("31333532", "11002", "2020317068", "62090")]
    # legal forms agree across registers for the joined entity
    lf, = conn.execute("""
        SELECT COUNT(*) FROM rpo_entity_legal_form f
        JOIN ruz_unit u ON u.ico = (SELECT ico FROM rpo_entity
                                    WHERE rpo_id = f.rpo_id)
        WHERE f.code = u.legal_form
    """).fetchone()
    assert lf == 1
