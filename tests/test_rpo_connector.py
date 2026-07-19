"""RPO connector tests — fixtures only, NO live calls (project rule).

Fixtures are real payloads pulled live 2026-07-11 (abridged where noted in the
license field). They encode the register's actual quirks on purpose:
  * IČO 00151653 -> 3 RPO records (bank + 2 terminated branches)
  * ESET deposits contain a stale duplicate row (Paško twice) — staging must
    keep it; SUM(deposits) == equity must NOT be assumed.
"""
import json
import sys
from pathlib import Path

import duckdb
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from connectors import rpo  # noqa: E402

FIX = Path(__file__).parent / "fixtures" / "rpo"
SCHEMA = Path(__file__).resolve().parents[1] / "schema" / "entity_v0.sql"


def fixture_fetcher(url: str) -> str:
    """Offline fetcher: serve cached fixtures by URL, fail on anything else."""
    mapping = {
        rpo.entity_url(937053, show_historical=True): "entity_937053_eset.json",
        rpo.entity_url(937053, show_historical=False): "entity_937053_eset.json",
        rpo.search_url(identifier="00151653"): "search_00151653_slsp.json",
        rpo.search_url(identifier="00151742"): "search_00151742_mfsr.json",
        rpo.search_url(identifier="35868856"): "search_35868856_arca.json",
        rpo.search_url(identifier="31817823"): "search_31817823_tis.json",
    }
    if url not in mapping:
        raise AssertionError(f"test tried unexpected URL: {url}")
    return (FIX / mapping[url]).read_text(encoding="utf-8")


@pytest.fixture()
def conn():
    c = duckdb.connect(":memory:")
    rpo.init_schema(c, SCHEMA)
    return c


def load_eset(conn):
    payload, meta = rpo.get_entity(937053, fetcher=fixture_fetcher)
    rpo.load_entity(conn, rpo.parse_entity(payload), meta)
    return payload


# ------------------------------ parsing ---------------------------------- #
def test_parse_entity_core_fields():
    payload = json.loads((FIX / "entity_937053_eset.json").read_text("utf-8"))
    parsed = rpo.parse_entity(payload)
    e = parsed["rpo_entity"][0]
    assert e["rpo_id"] == 937053
    assert e["ico"] == "31333532"
    assert e["esa2010_code"] == "11002"          # micro↔macro bridge, from source
    assert e["main_activity_nace"] == "6290"
    assert e["source_register_code"] == "1"      # Obchodný register
    assert e["termination"] is None


def test_parse_roles_split_statutory_vs_stakeholder():
    payload = json.loads((FIX / "entity_937053_eset.json").read_text("utf-8"))
    roles = rpo.parse_entity(payload)["rpo_role"]
    stat = [r for r in roles if r["role_class"] == "statutory"]
    stak = [r for r in roles if r["role_class"] == "stakeholder"]
    assert len(stat) == 3 and len(stak) == 3
    assert {r["person_family"] for r in stat} == {"Trnka", "Paško", "Marko"}
    assert all(r["rpo_id"] == 937053 for r in roles)


def test_parse_keeps_register_quirks_verbatim():
    """Stale duplicate deposit rows are OBSERVED data — must survive parsing."""
    payload = json.loads((FIX / "entity_937053_eset.json").read_text("utf-8"))
    deposits = rpo.parse_entity(payload)["rpo_deposit"]
    pasko = [d for d in deposits if d["person_formatted"] == "Ing. Peter Paško"]
    assert len(pasko) == 2                        # duplicate kept, not cleaned
    equity = rpo.parse_entity(payload)["rpo_equity"]
    assert sum(d["amount"] for d in deposits) != equity[0]["value_paid"]


def test_parse_lineage_gives_resolution_edges():
    payload = json.loads((FIX / "entity_937053_eset.json").read_text("utf-8"))
    lin = rpo.parse_entity(payload)["rpo_lineage"]
    assert {(l["relation"], l["other_ico"]) for l in lin} == {
        ("predecessor", "35889691"), ("predecessor", "46498940")}


# ------------------------------ IČO non-uniqueness ------------------------ #
def test_ico_maps_to_multiple_rpo_records(conn):
    results, meta = rpo.search(fetcher=fixture_fetcher, identifier="00151653")
    assert len(results) == 3                      # verified live 2026-07-11
    for r in results:
        rpo.load_entity(conn, rpo.parse_entity(r), meta)
    rows = conn.execute(
        "SELECT rpo_id, termination FROM rpo_entity WHERE ico='00151653' "
        "ORDER BY rpo_id").fetchall()
    assert len(rows) == 3
    assert sum(1 for _, term in rows if term is not None) == 2  # 2 dead branches
    # rpo_id stays unique even when IČO repeats
    n, = conn.execute("SELECT COUNT(DISTINCT rpo_id) FROM rpo_entity").fetchone()
    assert n == 3


# ------------------------------ loading ----------------------------------- #
def test_load_round_trip_counts(conn):
    load_eset(conn)
    counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
              for t in ("rpo_entity", "rpo_entity_name", "rpo_role",
                        "rpo_deposit", "rpo_lineage")}
    assert counts == {"rpo_entity": 1, "rpo_entity_name": 1, "rpo_role": 6,
                      "rpo_deposit": 4, "rpo_lineage": 2}


def test_load_is_idempotent(conn):
    load_eset(conn)
    load_eset(conn)                               # second load must not duplicate
    n, = conn.execute("SELECT COUNT(*) FROM rpo_role WHERE rpo_id=937053").fetchone()
    assert n == 6


def test_every_row_carries_provenance(conn):
    load_eset(conn)
    for t in ("rpo_entity", "rpo_entity_name", "rpo_entity_address",
              "rpo_role", "rpo_deposit", "rpo_lineage"):
        bad, = conn.execute(
            f"SELECT COUNT(*) FROM {t} WHERE provenance != 'observed' "
            f"OR source != 'rpo' OR fetched_at IS NULL").fetchone()
        assert bad == 0, t


def test_public_bodies_and_ngos_parse(conn):
    for ident, fix in (("00151742", "search_00151742_mfsr.json"),
                       ("31817823", "search_31817823_tis.json"),
                       ("35868856", "search_35868856_arca.json")):
        results, meta = rpo.search(fetcher=fixture_fetcher, identifier=ident)
        for r in results:
            rpo.load_entity(conn, rpo.parse_entity(r), meta)
    codes = dict(conn.execute(
        "SELECT ico, source_register_code FROM rpo_entity").fetchall())
    assert codes["00151742"] == "18"              # orgán verejnej moci
    assert codes["31817823"] == "7"               # občianske združenie
    assert codes["35868856"] == "1"               # obchodný register
    # Arca's restructuring name history: 3 name rows, incl. 'v reštrukturalizácii'
    n, = conn.execute(
        "SELECT COUNT(*) FROM rpo_entity_name WHERE rpo_id=1039145").fetchone()
    assert n == 3


def test_search_url_builder_drops_empty_params():
    url = rpo.search_url(identifier="123", fullName=None, onlyActive="")
    assert url == f"{rpo.BASE_URL}/search?identifier=123"
