"""Konektor: bulk RPO cez Ekosystém RPO V2 sync API. Offline, fixture v tvare
živého API. Ťažisko: reuse rpo.parse_entity → subjektové riadky, DPIA drop
person-tabuliek, single-quote Link kurzor, pagination cez fake fetcher, dedup
per rpo_id, a merge politika (nové subjekty + gap-fill esa, bez degradácie
observed→mirrored).
"""
from pathlib import Path

import duckdb
import pytest

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from connectors import rpo_ekosystem as ek           # noqa: E402
from scripts.sync_rpo_ekosystem import new_ids_sql, gapfill_esa_sql  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]

# záznam v tvare Ekosystém rpo2 (data == ŠÚSR entity payload)
REC = {"id": 9990001, "actualized_at": "2026-01-01T00:00:00Z", "data": {
    "id": 9990001,
    "identifiers": [{"value": "88888888", "validFrom": "2016-01-29"}],
    "fullNames": [{"value": "Synteticke o.z.", "validFrom": "2016-01-29"}],
    "statisticalCodes": {
        "esa2010": {"code": "15000", "value": "Neziskové inštitúcie"},
        "mainActivity": {"code": "9499", "value": "Činnosti organizácií"},
        "statCodesActualization": "2026-01-01"},
    "legalForms": [{"value": {"code": "701", "value": "Združenie"},
                    "validFrom": "2016-01-29"}],
    "addresses": [{"street": "Testovacia", "regNumber": 205, "buildingNumber": "18",
                   "postalCodes": ["84104"], "country": {"code": "703"},
                   "municipality": {"value": "Bratislava", "code": "SK01"},
                   "validFrom": "2016-01-29"}],
    "activities": [{"economicActivityDescription": "IT", "validFrom": "2016-01-29"}],
    "establishment": "2016-01-29",
    "sourceRegister": {"value": {"code": "7", "value": "Register OZ"}},
    "statutoryBodies": [{
        "personName": {"givenNames": ["Jan"], "familyNames": ["Synteticky"]},
        "address": {"street": "Osobná"}, "validFrom": "2023-04-01",
        "stakeholderType": {"code": "17", "value": "Iný štatutárny orgán"}}],
}}


def test_parse_org_maps_subject_fields():
    p = ek.parse_org(REC)
    e = p["rpo_entity"][0]
    assert e["rpo_id"] == 9990001          # rpo_id == data.id == ŠÚSR RPO id
    assert e["ico"] == "88888888"
    assert e["esa2010_code"] == "15000" and e["main_activity_nace"] == "9499"
    assert p["rpo_entity_name"][0]["name"] == "Synteticke o.z."
    assert p["rpo_entity_legal_form"][0]["code"] == "701"


def test_parse_org_dpia_drops_person_tables():
    p = ek.parse_org(REC)
    assert "rpo_role" not in p and "rpo_deposit" not in p      # osoby sa neemitujú
    assert set(p) <= ek.SUBJECT_TABLES                         # default-deny allowlist
    # žiaden emitovaný riadok nesmie niesť person kľúč
    assert not [k for rows in p.values() for r in rows for k in r if "person" in k.lower()]


def test_parse_link_next_single_and_double_quotes():
    base = "https://x/api/data/rpo2/organizations/sync?last_id=9&since=2026-01-01T00%3A00Z"
    assert ek.parse_link_next(f"<{base}>; rel='next'") == base    # Ekosystém: jednoduché
    assert ek.parse_link_next(f'<{base}>; rel="next"') == base    # RFC: dvojité
    assert ek.parse_link_next(None) is None
    assert ek.parse_link_next('<x>; rel="prev"') is None


def test_iter_sync_follows_next_link():
    # fake fetcher: 2 strany, potom prázdna (koniec feedu)
    pages = {
        ek.sync_url(): ([{"id": 1}, {"id": 2}], "URL2", {"remaining": 59}),
        "URL2":        ([{"id": 3}], "URL3", {"remaining": 58}),
        "URL3":        ([], None, {}),
    }
    got = []
    for records, nxt, meta in ek.iter_sync(lambda u: pages[u]):
        got += [r["id"] for r in records]
    assert got == [1, 2, 3]                    # nasledoval kurzor cez všetky strany


def test_iter_sync_respects_limit():
    pages = {ek.sync_url(): ([{"id": 1}, {"id": 2}], "URL2", {}),
             "URL2": ([{"id": 3}], None, {})}
    pages_seen = list(ek.iter_sync(lambda u: pages[u], limit=2))
    assert len(pages_seen) == 1               # po 2 záznamoch stop (limit)


def _schema(conn):
    conn.execute((ROOT / "schema" / "entity_v0.sql").read_text(encoding="utf-8"))


def test_load_org_idempotent_dedup():
    c = duckdb.connect(":memory:")
    _schema(c)
    p = ek.parse_org(REC)
    ek.load_org(c, p, 9990001)
    ek.load_org(c, p, 9990001)                 # druhýkrát → delete-then-insert
    assert c.execute("SELECT COUNT(*) FROM rpo_entity").fetchone()[0] == 1
    assert c.execute("SELECT COUNT(*) FROM rpo_entity_name").fetchone()[0] == 1
    row = c.execute("SELECT provenance, source FROM rpo_entity").fetchone()
    assert row == ("mirrored", "ekosystem rpo2")   # nezdegradované na observed/rpo


def test_merge_new_entities_and_gapfill_without_downgrade():
    c = duckdb.connect(":memory:")
    _schema(c)
    # hlavná: rpo_id=1 (esa CHÝBA), rpo_id=2 (esa vyplnená) — obe observed/rpo
    c.execute("INSERT INTO rpo_entity (rpo_id, ico, esa2010_code, source, provenance) "
              "VALUES (1,'A',NULL,'rpo','observed'), (2,'B','11000','rpo','observed')")
    # staging (mirrored): 1 gap-fill kandidát, 2 by NEMAL prepísať, 3 je nový
    c.execute("CREATE TABLE stg AS SELECT * FROM rpo_entity WHERE false")
    c.execute("INSERT INTO stg (rpo_id, ico, esa2010_code, esa2010_name, source, provenance) "
              "VALUES (1,'A','15000','NI','ekosystem rpo2','mirrored'), "
              "(2,'B','99999','X','ekosystem rpo2','mirrored'), "
              "(3,'C','13000','Gov','ekosystem rpo2','mirrored')")
    c.execute("CREATE TEMP TABLE _new AS " + new_ids_sql("stg"))
    c.execute("INSERT INTO rpo_entity SELECT * FROM stg WHERE rpo_id IN (SELECT rpo_id FROM _new)")
    c.execute(gapfill_esa_sql("stg"))
    rows = dict((r[0], (r[1], r[2], r[3])) for r in c.execute(
        "SELECT rpo_id, esa2010_code, provenance, source FROM rpo_entity ORDER BY rpo_id").fetchall())
    assert c.execute("SELECT COUNT(*) FROM rpo_entity").fetchone()[0] == 3
    assert rows[3] == ("13000", "mirrored", "ekosystem rpo2")   # nový vložený
    assert rows[1] == ("15000", "observed", "rpo")              # esa doplnená, prov NEZMENENÁ
    assert rows[2] == ("11000", "observed", "rpo")              # existujúca esa NEPREPÍSANÁ
