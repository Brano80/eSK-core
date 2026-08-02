"""Query-layer tests — fixtures-only, in-memory DuckDB, SYNTHETIC persons.
Gates checked: amount gate excludes garbage; provenance + ordinal labeling;
GDPR minimization (no DOB in any payload); errors are payloads; COI is private-
only + review-not-conclusion; foreign-owner signal clean."""
import json
from pathlib import Path

import duckdb
import pytest

from query import esk_api as api
from query import graph_answer as ga

ROOT = Path(__file__).resolve().parents[1]
SCHEMAS = ["er_v0.sql", "crz_v0.sql", "crz_quality_v0.sql",
           "ruz_quality_v0.sql", "rpvs_v0.sql", "pipeline_v0.sql"]

DOB_A = "1970-01-01"     # planted; must be omitted from payloads
DOB_B = "1965-05-05"


@pytest.fixture
def conn():
    c = duckdb.connect(":memory:")
    for f in SCHEMAS:
        c.execute((ROOT / "schema" / f).read_text(encoding="utf-8"))
    c.execute("CREATE TABLE rpo_entity (rpo_id BIGINT, esa2010_code VARCHAR)")
    c.execute("INSERT INTO rpo_entity VALUES (1001,'11002'),(1002,'11002')")
    c.execute("INSERT INTO er_entity VALUES "
              "(1001,'ACME s.r.o.','00011122',NULL,'x',now()),"
              "(1002,'BETA a.s.','00022233',NULL,'x',now())")
    c.execute("INSERT INTO entity_state_dependence VALUES "
              "(1001,'ACME s.r.o.',3,4000000,10000000,50000000,2.5,'ranked',now(),'derived'),"
              "(1002,'BETA a.s.',2,10000000,20000000,20000000,2.0,'ranked',now(),'derived')")
    c.execute("INSERT INTO er_edge VALUES "
              "(1001,'crz_party2',9001,'ico_exact',0.95,'',now()),"
              "(1001,'crz_party2',9002,'ico_exact',0.95,'',now()),"
              "(1002,'crz_party2',9003,'ico_exact',0.95,'',now())")
    c.execute("INSERT INTO crz_contract (crz_id, subject, party2_ico, date_signed, "
              "amount_total) VALUES "
              "(9001,'IT services','00011122',DATE '2022-05-01',8000000),"
              "(9002,'gardening','00011122',DATE '2019-03-01',230000000000),"
              "(9003,'construction','00022233',DATE '2021-06-01',15000000)")
    c.execute("INSERT INTO crz_amount_flag VALUES "
              "(9001,8000000,'ok','within_bounds',now(),'derived'),"
              "(9002,230000000000,'implausible','exceeds_single_contract_ceiling',now(),'derived'),"
              "(9003,15000000,'ok','within_bounds',now(),'derived')")
    c.execute("INSERT INTO crz_raw (dump_date, url, path, sha256, n_records, "
              "fetched_at) VALUES (DATE '2026-07-11','u','p','s',2,now())")
    c.execute("INSERT INTO pipeline_run VALUES "
              "(1, 'crz_incremental', now(), now(), 'ok', 2, 'test')")
    c.execute("INSERT INTO rpvs_pvs (pvs_id, partner_id, ico, platnost_do) VALUES "
              "(1,77,'00011122',NULL),(3,88,'00022233',NULL)")
    c.execute("INSERT INTO rpvs_kuv (kuv_id, partner_id, meno, priezvisko, "
              "datum_narodenia, je_verejny_cinitel, statna_prislusnost, platnost_do) "
              "VALUES "
              "(2,77,'Jan','Synteticky','" + DOB_A + "',TRUE,'Slovenská republika',NULL),"
              "(4,88,'Pavel','Zahranicny','" + DOB_B + "',FALSE,'Česká republika',NULL)")
    return c


# ---- step 1 tools ----
def test_find_entity_by_ico_name_id_and_unknown(conn):
    for q in ("00011122", "ACME", "1001"):
        r = api.find_entity(q, conn=conn)
        assert r["nodes"][0]["entity_id"] == 1001, q
    miss = api.find_entity("no-such-firm", conn=conn)
    assert "error" in miss and miss["disclaimer"]


def test_entity_profile_amount_gate_excludes_garbage(conn):
    p = api.entity_profile("00011122", conn=conn)
    ids = {e.get("crz_id") for e in p["edges"] if e["kind"] == "state_contract"}
    assert 9001 in ids and 9002 not in ids
    assert p["gate"]["contracts_excluded_untrusted"] == 1


def test_profile_signal_is_ordinal_not_a_share(conn):
    p = api.entity_profile("ACME", conn=conn)
    assert p["signal"]["label"].startswith("ordinal")
    assert p["signal"]["note"] == ga.ORDINAL_NOTE and p["signal"]["value"] == 2.5
    assert not any(k in p["signal"] for k in ("share", "state_share",
                                              "percent_of_business"))


def test_gdpr_no_dob_anywhere(conn):
    for r in (api.entity_profile("00011122", conn=conn),
              api.owner_chain("00011122", conn=conn),
              api.owner_chain("Synteticky", conn=conn),
              api.foreign_owners(conn=conn),
              api.owner_public_role(conn=conn)):
        blob = json.dumps(r, default=str, ensure_ascii=False)
        assert DOB_A not in blob and DOB_B not in blob
        assert "datum_narodenia" not in blob and "1970" not in blob


def test_contract_evidence_carries_source_url(conn):
    ev = api.contract_evidence(1001, conn=conn)
    assert any("crz.gov.sk/zmluva/9001" in e["source_url"] for e in ev["edges"])
    assert ev["gate"]["contracts_excluded_untrusted"] == 1


def test_every_payload_has_disclaimer(conn):
    for r in (api.find_entity("ACME", conn=conn),
              api.entity_profile("ACME", conn=conn),
              api.state_dependence(conn=conn), api.owner_public_role(conn=conn),
              api.foreign_owners(conn=conn), api.data_quality(conn=conn),
              api.find_entity("nope", conn=conn)):
        assert r["disclaimer"] == ga.DISCLAIMER


def test_error_is_payload_not_exception():
    r = api.find_entity("anything", conn=duckdb.connect(":memory:"))
    assert "error" in r and r["disclaimer"]


def test_narration_prompt_constrains_model(conn):
    prompt = ga.narration_prompt(api.entity_profile("ACME", conn=conn))
    for must in ("ONLY", "contract != payment", "NO conclusions", "entity_profile"):
        assert must in prompt


# ---- step 2 tools ----
def test_state_dependence_ranked_ordinal(conn):
    r = api.state_dependence("ranked", conn=conn)
    names = [x["name"] for x in r["ranked"]]
    assert names == ["ACME s.r.o.", "BETA a.s."]          # by intensity desc
    assert ga.ORDINAL_NOTE in r["caveats"]
    assert r["ranked"][0]["intensity_x"] == 2.5


def test_owner_public_role_private_official_only(conn):
    r = api.owner_public_role(conn=conn)
    ids = {f["entity_id"] for f in r["flags"]}
    assert 1001 in ids                                    # ACME: private + official owner
    assert 1002 not in ids                                # BETA owner not an official
    assert any("Review items, not conclusions" in cav for cav in r["caveats"])


def test_foreign_owners_flags_non_slovak(conn):
    r = api.foreign_owners(conn=conn)
    by = {f["entity_id"]: f["owner_nationality"] for f in r["flags"]}
    assert by.get(1002) == "Česká republika"
    assert 1001 not in by                                 # Slovak owner excluded


def test_owner_chain_both_directions(conn):
    firm = api.owner_chain("00011122", conn=conn)
    assert firm["direction"] == "firm_to_owners"
    assert any(n["kind"] == "person" for n in firm["nodes"])
    person = api.owner_chain("Synteticky", conn=conn)
    assert person["direction"] == "person_to_firms"
    assert any(n.get("entity_id") == 1001 for n in person["nodes"])


def test_data_quality_reports_exclusions(conn):
    r = api.data_quality(conn=conn)["signal"]
    assert r["amount_flags"]["ok"] == 2 and r["amount_flags"]["implausible"] == 1
    assert r["dependence_buckets"]["ranked"] == 2
    assert r["entities"] == 2
    f = r["freshness"]
    assert f["contracts_as_of"] == "2026-07-11"
    assert f["days_behind"] is not None and f["last_successful_refresh"]


def test_data_quality_counts_junk_ico_keys(tmp_path):
    """D-042's check: an IČO key that is not 8 digits must be visible and 0.

    The engine cannot tell a junk key from a real one at query time — a join merges
    on whatever is there — so the count belongs in the honesty tool, where the gate
    and a human both see it."""
    import duckdb
    from query import esk_api as api
    c = duckdb.connect(":memory:")
    c.execute("""CREATE TABLE er_entity (entity_id BIGINT, canonical_name VARCHAR,
        ico_norm VARCHAR, terminated DATE)""")
    c.execute("CREATE TABLE er_name_variant (ico_norm VARCHAR, name_variant VARCHAR)")
    c.executemany("INSERT INTO er_entity VALUES (?,?,?,NULL)",
                  [(1, "Firma", "36065340"), (2, "Junk", "FOnepodnikateľ")])
    c.executemany("INSERT INTO er_name_variant VALUES (?,?)",
                  [("36065340", "Firma"), ("viďdolu", "kto vie")])
    q = api.data_quality(conn=c)["signal"]["junk_ico_keys"]
    assert q["er_entity"] == 1
    assert q["er_name_variant"] == 1
    assert q["faktura_supplier_link"] is None      # absent table stays honest, not 0
