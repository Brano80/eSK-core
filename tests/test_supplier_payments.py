"""Supplier-level payment tools — the part of the payment layer that works.

Per-payment contract linkage tops out at 16 % (SPIKE 3), so these aggregate at the
supplier, where no link is needed. The load-bearing requirement is that a figure
can never be read as "what the state paid": coverage is partial and must travel
with every answer.
"""
import duckdb
import pytest

from query import esk_api as api
from query.graph_answer import ToolError


@pytest.fixture
def conn():
    c = duckdb.connect(":memory:")
    c.execute("""CREATE TABLE faktura (faktura_uid VARCHAR, dodavatel_ico VARCHAR,
        dodavatel_nazov VARCHAR, objednavatel_ico VARCHAR, objednavatel_nazov VARCHAR,
        hodnota_eur DOUBLE, datum_uhrady DATE, storno BOOLEAN)""")
    c.execute("""CREATE TABLE er_entity (entity_id BIGINT, canonical_name VARCHAR,
        ico_norm VARCHAR, terminated DATE)""")
    c.execute("CREATE TABLE rpvs_pvs (ico VARCHAR, platnost_do DATE)")
    c.execute("""CREATE TABLE entity_state_dependence (entity_id BIGINT,
        recent_revenue DOUBLE)""")
    c.executemany("INSERT INTO faktura VALUES (?,?,?,?,?,?,?,?)", [
        ("u1", "36631124", "Pošta", "00151742", "Ministerstvo", 1000.0, "2025-01-01", False),
        ("u2", "36631124", "Pošta", "00151742", "Ministerstvo", 500.0, "2025-02-01", False),
        ("u3", "36631124", "Pošta", "31780204", None, 200.0, "2025-03-01", False),
        ("u4", "36631124", "Pošta", "00151742", "Ministerstvo", 9999.0, "2025-04-01", True),
        ("u5", "11111111", "Iná", "00151742", "Ministerstvo", 70.0, "2025-01-05", False),
    ])
    c.execute("INSERT INTO er_entity VALUES (7, 'Slovenská pošta, a.s.', '36631124', NULL)")
    c.execute("INSERT INTO er_entity VALUES (8, 'VDZ VS Financie', '31780204', NULL)")
    return c


def test_totals_exclude_cancelled_invoices(conn):
    a = api.supplier_payments("36631124", conn=conn)
    assert a["signal"]["total_eur"] == 1700.0        # 9999 storno excluded
    assert a["signal"]["invoices"] == 3
    assert a["signal"]["public_bodies"] == 2


def test_every_answer_carries_the_partial_coverage_caveat(conn):
    """A figure here must never read as 'what the Slovak state paid'."""
    a = api.supplier_payments("36631124", conn=conn)
    assert any("PARTIAL" in c for c in a["caveats"])
    assert a["coverage"]["public_bodies_covered"] == 2


def test_buyer_name_falls_back_to_the_entity_graph_then_the_ico(conn):
    """Older feeds omit the buyer name; we resolve it rather than show a bare IČO,
    and never invent one."""
    a = api.supplier_payments("36631124", conn=conn)
    names = {b["public_body"] for b in a["paid_by"]}
    assert "VDZ VS Financie" in names          # came from er_entity, not the feed


def test_a_supplier_with_no_invoices_says_so_without_implying_zero(conn):
    a = api.supplier_payments("99999999", conn=conn)
    assert a["signal"]["total_eur"] == 0.0
    assert "does not mean it was paid nothing" in " ".join(a["caveats"])


def test_cross_body_ranking_is_framed_as_structural_not_a_signal(conn):
    a = api.cross_body_suppliers(min_bodies=2, top_n=5, conn=conn)
    assert [i["ico"] for i in a["items"]] == ["36631124"]
    assert a["items"][0]["public_bodies"] == 2
    assert any("not a signal about any party" in c for c in a["caveats"])


def test_payments_are_labelled_realised_not_commitments(conn):
    a = api.supplier_payments("36631124", conn=conn)
    assert "REALISED" in a["signal"]["note"]
    assert "not contract commitments" in a["signal"]["note"]


# --- the name bridge: derived euros must never pass as observed ---------------
# Ministerstvo obrany publishes 313,631 invoices with an EMPTY supplier IČO. The
# bridge makes them reachable by matching the name against CRZ party spellings —
# which is a DERIVATION. These tests exist to keep that distinction visible in the
# answer, not merely in the tables.

@pytest.fixture
def conn_bridged(conn):
    conn.execute("""CREATE TABLE faktura_supplier_link (faktura_uid VARCHAR,
        dodavatel_ico VARCHAR, method VARCHAR, confidence DOUBLE)""")
    conn.executemany("INSERT INTO faktura VALUES (?,?,?,?,?,?,?,?)", [
        ("u6", None, "Pošta s.r.o.", "00151742", "Ministerstvo", 300.0, "2025-05-01", False),
        ("u7", "", "Pošta s.r.o.", "00151742", "Ministerstvo", 100.0, "2025-06-01", False),
        ("u8", None, "Neznáma", "00151742", "Ministerstvo", 50.0, "2025-07-01", False),
    ])
    conn.executemany("INSERT INTO faktura_supplier_link VALUES (?,?,?,?)", [
        ("u6", "36631124", "name_exact", 0.85),
        ("u7", "36631124", "name_norm", 0.80),
        ("u8", None, "none", None),          # ambiguous -> refused, stays unlinked
    ])
    return conn


def test_bridged_invoices_become_reachable(conn_bridged):
    a = api.supplier_payments("36631124", conn=conn_bridged)
    assert a["signal"]["total_eur"] == 2100.0          # 1700 observed + 400 bridged
    assert a["signal"]["observed_eur"] == 1700.0
    assert a["signal"]["name_matched_eur"] == 400.0


def test_the_derived_share_is_stated_per_body_and_in_a_caveat(conn_bridged):
    a = api.supplier_payments("36631124", conn=conn_bridged)
    body = [b for b in a["paid_by"] if b["public_body_ico"] == "00151742"][0]
    assert body["provenance"] == "mixed"               # 1500 observed + 400 derived
    assert body["eur_name_matched"] == 400.0
    assert body["name_match_confidence"] == 0.80       # the WEAKEST match, not the best
    assert any("DERIVED, not observed" in c for c in a["caveats"])
    other = [b for b in a["paid_by"] if b["public_body_ico"] == "31780204"][0]
    assert other["provenance"] == "observed" and other["eur_name_matched"] == 0


def test_a_refused_name_is_not_silently_attributed(conn_bridged):
    """u8 matched several IČOs, so the link table holds NULL. It must not land on
    any supplier — a refusal is an answer, not a gap to be filled."""
    total = sum(api.supplier_payments(i, conn=conn_bridged)["signal"]["total_eur"]
                for i in ("36631124", "11111111"))
    assert total == 2170.0                             # 50.0 of u8 is nowhere


def test_answers_are_identical_when_the_bridge_has_not_been_built(conn):
    """No link table must degrade to observed-only, not error."""
    a = api.supplier_payments("36631124", conn=conn)
    assert a["signal"]["total_eur"] == 1700.0
    assert a["signal"]["name_matched_eur"] == 0
    assert not any("DERIVED, not observed" in c for c in a["caveats"])


def test_cross_body_reports_how_many_bodies_still_reach_it_observed(conn_bridged):
    """A cross-body count inflated by name matches would be the easy wrong answer."""
    items = api.cross_body_suppliers(min_bodies=2, top_n=10,
                                     conn=conn_bridged)["items"]
    posta = [i for i in items if i["ico"] == "36631124"][0]
    assert posta["public_bodies"] == 2
    assert posta["public_bodies_observed"] == 2
    assert posta["eur_name_matched"] == 400.0


def test_a_junk_published_ico_never_becomes_an_observed_supplier(conn):
    """D-043: the payment layer used to key on lpad(dodavatel_ico, 8, '0'), so a
    published '0' became '00000000' — the same fake entity D-030 closed one layer
    down. On the live table that key held 4,007 invoices worth €82.6M under 1,205
    different supplier names, all reported as OBSERVED."""
    conn.executemany("INSERT INTO faktura VALUES (?,?,?,?,?,?,?,?)", [
        ("j1", "0", "Firma A", "00151742", "Ministerstvo", 1000.0, "2025-01-01", False),
        ("j2", "None", "Firma B", "00151742", "Ministerstvo", 2000.0, "2025-01-02", False),
        ("j3", "2147483647", "Firma C", "00151742", "Ministerstvo", 3000.0, "2025-01-03", False),
    ])
    a = api.supplier_payments("00000000", conn=conn)
    assert "error" in a, "a fabricated IČO must not resolve to a supplier"
    # and the euros must not have leaked into a real supplier either
    b = api.supplier_payments("36631124", conn=conn)
    assert b["signal"]["total_eur"] == 1700.0


def test_junk_keyed_invoices_become_bridge_candidates(conn):
    """The corollary: an unusable key means the row has a NAME and no IČO, which is
    exactly what the name bridge is for — not a row to be dropped."""
    from engine.supplier_name_match import sql_resolve_invoice_suppliers
    conn.executemany("INSERT INTO faktura VALUES (?,?,?,?,?,?,?,?)", [
        ("j4", "0", "Pošta", "00151742", "Ministerstvo", 40.0, "2025-01-01", False),
    ])
    conn.execute("""CREATE TABLE er_name_variant (ico_norm VARCHAR, name_variant VARCHAR,
        name_norm VARCHAR, n BIGINT, is_canonical BOOLEAN)""")
    conn.execute("INSERT INTO er_name_variant VALUES ('36631124','Pošta','posta',9,TRUE)")
    conn.execute(sql_resolve_invoice_suppliers())
    row = conn.execute("SELECT ico, method FROM _sup WHERE faktura_uid='j4'").fetchone()
    assert row == ("36631124", "name_exact")
