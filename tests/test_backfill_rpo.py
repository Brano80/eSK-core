"""The RPO backfill: resumable, value-ordered, and never in the main DB's way.

A crawl measured in days is where silent failure hides — a lost target list, a
refetched half, a positional INSERT at merge time. These tests hold the three
properties that make the run safe to leave alone.
"""
import sys
from pathlib import Path

import duckdb
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import scripts.backfill_rpo as bf     # noqa: E402


@pytest.fixture
def staged(tmp_path, monkeypatch):
    """A staging DB and a fake main DB, both in tmp — nothing touches the real one."""
    main = tmp_path / "main.duckdb"
    m = duckdb.connect(str(main))
    m.execute((ROOT / "schema" / "entity_v0.sql").read_text(encoding="utf-8"))
    m.execute((ROOT / "schema" / "er_v0.sql").read_text(encoding="utf-8"))
    m.executemany("""INSERT INTO er_unresolved
        (source_table, source_id, key_tried, reason, evidence, derived_at)
        VALUES ('crz_contract', ?, ?, 'ico_no_candidate', NULL, now())""",
        [(i, ico) for i, ico in
         # 36631124 x3 mentions, 31322832 x2, 00151742 x1 (already mirrored)
         enumerate(["36631124", "36631124", "36631124", "31322832", "31322832",
                    "00151742"])])
    m.execute("""INSERT INTO rpo_entity (rpo_id, ico, source, provenance)
                 VALUES (1, '00151742', 'rpo', 'observed')""")
    m.close()
    monkeypatch.setattr(bf, "DB", str(main))
    monkeypatch.setattr(bf, "STAGE", str(tmp_path / "stage.duckdb"))
    monkeypatch.setattr(bf, "RAW", tmp_path / "raw")
    return tmp_path


def test_plan_orders_by_blocked_mentions_and_skips_what_we_hold(staged, capsys):
    bf.plan()
    c = duckdb.connect(str(bf.STAGE), read_only=True)
    rows = c.execute("""SELECT ico, mentions FROM rpo_backfill_target
                        ORDER BY mentions DESC""").fetchall()
    assert rows == [("36631124", 3), ("31322832", 2)]
    assert "00151742" not in [r[0] for r in rows], "already mirrored — must not refetch"


def test_a_crawl_resumes_instead_of_refetching(staged, monkeypatch):
    """The property that makes a four-day run restartable: an outcome is written
    before the next target is touched, so nothing is fetched twice."""
    bf.plan()
    calls = []

    def fake_search(identifier, raw_dir=None, **kw):
        calls.append(identifier)
        return [], {"url": "u"}

    # setattr, never `bf.rpo.search = ...`: bf.rpo IS the shared connectors.rpo
    # module, so a bare assignment leaks into every other test that imports it
    # (D-045 — it silently broke test_rpo_connector under some random seeds).
    monkeypatch.setattr(bf.rpo, "search", fake_search)
    bf.crawl(limit=1, pace=0)
    assert calls == ["36631124"], "highest-mention target goes first"
    bf.crawl(limit=1, pace=0)
    assert calls == ["36631124", "31322832"], "the second run must not refetch the first"


def test_an_empty_search_result_is_recorded_as_an_answer_not_an_error(staged, monkeypatch):
    """'The register has no such IČO' is a finding. Marking it as an error would
    make the run retry it forever and hide a real property of the data."""
    bf.plan()
    monkeypatch.setattr(bf.rpo, "search",
                        lambda identifier, raw_dir=None, **kw: ([], {"url": "u"}))
    bf.crawl(limit=2, pace=0)
    c = duckdb.connect(str(bf.STAGE), read_only=True)
    assert c.execute("""SELECT COUNT(*) FROM rpo_backfill_target
                        WHERE status = 'not_found'""").fetchone()[0] == 2
    assert c.execute("""SELECT COUNT(*) FROM rpo_backfill_target
                        WHERE status IS NULL""").fetchone()[0] == 0


def test_a_failure_is_retryable_without_losing_the_rest(staged, monkeypatch):
    bf.plan()
    def boom(identifier, raw_dir=None, **kw):
        raise TimeoutError("network went away")
    monkeypatch.setattr(bf.rpo, "search", boom)
    bf.crawl(limit=2, pace=0)
    c = duckdb.connect(str(bf.STAGE), read_only=True)
    st, err = c.execute("""SELECT status, last_error FROM rpo_backfill_target
                           WHERE ico = '36631124'""").fetchone()
    assert st == "error" and "TimeoutError" in err


def test_merge_writes_by_column_name(staged):
    """D-024, third time of asking. The merge must survive the main table having
    columns the staging table does not."""
    bf.plan()
    s = duckdb.connect(str(bf.STAGE))
    s.execute("""INSERT INTO rpo_entity (rpo_id, ico, source, provenance)
                 VALUES (99, '36631124', 'rpo', 'observed')""")
    s.close()
    m = duckdb.connect(str(bf.DB))
    m.execute("ALTER TABLE rpo_entity ADD COLUMN a_later_column VARCHAR")
    m.close()
    bf.merge()
    m = duckdb.connect(str(bf.DB), read_only=True)
    row = m.execute("SELECT ico, source FROM rpo_entity WHERE rpo_id = 99").fetchone()
    assert row == ("36631124", "rpo"), "columns landed in the right places"
