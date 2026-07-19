"""RPVS connector tests — deterministic. Payload SHAPE is a real 2026-07-16 RPVS
record (LITOGRAF partner), but the natural persons are SYNTHETIC: real named
beneficial owners are never committed (GDPR minimization — person-level data stays
out of the public core; see GOVERNANCE.md in the OSS core).
"""
from pathlib import Path

import duckdb
import pytest

from connectors import rpvs

ROOT = Path(__file__).resolve().parents[1]

PVS = {"Id": 1, "Meno": None, "Priezvisko": None, "ObchodneMeno": "LITOGRAF s. r. o.",
       "Ico": "44543832", "FormaOsoby": "PravnickaOsoba",
       "PlatnostOd": "2017-02-01T00:00:00+01:00", "PlatnostDo": "2017-09-25T00:00:00+02:00",
       "Partner": {"Id": 1, "CisloVlozky": 1}}
KUV1 = {"Id": 2, "Meno": "Jan", "Priezvisko": "Vzorak", "JeVerejnyCinitel": True,
        "PlatnostOd": "2017-02-01T00:00:00+01:00", "PlatnostDo": "2017-09-25T00:00:00+02:00",
        "Partner": {"Id": 1, "CisloVlozky": 1},
        "StatnaPrislusnost": {"Id": 210, "Meno": "Slovenská republika", "StatistickyKod": "703"}}
KUV2 = {"Id": 3, "Meno": "Eva", "Priezvisko": "Vzorakova", "JeVerejnyCinitel": True,
        "PlatnostOd": "2017-02-01T00:00:00+01:00", "PlatnostDo": None,
        "Partner": {"Id": 1, "CisloVlozky": 1},
        "StatnaPrislusnost": {"Meno": "Slovenská republika", "StatistickyKod": "703"}}


def _j(d):
    import json
    return json.dumps(d)


def test_parse_pvs_pulls_ico_and_partner():
    r = rpvs.parse_pvs(PVS)
    assert r["ico"] == "44543832"
    assert r["partner_id"] == 1
    assert r["forma_osoby"] == "PravnickaOsoba"


def test_parse_kuv_pulls_coi_and_nationality():
    r = rpvs.parse_kuv(KUV1)
    assert r["je_verejny_cinitel"] is True
    assert r["statna_prislusnost"] == "Slovenská republika"
    assert r["statna_prislusnost_kod"] == "703"
    assert r["partner_id"] == 1


def test_paginator_follows_nextlink():
    p1 = '{"value":[{"Id":1}],"@odata.nextLink":"' + rpvs.BASE + '/X?$skiptoken=1"}'
    p2 = '{"value":[{"Id":2}]}'
    pages = {rpvs.BASE + "/X": p1, rpvs.BASE + "/X?$skiptoken=1": p2}
    got = list(rpvs.iter_pages("/X", lambda u: pages[u]))
    assert [row[0]["Id"] for row in got] == [1, 2]


def test_sync_and_firm_owner_join():
    conn = duckdb.connect(":memory:")
    rpvs.init_schema(conn, ROOT / "schema" / "rpvs_v0.sql")
    bodies = {
        rpvs.BASE + rpvs.PVS_PATH: '{"value":[' + _j(PVS) + ']}',
        rpvs.BASE + rpvs.KUV_PATH: '{"value":[' + _j(KUV1) + ',' + _j(KUV2) + ']}',
    }
    counts = rpvs.sync(conn, fetcher=lambda u: bodies[u], log=None)
    assert counts["pvs"] == 1 and counts["kuv"] == 2
    owners = conn.execute("""
        SELECT k.meno, k.priezvisko, k.je_verejny_cinitel
        FROM rpvs_pvs p JOIN rpvs_kuv k ON k.partner_id = p.partner_id
        WHERE p.ico = '44543832' ORDER BY k.priezvisko""").fetchall()
    assert owners == [("Jan", "Vzorak", True), ("Eva", "Vzorakova", True)]


def test_raw_ledger_persists_verbatim_and_stamps_page_url():
    """F3: every page is saved verbatim to rpvs_raw BEFORE parse, and each parsed
    row's source_url is the exact fetched page (incl. $skiptoken), not the API base."""
    conn = duckdb.connect(":memory:")
    rpvs.init_schema(conn, ROOT / "schema" / "rpvs_v0.sql")
    # PVS spans two pages (nextLink -> $skiptoken); KUV one page.
    pvs_p1_url = rpvs.BASE + rpvs.PVS_PATH
    pvs_p2_url = rpvs.BASE + "/PartneriVerejnehoSektora?$skiptoken=2"
    pvs_p1 = '{"value":[' + _j(PVS) + '],"@odata.nextLink":"' + pvs_p2_url + '"}'
    PVS2 = dict(PVS, Id=9, Ico="99999999", Partner={"Id": 9})
    pvs_p2 = '{"value":[' + _j(PVS2) + ']}'
    kuv_url = rpvs.BASE + rpvs.KUV_PATH
    bodies = {pvs_p1_url: pvs_p1, pvs_p2_url: pvs_p2,
              kuv_url: '{"value":[' + _j(KUV1) + ']}'}

    counts = rpvs.sync(conn, fetcher=lambda u: bodies[u], log=None)
    assert counts["raw_pages"] == 3            # 2 pvs pages + 1 kuv page

    # raw ledger holds all three pages, byte-faithful, with correct metadata
    raw = dict(conn.execute("SELECT page_url, body FROM rpvs_raw").fetchall())
    assert raw[pvs_p1_url] == pvs_p1
    assert raw[pvs_p2_url] == pvs_p2
    assert kuv_url in raw
    meta = conn.execute(
        "SELECT collection, page_no, row_count, next_link FROM rpvs_raw "
        "WHERE page_url = ?", [pvs_p1_url]).fetchone()
    assert meta == ("pvs", 1, 1, pvs_p2_url)

    # source_url per row is the actual page, never the bare API base (the old bug)
    urls = [r[0] for r in conn.execute(
        "SELECT DISTINCT source_url FROM rpvs_pvs").fetchall()]
    assert set(urls) == {pvs_p1_url, pvs_p2_url}
    assert rpvs.BASE not in urls
    row2 = conn.execute(
        "SELECT source_url FROM rpvs_pvs WHERE ico = '99999999'").fetchone()[0]
    assert row2 == pvs_p2_url                  # page-2 row carries the page-2 URL
