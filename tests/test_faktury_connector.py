"""Invoice connector tests — fixtures only, NO live calls.

The fixture reproduces the header and real field VALUES observed in the live
"Faktúry (ŠP, obdobie od 1.1.2025)" dataset on opendata.mfsr.sk (2026-07-19).
The delimiter and quoting were not observable through the portal's HTML preview,
so the parser sniffs the delimiter and the tests exercise both.
"""
import csv
import io
from pathlib import Path

import duckdb
import pytest

from connectors import faktury

ROOT = Path(__file__).resolve().parents[1]
FIX = Path(__file__).parent / "fixtures" / "faktury" / "sp_2025_sample.csv"
TEXT = FIX.read_text(encoding="utf-8")


def test_parses_the_fields_the_payment_layer_needs():
    rows = faktury.parse_csv(TEXT)
    r = next(x for x in rows if x["faktura_id"] == "2025/0211100106")
    assert r["objednavatel_ico"] == "36065340"       # the paying public body
    assert r["dodavatel_ico"] == "36631124"          # bridge to the entity graph
    assert r["hodnota_eur"] == 350.60                # the money
    assert r["datum_uhrady"] == "2025-04-24"         # REALISED payment date
    assert r["s_dph"] is True and r["storno"] is False
    assert r["faktura_uid"] == "36065340|2025/0211100106"


def test_multi_contract_reference_is_kept_verbatim():
    """One invoice may cite several contracts; it is never parsed into a key."""
    rows = faktury.parse_csv(TEXT)
    r = next(x for x in rows if x["faktura_id"] == "2025/0211100106")
    assert r["zmluva_id"] == "1514000002, 1514000005"
    other = next(x for x in rows if x["faktura_id"] == "2025/0211100109")
    assert other["zmluva_id"] is None and other["objednavka_id"] == "1000083943"


def test_cancelled_invoice_is_stored_not_dropped():
    """Storno is a fact of the register; excluding it is the analysis layer's call."""
    rows = faktury.parse_csv(TEXT)
    r = next(x for x in rows if x["faktura_id"] == "2025/0211100999")
    assert r["storno"] is True and r["datum_uhrady"] is None


def test_unusable_row_is_quarantined_not_fatal():
    rows = faktury.parse_csv(TEXT)
    assert all(x["faktura_id"] for x in rows)
    assert len(rows) == 4                              # the id-less row is dropped


def test_delimiter_is_sniffed():
    """Publishers differ. SK feeds favour ';' precisely because supplier names and
    multi-contract references contain commas — so the comma variant must be
    properly quoted, and the parser must handle both."""
    rows = list(csv.reader(io.StringIO(TEXT), delimiter=";"))
    buf = io.StringIO()
    csv.writer(buf, delimiter=",", lineterminator="\n").writerows(rows)
    comma = faktury.parse_csv(buf.getvalue())
    assert len(comma) == len(faktury.parse_csv(TEXT))
    assert next(r for r in comma if r["faktura_id"] == "2025/0211100106"
                )["zmluva_id"] == "1514000002, 1514000005"


def test_a_file_that_is_not_an_invoice_dataset_is_rejected():
    with pytest.raises(ValueError):
        faktury.parse_csv("a;b;c\n1;2;3\n")


def test_sync_archives_the_raw_file_before_parsing_and_upserts():
    conn = duckdb.connect(":memory:")
    faktury.init_schema(conn, ROOT / "schema" / "faktura_v0.sql")
    url = "https://example.test/faktury.csv"
    n = faktury.sync_dataset(conn, url, publisher="ŠP", fetcher=lambda u: TEXT)
    assert n == 4
    raw = conn.execute("SELECT body, n_records, sha256 FROM faktura_raw "
                       "WHERE url = ?", [url]).fetchone()
    assert raw[0] == TEXT and raw[1] == 4 and len(raw[2]) == 64   # replayable
    # re-running the same dataset must not duplicate
    faktury.sync_dataset(conn, url, publisher="ŠP", fetcher=lambda u: TEXT)
    assert conn.execute("SELECT COUNT(*) FROM faktura").fetchone()[0] == 4
    paid = conn.execute("SELECT SUM(hodnota_eur) FROM faktura "
                        "WHERE NOT storno").fetchone()[0]
    assert round(paid, 2) == 5174.15


# ---- older Slovak-header § 5b CSV (Úrad MF SR), discovered via --check (D-031) ----
OLD = (Path(__file__).parent / "fixtures" / "faktury" / "urad_mfsr_2022.csv"
       ).read_text(encoding="utf-8")


def test_older_slovak_header_schema_parses_via_aliases():
    rows = faktury.parse_csv(OLD, publisher_ico="00151742")
    assert len(rows) == 2                      # the valueless row is quarantined
    r = next(x for x in rows if x["faktura_id"] == "2022/001")
    assert r["dodavatel_ico"] == "35763469"
    assert r["dodavatel_nazov"] == "Slovak Telekom, a.s."
    assert r["zmluva_id"] == "ZM-2019-45"


def test_eur_value_is_derived_when_no_separate_eur_column():
    r = faktury.parse_csv(OLD, publisher_ico="00151742")[0]
    assert r["hodnota"] == 1234.56 and r["hodnota_eur"] == 1234.56


def test_publisher_ico_fills_the_absent_buyer():
    r = faktury.parse_csv(OLD, publisher_ico="00151742")[0]
    assert r["objednavatel_ico"] == "00151742"
    assert r["faktura_uid"] == "00151742|2022/001"


def test_older_format_has_no_payment_date_and_that_is_recorded_not_crashed():
    """D-031 limitation: the old § 5b CSV publishes delivery date only. datum_uhrady
    — the whole reason invoices beat contracts — is simply absent, so it must be
    NULL, never faked from the delivery date."""
    rows = faktury.parse_csv(OLD, publisher_ico="00151742")
    assert all(x.get("datum_uhrady") is None for x in rows)
    assert all(x.get("datum_dorucenia") is not None for x in rows)


def test_the_rich_SP_schema_still_parses_unchanged():
    """The alias additions must not disturb the original typed feed."""
    rows = faktury.parse_csv(TEXT)
    r = next(x for x in rows if x["faktura_id"] == "2025/0211100106")
    assert r["datum_uhrady"] == "2025-04-24" and r["dodavatel_ico"] == "36631124"


def test_non_eur_row_is_kept_with_null_eur_value_not_crashed():
    """D-032: a real Úrad MF SR row carried a non-EUR / absent EUR amount, and the
    report crashed on r['hodnota_eur']. The key must always exist (None when not
    derivable) and the row must survive on its `hodnota`."""
    csv = ("Číslo faktúry;IČO dodávateľa;Hodnota fakturovaného plnenia;Mena\n"
           "F1;36000001;100.00;EUR\n"
           "F2;36000002;250.00;CZK\n")
    rows = faktury.parse_csv(csv, publisher_ico="00151742")
    assert all("hodnota_eur" in r for r in rows)          # key always present
    eur = {r["faktura_id"]: r["hodnota_eur"] for r in rows}
    assert eur["F1"] == 100.0 and eur["F2"] is None       # non-EUR not converted


# ---- DataCentrum JSON feed (§ 5b published as JSON, D-031 third format) ----
DCJSON = (Path(__file__).parent / "fixtures" / "faktury" / "datacentrum_2023.json"
          ).read_text(encoding="utf-8")


def test_json_feed_parses_with_the_shared_row_mapper():
    rows = faktury.parse_json(DCJSON)
    r = next(x for x in rows if x["faktura_id"] == "2023/0209100001")
    assert r["dodavatel_ico"] == "35697270"          # the bridge
    assert r["objednavatel_ico"] == "00151564"
    assert r["hodnota_eur"] == 98.0
    assert r["datum_uhrady"] == "2023-01-18"          # JSON feed HAS payment date
    assert r["faktura_uid"] == "00151564|2023/0209100001"


def test_json_native_false_and_zero_survive_the_fixed_helpers():
    """The 'v or ""' bug turned JSON False->None and 0->None. Both must round-trip."""
    rows = faktury.parse_json(DCJSON)
    r = next(x for x in rows if x["faktura_id"] == "2023/0209100001")
    assert r["s_dph"] is False and r["storno"] is False   # real bools, not None
    z = next(x for x in rows if x["faktura_id"] == "2023/0209100002")
    assert z["hodnota_eur"] == 0.0 and z["storno"] is True


def test_dispatch_picks_json_or_csv_by_content():
    assert len(faktury.parse(DCJSON)) == 2                 # opens with '[' -> JSON
    assert len(faktury.parse(TEXT)) == 4                   # ';'-CSV -> parse_csv


def test_a_json_without_invoice_id_is_rejected():
    with pytest.raises(ValueError):
        faktury.parse_json('[{"foo": 1, "bar": 2}]')


def test_fetcher_retries_a_truncated_download_then_succeeds(monkeypatch):
    """D-034: the MF server drops chunked transfers mid-stream (IncompleteRead) on
    the larger files. A partial body would silently truncate the dataset, so the
    fetch is retried with a fresh connection rather than accepted."""
    import http.client
    import io as _io2
    calls = {"n": 0}

    class _Resp(_io2.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(req, timeout=0, context=None):
        calls["n"] += 1
        if calls["n"] < 3:                     # fail twice, succeed on the third
            raise http.client.IncompleteRead(b"partial")
        return _Resp(b"FakturaID;FakturaPlnenieHodnotaEur\nX;1.0\n")

    monkeypatch.setattr(faktury.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(faktury.time if hasattr(faktury, "time") else __import__("time"),
                        "sleep", lambda *_: None, raising=False)
    body = faktury._default_fetcher("https://x/y", attempts=3)
    assert "FakturaID" in body and calls["n"] == 3


def test_fetcher_raises_not_returns_partial_after_exhausting_retries(monkeypatch):
    import http.client
    def always_fail(req, timeout=0, context=None):
        raise http.client.IncompleteRead(b"partial")
    monkeypatch.setattr(faktury.urllib.request, "urlopen", always_fail)
    monkeypatch.setattr(__import__("time"), "sleep", lambda *_: None)
    import pytest as _pt
    with _pt.raises(IOError):
        faktury._default_fetcher("https://x/y", attempts=2)


# ---- 4th CSV dialect: VDZ VS Financie "do 31.12.2022" (real header) ----
VDZ = ('"rok","cislo","dod_name","dod_sidlo","dod_ico","nazov","poznamka","suma",'
       '"dorucenie","so_zmluvou","s_objednavkou"\n'
       '"2022","2022001","Slovak Telekom, a.s.","Bajkalská 28","35763469",'
       '"telekomunikačné služby","","1234.56","15.03.2022","ZM-45",""\n')


def test_short_lowercase_csv_dialect_parses():
    r = faktury.parse(VDZ, publisher_ico="31780204")[0]
    assert r["faktura_id"] == "2022001"
    assert r["dodavatel_ico"] == "35763469"
    assert r["hodnota_eur"] == 1234.56          # derived, no EUR column
    assert r["zmluva_id"] == "ZM-45"
    assert r["datum_uhrady"] is None            # delivery date only, like Úrad MF SR
    assert r["objednavatel_ico"] == "31780204"  # filled from publisher metadata


# ---- XML serialization (Úrad MF SR from 2023) ----
XML_CHILDREN = """<?xml version="1.0" encoding="UTF-8"?>
<faktury><faktura>
  <FakturaID>2023/001</FakturaID><DodavatelICO>35697270</DodavatelICO>
  <ObjednavatelICO>00151742</ObjednavatelICO>
  <FakturaPlnenieHodnotaEur>98.50</FakturaPlnenieHodnotaEur>
  <FakturaDatumUhrady>2023-01-18</FakturaDatumUhrady>
</faktura></faktury>"""

XML_ATTRS = ('<root><data><row FakturaID="X-1" DodavatelICO="36000002" '
             'FakturaPlnenieHodnotaEur="10.5" ObjednavatelICO="00151742"/></data></root>')


def test_xml_records_parse_from_child_text():
    r = faktury.parse_xml(XML_CHILDREN)[0]
    assert r["faktura_id"] == "2023/001" and r["dodavatel_ico"] == "35697270"
    assert r["hodnota_eur"] == 98.5 and r["datum_uhrady"] == "2023-01-18"


def test_xml_records_parse_from_attributes():
    """The record element's name and whether fields are children or attributes
    differ per publisher, so the parser stays structure-agnostic."""
    r = faktury.parse_xml(XML_ATTRS)[0]
    assert r["faktura_id"] == "X-1" and r["hodnota_eur"] == 10.5


def test_xml_without_invoice_id_is_rejected():
    with pytest.raises(ValueError):
        faktury.parse_xml("<a><b><c>1</c></b></a>")


def test_dispatch_handles_all_three_serializations():
    assert len(faktury.parse(TEXT)) == 4                  # CSV
    assert len(faktury.parse(DCJSON)) == 2                # JSON
    assert len(faktury.parse(XML_CHILDREN)) == 1          # XML


def test_every_schema_column_is_always_present_whatever_the_dialect():
    """D-032 recurred on datum_uhrady: hodnota_eur had a guaranteed key but the
    other columns did not, so a consumer reading a field the feed omits got a
    KeyError. Every target column must exist, None when absent."""
    expected = set(faktury.COLUMNS.values())
    for text, ico in ((TEXT, None), (OLD, "00151742"), (VDZ, "31780204"),
                      (DCJSON, None), (XML_CHILDREN, None)):
        for row in faktury.parse(text, publisher_ico=ico):
            missing = expected - set(row)
            assert not missing, f"missing keys {sorted(missing)} in {text[:20]!r}"


# ---- 5th dialect: ARDAL "do 31.12.2022" (real header) ----
ARDAL = ("Identifikačné číslo faktúry;Číslo faktúry;Predmet faktúry;Cena v  Euro;"
         "Číslo zmluvy;Číslo objednávky;Dátum doručenia;Dodávateľ;Adresa dodávateľa;"
         "IČO;Poznámka\n"
         "01/2018;170000076;Servis;228,00;128/2013;;2.1.2018;Panacom, s.r.o.;"
         "Bezručova 8;35692871;s DPH\n")


def test_sentence_case_dialect_parses_including_the_double_spaced_amount():
    """This feed returned 0 rows: 'Cena v  Euro' (double space) mapped to nothing,
    so every row failed the value requirement and was quarantined."""
    r = faktury.parse(ARDAL, publisher_ico="30794536")[0]
    # "Identifikačné číslo faktúry" (the publisher's own key) wins over "Číslo
    # faktúry" (the supplier's number, which repeats across suppliers) — D-035b
    assert r["faktura_id"] == "01/2018"
    assert r["hodnota_eur"] == 228.0            # comma decimal, label says Euro
    assert r["dodavatel_ico"] == "35692871"     # bare "IČO", resolved per-file
    assert r["dodavatel_nazov"] == "Panacom, s.r.o."
    assert r["datum_dorucenia"] == "2018-01-02"
    assert r["zmluva_id"] == "128/2013"


def test_bare_ico_never_overrides_an_explicit_supplier_column():
    """A bare 'IČO' means the supplier in the ARDAL dialect but could mean the buyer
    elsewhere, so it is honoured per-file only when no explicit column exists."""
    both = "FakturaID;DodavatelICO;ICO;FakturaPlnenieHodnotaEur\nF1;11111111;99999999;5.0\n"
    assert faktury.parse(both)[0]["dodavatel_ico"] == "11111111"


def test_compact_yyyymmdd_dates_parse_but_stray_digits_do_not():
    """VDZ publishes '20120102'. A bare year or an amount must NOT become a date."""
    assert faktury._date("20120102") == "2012-01-02"
    assert faktury._date("2012") is None
    assert faktury._date("125") is None


def test_reused_invoice_numbers_are_kept_apart_not_dropped():
    """D-035: an invoice number is NOT unique per publisher — VDZ reuses e.g.
    '044/2013', which broke the primary key mid-load. A byte-identical row is a
    true source duplicate (keep one); the same number with different values is a
    distinct record (keep it, suffix the uid). Nothing is silently lost."""
    csv = ("cislo;dod_ico;suma;dorucenie\n"
           "044/2013;111;10,00;20130101\n"
           "044/2013;111;10,00;20130101\n"      # identical -> dropped
           "044/2013;222;99,00;20130205\n")     # different -> kept as #2
    rows = faktury.parse(csv, publisher_ico="31780204")
    uids = [r["faktura_uid"] for r in rows]
    assert uids == ["31780204|044/2013", "31780204|044/2013#2"]
    assert len(uids) == len(set(uids))
    assert {r["dodavatel_ico"] for r in rows} == {"111", "222"}


def test_dedupe_is_deterministic_so_a_reload_is_idempotent():
    csv = ("cislo;dod_ico;suma\n044/2013;111;10,00\n044/2013;222;99,00\n")
    a = [r["faktura_uid"] for r in faktury.parse(csv, publisher_ico="31780204")]
    b = [r["faktura_uid"] for r in faktury.parse(csv, publisher_ico="31780204")]
    assert a == b == ["31780204|044/2013", "31780204|044/2013#2"]


def test_publisher_identifier_beats_the_suppliers_invoice_number():
    """D-035b: ARDAL publishes both. The supplier's number repeats across
    suppliers and produced 97 synthetic '#n' uids on a live load; the publisher's
    own identifier is the natural key, so it wins when both are present."""
    two = ("Identifikačné číslo faktúry;Číslo faktúry;Cena v  Euro;IČO\n"
           "01/2018;170000076;228,00;35692871\n"
           "02/2018;170000076;100,00;35692871\n")
    rows = faktury.parse(two, publisher_ico="30794536")
    assert [r["faktura_id"] for r in rows] == ["01/2018", "02/2018"]
    assert all("#" not in r["faktura_uid"] for r in rows)   # no synthetic suffixes


def test_a_feed_with_one_id_column_is_unaffected_by_the_priority_rule():
    one = "Číslo faktúry;IČO dodávateľa;Hodnota fakturovaného plnenia\nF-9;111;5.0\n"
    assert faktury.parse(one, publisher_ico="x")[0]["faktura_id"] == "F-9"
    assert faktury.parse(TEXT)[0]["faktura_id"] == "2025/0211100106"   # ŠP unchanged


def test_dedupe_compares_the_source_row_not_only_mapped_fields():
    """D-037. Comparing only MAPPED fields called rows identical when they differed
    in a column we do not map — MIRRI has an `_id` counter, and 1,756 of 3,513 rows
    were dropped as 'duplicates' on a live load. Two rows are duplicates only if
    the SOURCE says so."""
    csv = ("_id,Identifikátor faktúry,IČO dodávateľa,Celková suma faktúry\n"
           "1,INV-1,36000001,500.00\n"
           "2,INV-1,36000001,500.00\n")      # differ ONLY in the unmapped _id
    rows = faktury.parse(csv, publisher_ico="50349287")
    assert len(rows) == 2, "rows differing in an unmapped column are not duplicates"
    assert rows[1]["faktura_uid"].endswith("#2")

    same = ("Identifikátor faktúry,IČO dodávateľa,Celková suma faktúry\n"
            "INV-1,36000001,500.00\nINV-1,36000001,500.00\n")
    assert len(faktury.parse(same, publisher_ico="x")) == 1   # truly identical


def test_sixth_dialect_slovak_lowercase_headers():
    """SAŽP (65 datasets) and MIRRI publish this shape."""
    csv = ('"identifikátor faktúry","názov objednávateľa","IČO objednávateľa",'
           '"IČO dodávateľa","celková suma faktúry","mena","dátum doručenia faktúry"\n'
           '"1240366","SAŽP","00626031","36000001","123,45","EUR","15.03.2020"\n')
    r = faktury.parse(csv)[0]
    assert r["faktura_id"] == "1240366"
    assert r["objednavatel_ico"] == "00626031" and r["dodavatel_ico"] == "36000001"
    assert r["hodnota_eur"] == 123.45 and r["datum_dorucenia"] == "2020-03-15"


def test_mojibake_headers_are_read_as_published():
    """MIRRI's export damages ľ into ž ('objednávateža'). The damage is in the
    source; we read it rather than pretend the column is absent."""
    csv = ("Identifikátor faktúry,IČO objednávateža,IČO dodávateža,Celková suma faktúry\n"
           "INV-9,50349287,36000002,42.00\n")
    r = faktury.parse(csv)[0]
    assert r["objednavatel_ico"] == "50349287" and r["dodavatel_ico"] == "36000002"


def test_concatenated_xml_documents_all_parse():
    """Ministerstvo obrany ships several XML documents in one file ('junk after
    document element'). Reading only the first would silently lose the rest."""
    xml = ('<?xml version="1.0"?><f><FakturaID>A1</FakturaID>'
           '<FakturaPlnenieHodnotaEur>5</FakturaPlnenieHodnotaEur></f>'
           '<?xml version="1.0"?><f><FakturaID>A2</FakturaID>'
           '<FakturaPlnenieHodnotaEur>7</FakturaPlnenieHodnotaEur></f>')
    assert [r["faktura_id"] for r in faktury.parse(xml)] == ["A1", "A2"]


def test_rdf_invoices_from_the_datagovsk_ontology():
    """PPA and Úrad MF SR both publish SAP-generated RDF. The id sits three levels
    down and the party IČOs live in rdf:about URIs, not in fields."""
    rdf = ('<?xml version="1.0"?><ns4:RDF '
           'xmlns:ns2="http://www.w3.org/ns/adms#" '
           'xmlns:ns3="https://data.gov.sk/def/ontology/legal-subject/" '
           'xmlns:ns4="http://www.w3.org/1999/02/22-rdf-syntax-ns#" '
           'xmlns:ns6="https://data.gov.sk/def/ontology/finance/" '
           'xmlns:ns7="http://www.w3.org/2004/02/skos/core#">'
           '<ns6:Invoice ns4:about="https://data.gov.sk/id/invoice/x">'
           '<ns2:identifier><ns2:Identifier><ns7:notation>2023/0101101051</ns7:notation>'
           '</ns2:Identifier></ns2:identifier>'
           '<ns6:orderer><ns3:LegalSubject ns4:about="https://data.gov.sk/id/legal-subject/00151742"/></ns6:orderer>'
           '<ns6:supplier><ns3:LegalSubject ns4:about="https://data.gov.sk/id/legal-subject/35697270"/></ns6:supplier>'
           '<ns6:amount>1234.56</ns6:amount><ns6:paymentDate>2023-01-18</ns6:paymentDate>'
           '</ns6:Invoice></ns4:RDF>')
    r = faktury.parse(rdf)[0]
    assert r["faktura_id"] == "2023/0101101051"
    assert r["objednavatel_ico"] == "00151742" and r["dodavatel_ico"] == "35697270"
    assert r["hodnota_eur"] == 1234.56 and r["datum_uhrady"] == "2023-01-18"


def test_malformed_publisher_xml_is_repaired_without_altering_content():
    """Ministerstvo obrany ships bare ampersands and control characters on top of
    concatenated documents — 'not well-formed (invalid token)' at a different line
    in every year. Repairing the escaping is reading the file as intended; an
    already-valid entity must NOT be double-escaped."""
    bad = ('<?xml version="1.0"?><f><FakturaID>A1</FakturaID>'
           '<PlneniePopis>Kov & spol</PlneniePopis>'
           '<FakturaPlnenieHodnotaEur>5</FakturaPlnenieHodnotaEur></f>'
           '<?xml version="1.0"?><f><FakturaID>A2</FakturaID>\x0b'
           '<FakturaPlnenieHodnotaEur>7</FakturaPlnenieHodnotaEur></f>')
    rows = faktury.parse(bad)
    assert [r["faktura_id"] for r in rows] == ["A1", "A2"]
    assert rows[0]["plnenie_popis"] == "Kov & spol"      # bare & read as text

    ok = ('<f><FakturaID>B1</FakturaID><PlneniePopis>A &amp; B</PlneniePopis>'
          '<FakturaPlnenieHodnotaEur>1</FakturaPlnenieHodnotaEur></f>')
    assert faktury.parse(ok)[0]["plnenie_popis"] == "A & B"   # not "A &amp; B"


MOSR = ('<faktury><obj><faktura>0144065998</faktura><datum>2024-01-03</datum>'
        '<obstaravatel>Akadémia OS SR Liptovský Mikuláš</obstaravatel>'
        '<dodavatel>FCC Slovensko, s.r.o.</dodavatel><ICO></ICO>'
        '<predmet>Zneškodnenie odpadu</predmet><datumv>2023-11-30</datumv>'
        '<cena>1308.43</cena><dph>1</dph><mena>EUR</mena><storno></storno>'
        '<ObjednavkaSAP>4533037895</ObjednavkaSAP>'
        '<FakturaSAP>0001002445</FakturaSAP></obj></faktury>')


def test_mosr_dph_is_a_flag_not_a_vat_amount():
    """Settled from live values: dph is '1' on every record, so `cena` is the
    total. Reading dph as a VAT amount and adding it would have inflated every
    figure for a €3.2bn ministry across 14 years."""
    r = faktury.parse(MOSR, uid_fallback="pub:x")[0]
    assert r["hodnota_eur"] == 1308.43
    assert r["s_dph"] is True


def test_mosr_publishes_no_payment_date_so_none_is_invented():
    """`datumv` (2023-11-30) runs EARLIER than `datum` (2024-01-03), so it is the
    supplier's issue date and `datum` the ministry-side receipt date. Neither is a
    payment date, and datum_uhrady must stay NULL."""
    r = faktury.parse(MOSR, uid_fallback="pub:x")[0]
    assert r["datum_dorucenia"] == "2024-01-03"
    assert r["datum_uhrady"] is None


def test_uid_falls_back_to_a_publisher_slug_not_a_shared_question_mark():
    """This feed's buyer is a SUB-UNIT with no IČO. A bare '?' prefix would let two
    publishers collide on the same invoice number."""
    r = faktury.parse(MOSR, uid_fallback=faktury._slug("Ministerstvo obrany SR"))[0]
    assert r["faktura_uid"] == "pub:ministerstvo-obrany-sr|0001002445"
    assert r["objednavatel_ico"] is None          # never stamped with the ministry's
    assert r["objednavatel_nazov"].startswith("Akadémia")


def test_one_dataset_never_overwrites_another(tmp_path):
    """D-038. Ministerstvo obrany numbers invoices PER YEAR (FakturaSAP =
    0001002445), so loading 2021 on top of 2014 destroyed 205,416 rows before this
    fix — reported as a successful load of 313,631 while the table grew by 108,215."""
    import duckdb
    c = duckdb.connect(":memory:")
    faktury.init_schema(c, ROOT / "schema" / "faktura_v0.sql")
    csv = "FakturaID;FakturaPlnenieHodnotaEur\n0001002445;100\n0001002446;200\n"
    faktury.sync_dataset(c, "https://x/2014.csv", fetcher=lambda u: csv)
    faktury.sync_dataset(c, "https://x/2021.csv", fetcher=lambda u: csv)
    assert c.execute("SELECT COUNT(*) FROM faktura").fetchone()[0] == 4


def test_reloading_the_same_dataset_replaces_rather_than_duplicates(tmp_path):
    import duckdb
    c = duckdb.connect(":memory:")
    faktury.init_schema(c, ROOT / "schema" / "faktura_v0.sql")
    csv = "FakturaID;FakturaPlnenieHodnotaEur\n0001002445;100\n0001002446;200\n"
    for _ in range(3):
        faktury.sync_dataset(c, "https://x/2014.csv", fetcher=lambda u: csv)
    assert c.execute("SELECT COUNT(*) FROM faktura").fetchone()[0] == 2
    # and the uids are stable across reloads
    a = [r[0] for r in c.execute("SELECT faktura_uid FROM faktura ORDER BY 1").fetchall()]
    faktury.sync_dataset(c, "https://x/2014.csv", fetcher=lambda u: csv)
    b = [r[0] for r in c.execute("SELECT faktura_uid FROM faktura ORDER BY 1").fetchall()]
    assert a == b
