"""Entity resolution v0 tests.

Real fixtures drive the register data (RPO/RUZ/CRZ payloads pulled live
2026-07-11). Where a real payload doesn't exist for a logic branch (e.g. a
registeruz unit for SLSP), a clearly-marked synthetic staging ROW is inserted
— synthetic rows exercise resolver logic only, never masquerade as payloads.
"""
import json
import sys
from pathlib import Path

import duckdb
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from connectors import crz, registeruz as ruz, rpo  # noqa: E402
from entity import resolve as er  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
FIX_RPO = Path(__file__).parent / "fixtures" / "rpo"
FIX_RUZ = Path(__file__).parent / "fixtures" / "ruz"
META = {"url": "fixture", "fetched_at": "2026-07-11T00:00:00+00:00"}


@pytest.fixture()
def conn():
    c = duckdb.connect(":memory:")
    for f in ("entity_v0.sql", "ruz_v0.sql", "crz_v0.sql", "er_v0.sql"):
        c.execute((ROOT / "schema" / f).read_text(encoding="utf-8"))
    # RPO staging: ESET detail + SLSP (3 records, 1 alive) + MFSR + TIS + Arca
    eset = json.loads((FIX_RPO / "entity_937053_eset.json").read_text("utf-8"))
    rpo.load_entity(c, rpo.parse_entity(eset), META)
    for fx in ("search_00151653_slsp.json", "search_00151742_mfsr.json",
               "search_31817823_tis.json", "search_35868856_arca.json"):
        for rec in json.loads((FIX_RPO / fx).read_text("utf-8"))["results"]:
            rpo.load_entity(c, rpo.parse_entity(rec), META)
    # RUZ staging: ESET + Arca units (real payloads)
    for fx in ("unit_154048_eset.json", "unit_272814_arca.json"):
        u = json.loads((FIX_RUZ / fx).read_text("utf-8"))
        ruz.load_unit(c, ruz.parse_unit(u), META)
    return c


def _add_synthetic_ruz_unit(c, uid, ico, name):
    """SYNTHETIC staging row (logic-branch testing only)."""
    c.execute("INSERT INTO ruz_unit (ruz_unit_id, ico, name, source, "
              "fetched_at, provenance) VALUES (?, ?, ?, 'registeruz', "
              "'2026-07-11T00:00:00+00:00', 'observed')", [uid, ico, name])


def _add_synthetic_contract(c, cid, p1_ico, p1_name, p2_ico, p2_name):
    """SYNTHETIC staging row (logic-branch testing only)."""
    c.execute("INSERT INTO crz_contract (crz_id, party1_ico, party1_name, "
              "party2_ico, party2_name, source, fetched_at, provenance) "
              "VALUES (?, ?, ?, ?, ?, 'crz', "
              "'2026-07-11T00:00:00+00:00', 'observed')",
              [cid, p1_ico, p1_name, p2_ico, p2_name])


# ------------------------------ normalization ----------------------------- #
def test_ico_normalization_pads_leading_zeros():
    assert er.norm_ico("151653") == "00151653"
    assert er.norm_ico("00151653") == "00151653"
    assert er.norm_ico(" 31333532 ") == "31333532"
    assert er.norm_ico("") is None and er.norm_ico(None) is None


def test_name_normalization_deaccents_and_collapses():
    assert er.norm_name("  Slovenská   sporiteľňa, a.s. ") == \
           "slovenska sporitelna, a.s"
    assert er.norm_name(None) is None


# ------------------------------ entity anchoring -------------------------- #
def test_entities_anchored_on_rpo(conn):
    n = er.build_entities_from_rpo(conn)
    assert n == 7                       # ESET + 3×SLSP + MFSR + TIS + Arca
    name, ico = conn.execute("SELECT canonical_name, ico_norm FROM er_entity "
                             "WHERE entity_id = 937053").fetchone()
    assert name == "ESET, spol. s r.o." and ico == "31333532"
    # the three SLSP records share one normalized IČO
    n3, = conn.execute("SELECT COUNT(*) FROM er_entity "
                       "WHERE ico_norm = '00151653'").fetchone()
    assert n3 == 3


# ------------------------------ ruz resolution ---------------------------- #
def test_ruz_units_resolve_ico_exact(conn):
    er.build_entities_from_rpo(conn)
    er.resolve_ruz_units(conn)
    edges = dict(conn.execute(
        "SELECT source_id, entity_id FROM er_edge "
        "WHERE source_table='ruz_unit'").fetchall())
    assert edges == {154048: 937053, 272814: 1039145}   # ESET, Arca
    confs = [r[0] for r in conn.execute(
        "SELECT confidence FROM er_edge").fetchall()]
    assert all(0 < c < 1.0 for c in confs)              # never asserted as fact


def test_multi_record_ico_disambiguates_to_alive(conn):
    er.build_entities_from_rpo(conn)
    _add_synthetic_ruz_unit(conn, 999001, "00151653", "Slovenská sporiteľňa, a.s.")
    er.resolve_ruz_units(conn)
    eid, method, conf = conn.execute(
        "SELECT entity_id, method, confidence FROM er_edge "
        "WHERE source_id = 999001").fetchone()
    assert eid == 464669                # the alive bank, not the dead branches
    assert method == "ico_multi_alive" and conf == 0.90


# ------------------------------ crz resolution ---------------------------- #
def test_crz_parties_resolve_and_unresolved_is_recorded(conn):
    er.build_entities_from_rpo(conn)
    # SYNTHETIC contract: party1 unknown to fixtures, party2 = ESET
    _add_synthetic_contract(conn, 500001, "31364501",
                            "Železnice Slovenskej republiky",
                            "31333532", "ESET, spol. s r.o.")
    # SYNTHETIC contract: natural person without IČO
    _add_synthetic_contract(conn, 500002, "00151742",
                            "Ministerstvo financií Slovenskej republiky",
                            None, "Ľuboš Kováč")
    er.resolve_crz_parties(conn)
    # resolved edges
    edges = {(r[0], r[1]): r[2] for r in conn.execute(
        "SELECT source_table, source_id, entity_id FROM er_edge "
        "WHERE source_table LIKE 'crz%'").fetchall()}
    assert edges[("crz_party2", 500001)] == 937053      # ESET
    assert edges[("crz_party1", 500002)] == 9388627     # MFSR
    # unresolved recorded with reasons — coverage must be measurable
    unres = {(r[0], r[1]): r[2] for r in conn.execute(
        "SELECT source_table, source_id, reason FROM er_unresolved").fetchall()}
    assert unres[("crz_party1", 500001)] == "ico_no_candidate"  # ŽSR not staged
    assert unres[("crz_party2", 500002)] == "no_ico"            # natural person


def test_resolution_stats_reports_coverage(conn):
    er.build_entities_from_rpo(conn)
    _add_synthetic_contract(conn, 500001, "31364501", "ŽSR",
                            "31333532", "ESET, spol. s r.o.")
    er.resolve_ruz_units(conn)
    er.resolve_crz_parties(conn)
    s = er.resolution_stats(conn)
    assert s["ruz_unit"] == {"resolved": 2, "unresolved": 0, "coverage": 1.0}
    assert s["crz_party1"]["unresolved"] == 1
    assert s["crz_party2"]["coverage"] == 1.0


def test_resolution_is_rerunnable(conn):
    er.build_entities_from_rpo(conn)
    for _ in range(2):
        er.resolve_ruz_units(conn)
    n, = conn.execute("SELECT COUNT(*) FROM er_edge "
                      "WHERE source_table='ruz_unit'").fetchone()
    assert n == 2                       # derive-again replaces, never duplicates


def test_resolve_crz_parties_backfills_null_canonical_name():
    """An entity with no rpo_entity_name row gets its name from its CRZ contracts:
    resolve_crz_parties now auto-calls backfill_canonical_names."""
    c = duckdb.connect(":memory:")
    for f in ("entity_v0.sql", "crz_v0.sql", "er_v0.sql"):
        c.execute((ROOT / "schema" / f).read_text(encoding="utf-8"))
    c.execute("INSERT INTO rpo_entity (rpo_id, ico, source_register_code) "
              "VALUES (5001, '00011122', 'x')")
    er.build_entities_from_rpo(c)
    assert c.execute("SELECT canonical_name FROM er_entity WHERE entity_id=5001"
                     ).fetchone()[0] is None            # no rpo_entity_name -> NULL
    c.execute("INSERT INTO crz_contract (crz_id, party2_ico, party2_name) VALUES "
              "(9001,'00011122','ALPINE SLOVAKIA, spol. s r.o.'),"
              "(9002,'00011122','ALPINE SLOVAKIA, spol. s r.o.')")
    er.resolve_crz_parties(c)                            # + backfill
    assert c.execute("SELECT canonical_name FROM er_entity WHERE entity_id=5001"
                     ).fetchone()[0] == "ALPINE SLOVAKIA, spol. s r.o."
