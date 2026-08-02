"""The budget connector — turns rozpocet.sk JSON into expenditure rows.

The load-bearing test is the convention guard: the register hands two unlabelled
rows per chapter (revenue, expenditure) and the connector must decide which is
which by anchoring to an independent total, never by assuming an order or a size.
"""
import pytest

from connectors import rozpocet as rz

# real captured shape (2025/12): row[0] = revenue, row[1] = expenditure. VPS (48)
# is the trap — its revenue (23.9bn) dwarfs its expenditure (5.2bn), so any
# "bigger row = expenditure" rule would mislabel it.
CHAPTERS = """{"payload":{
 "11":[{"kodOrganizacie":"11","nazovOrganizacie":"Ministerstvo obrany SR","rok":2025,"mesiac":12,"hodnoty":{"SCHVALENY":5046620,"SKUTOCNOST":24430548.94,"UPRAVENY":5046620}},
       {"kodOrganizacie":"11","nazovOrganizacie":"Ministerstvo obrany SR","rok":2025,"mesiac":12,"hodnoty":{"SCHVALENY":2775719654,"SKUTOCNOST":2750433389.44,"UPRAVENY":2750955552.78}}],
 "48":[{"kodOrganizacie":"48","nazovOrganizacie":"Všeobecná pokladničná správa","rok":2025,"mesiac":12,"hodnoty":{"SCHVALENY":24880751386,"SKUTOCNOST":23947801554.04,"UPRAVENY":25644986100.93}},
       {"kodOrganizacie":"48","nazovOrganizacie":"Všeobecná pokladničná správa","rok":2025,"mesiac":12,"hodnoty":{"SCHVALENY":7722447989,"SKUTOCNOST":5170978623.59,"UPRAVENY":5841320080.12}}]
},"success":true}"""

SPOLU_V = """{"payload":[{"kodOrganizacie":"0","nazovOrganizacie":"Štátny rozpočet","hodnoty":{"SCHVALENY":33899538438,"SKUTOCNOST":7921411013.03,"UPRAVENY":34451622743.76}}],"success":true}"""
# SpoluV actual here = 2750433389.44 + 5170978623.59 = 7921412012.99 (the two chapters' expenditure)


def test_total_expenditure_reads_the_spoluv_actual():
    assert rz.total_expenditure(SPOLU_V) == 7921411013.03


def test_expenditure_row_is_chosen_by_the_independent_total_not_by_size():
    spolu = 2750433389.44 + 5170978623.59
    rows = {r["chapter_code"]: r["expenditure_actual"]
            for r in rz.parse_chapters(CHAPTERS, spolu)}
    assert rows == {"11": 2750433389.44, "48": 5170978623.59}
    # VPS proves it picked by convention, not magnitude: its revenue row (23.9bn)
    # is larger than its expenditure row (5.2bn) yet expenditure was chosen.


def test_a_layout_it_cannot_anchor_is_refused_not_mislabelled():
    with pytest.raises(ValueError, match="expenditure row cannot be identified"):
        rz.parse_chapters(CHAPTERS, 999.0)


def test_missing_anchor_refuses_rather_than_guessing_order():
    with pytest.raises(ValueError, match="anchor"):
        rz.parse_chapters(CHAPTERS, None)


def test_fetch_year_never_touches_the_network_in_tests():
    """The fetcher is injectable; a test that hits rozpocet.sk is not a test."""
    def fake(url):
        return SPOLU_V if "SpoluV" in url else CHAPTERS
    rows = rz.fetch_year(2025, 12, fetcher=fake)
    assert {r["chapter_code"] for r in rows} == {"11", "48"}
    assert all(r["expenditure_actual"] is not None for r in rows)


ORG_TREE = """{"payload":{"kod":"0","nazov":"Verejná správa","podurovne":[
  {"kod":"15","nazov":"Ministerstvo financií SR","podurovne":[
     {"kod":"9001","nazov":"DataCentrum","podurovne":[]},
     {"kod":"9002","nazov":"Štátna pokladnica","podurovne":[]}]},
  {"kod":"18","nazov":"Ministerstvo životného prostredia SR","podurovne":[
     {"kod":"9101","nazov":"Slovenská agentúra životného prostredia","podurovne":[]}]}
]},"success":true}"""


def test_org_tree_rolls_sub_orgs_up_to_their_chapter():
    rows = rz.parse_org_tree(ORG_TREE, {"15", "18", "11"})
    by_org = {r["org_name"]: r["chapter_code"] for r in rows}
    assert by_org["DataCentrum"] == "15"           # sub-org → its ministry's chapter
    assert by_org["Štátna pokladnica"] == "15"
    assert by_org["Slovenská agentúra životného prostredia"] == "18"
    assert by_org["Ministerstvo financií SR"] == "15"   # the chapter itself, too


def test_org_tree_ignores_codes_that_are_not_budget_chapters():
    """A sub-org whose internal kod happens to look like nothing in the chapter set
    still inherits its ancestor chapter, never becomes its own."""
    rows = rz.parse_org_tree(ORG_TREE, {"15", "18"})
    assert all(r["chapter_code"] in {"15", "18"} for r in rows)


def test_purchasable_fetch_pulls_goods_services_and_capital_per_chapter():
    """M1: the EKV split. Two calls per chapter (630 goods/services, 700 capital);
    the fetcher is injectable so no network."""
    def fake(url):
        # url carries the chapter and the EKV class (the bug here before: the
        # ternary tested a truthy literal, not membership — dead logic)
        val = "0"
        if "EKV=700" in url:
            val = "640139308.67"
        elif "EKV=630" in url:
            val = "556810669.2"
        return ('{"payload":[{"kodOrganizacie":"11","hodnoty":'
                '{"SCHVALENY":1,"SKUTOCNOST":%s,"UPRAVENY":1}}],"success":true}' % val)
    out = rz.fetch_purchasable(["11"], 2023, 12, fetcher=fake)
    assert out["11"]["goods_services"] == 556810669.2
    assert out["11"]["capital"] == 640139308.67


def test_chapter_ekv_url_targets_the_summary_endpoint():
    u = rz.chapter_ekv_url("11", 2023, 12, "630")
    assert "rozpocetSumarVSOrg/11/2023/12" in u and "EKV=630" in u
