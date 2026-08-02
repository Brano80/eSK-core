"""CRZ connector tests — fixtures only, NO live calls.

Fixture = the real first record of the real 2026-07-10 dump (probed on the
runner machine). It encodes the register's quirks on purpose:
  * suffix inversion: <ico1>/<sidlo1> = party 1, plain <ico>/<sidlo> = party 2
  * '0000-00-00' null dates
  * a 2012 contract re-emitted in a 2026 diff dump (attachment changed)
  * zs2 is a natural person WITH an IČO (živnostník)
"""
import io
import sys
import zipfile
from pathlib import Path

import duckdb
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from connectors import crz  # noqa: E402

FIX = Path(__file__).parent / "fixtures" / "crz"
SCHEMA = Path(__file__).resolve().parents[1] / "schema" / "crz_v0.sql"
DAY = "2026-07-10"


def zip_fetcher(url: str) -> bytes:
    """Serve the sample XML wrapped in a ZIP, exactly like the live export."""
    assert url == crz.dump_url(DAY), f"unexpected URL: {url}"
    xml = (FIX / "dump_2026-07-10_sample.xml").read_bytes()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{DAY}.xml", xml)
    return buf.getvalue()


@pytest.fixture()
def conn():
    c = duckdb.connect(":memory:")
    crz.init_schema(c, SCHEMA)
    return c


# ------------------------------ parsing ----------------------------------- #
def test_party_suffix_inversion_mapped_correctly():
    xml = (FIX / "dump_2026-07-10_sample.xml").read_bytes()
    (parsed,) = list(crz.iter_contracts(xml, DAY))
    c = parsed["crz_contract"][0]
    # party 1 = ŽSR with the SUFFIXED fields
    assert c["party1_name"] == "Železnice Slovenskej republiky"
    assert c["party1_ico"] == "31364501"
    assert c["party1_seat"].startswith("Klemensova 8")
    # party 2 = natural person (živnostník) with the UNSUFFIXED fields
    assert c["party2_name"] == "Ľuboš Kováč"
    assert c["party2_ico"] == "33648174"
    assert "Nová Ves nad Žitavou" in c["party2_seat"]


def test_null_dates_and_amounts():
    xml = (FIX / "dump_2026-07-10_sample.xml").read_bytes()
    (parsed,) = list(crz.iter_contracts(xml, DAY))
    c = parsed["crz_contract"][0]
    assert c["date_valid_until"] is None          # '0000-00-00' -> NULL
    assert c["date_effective"] == "2012-01-14"
    assert c["date_published"] == "2012-01-13 13:46:58"
    assert c["amount_contract"] == 22920.0 == c["amount_total"]
    assert c["uvo_ref"] is None                   # empty tag -> NULL
    assert c["crz_id"] == 370028


def test_attachment_suffix_quirk_and_diff_semantics():
    xml = (FIX / "dump_2026-07-10_sample.xml").read_bytes()
    (parsed,) = list(crz.iter_contracts(xml, DAY))
    (att,) = parsed["crz_attachment"]
    assert att["file_name"] == "6868419.pdf"      # <dokument1> = the real PDF
    assert att["file_size"] == 145612
    assert att["file_name_alt"] is None and att["file_size_alt"] is None
    # the diff trigger: 2012 contract, attachment changed 2026-07-10
    assert att["changed_at"].startswith("2026-07-10")
    assert parsed["crz_contract"][0]["changed_at"].startswith("2012-01-13")


# ------------------------------ sync + load -------------------------------- #
def test_sync_dump_full_chain(conn, tmp_path):
    n = crz.sync_dump(conn, DAY, raw_dir=tmp_path, fetcher=zip_fetcher)
    assert n == 1
    row = conn.execute("SELECT party1_ico, party2_ico, amount_total, "
                       "date_valid_until FROM crz_contract").fetchone()
    assert row == ("31364501", "33648174", 22920.0, None)
    # raw ZIP ledgered with record count
    ledger = conn.execute("SELECT n_records, dump_date FROM crz_raw").fetchone()
    assert ledger[0] == 1 and str(ledger[1]) == DAY
    assert (tmp_path / f"{DAY}.zip").exists()


def test_upsert_semantics_diff_dumps(conn, tmp_path):
    for _ in range(2):                            # same contract, two dumps
        crz.sync_dump(conn, DAY, raw_dir=tmp_path, fetcher=zip_fetcher)
    for t, expect in (("crz_contract", 1), ("crz_attachment", 1)):
        n, = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()
        assert n == expect, t


def test_every_row_carries_provenance(conn, tmp_path):
    crz.sync_dump(conn, DAY, raw_dir=tmp_path, fetcher=zip_fetcher)
    for t in ("crz_contract", "crz_attachment"):
        bad, = conn.execute(
            f"SELECT COUNT(*) FROM {t} WHERE provenance != 'observed' "
            f"OR source != 'crz' OR fetched_at IS NULL").fetchone()
        assert bad == 0, t


def test_backfill_day_generator():
    days = list(crz.backfill_days("2011-01-01", "2011-01-05"))
    assert days == ["2011-01-01", "2011-01-02", "2011-01-03",
                    "2011-01-04", "2011-01-05"]
    # full-history magnitude sanity: ~5.7k dumps to today
    n = len(list(crz.backfill_days("2011-01-01", "2026-07-10")))
    assert 5600 < n < 5700


def test_sanitizer_handles_legacy_xml_illegal_bytes():
    """Real failure mode (2011-04-06 dump): raw control byte inside a text
    node killed expat. Sanitizer strips illegal bytes + escapes naked &."""
    xml = (FIX / "dump_2026-07-10_sample.xml").read_bytes()
    dirty = xml.replace(b"\xc4\xbdubo\xc5\xa1 Kov\xc3\xa1\xc4\x8d",
                        b"\xc4\xbdubo\x02\xc5\xa1 Kov&\xc3\xa1\xc4\x8d")
    (parsed,) = list(crz.iter_contracts(dirty, DAY))
    c = parsed["crz_contract"][0]
    assert "\x02" not in c["party2_name"]
    assert "&" in c["party2_name"]            # naked & survived AS DATA
    assert c["crz_id"] == 370028              # record still parses fully


def test_iter_contracts_quarantines_missing_id():
    """A <zmluva> with no <ID> is skipped, not fatal (raw archive keeps it)."""
    from connectors import crz
    xml = (b"<dump><zmluva><ID>5</ID><predmet>ok</predmet></zmluva>"
           b"<zmluva><predmet>no id here</predmet></zmluva></dump>")
    got = list(crz.iter_contracts(xml, "2026-07-11"))
    assert len(got) == 1
    assert got[0]["crz_contract"][0]["crz_id"] == 5


def test_missing_days_window_and_cap():
    """The refresh window: last loaded dump + 1 .. yesterday, gaps included,
    today never fetched (dumps are published for the previous day), and capped."""
    from datetime import date
    from pathlib import Path as _P
    from connectors import crz
    root = _P(__file__).resolve().parents[1]
    c = duckdb.connect(":memory:")
    c.execute((root / "schema" / "crz_v0.sql").read_text(encoding="utf-8"))
    c.execute("INSERT INTO crz_raw (dump_date, url, path, sha256, n_records, fetched_at) "
              "VALUES (DATE '2026-07-09','u','p','s',1,now()), "
              "(DATE '2026-07-11','u','p','s',1,now())")
    got = crz.missing_days(c, date(2026, 7, 15))
    assert got == ["2026-07-12", "2026-07-13", "2026-07-14"]
    assert "2026-07-15" not in got                     # today is never fetched
    assert len(crz.missing_days(c, date(2027, 1, 1), max_days=5)) == 5   # capped
    empty = duckdb.connect(":memory:")
    empty.execute((root / "schema" / "crz_v0.sql").read_text(encoding="utf-8"))
    assert crz.missing_days(empty, date(2026, 7, 15)) == ["2026-07-14"]  # cold start
