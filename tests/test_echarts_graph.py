"""The Evidence Graph visual is built from the GraphAnswer, and every node it
draws can state where its number came from."""
from dashboard.echarts_graph import build_graph_option, CAT_ENTITY, CAT_CONTRACT

ANSWER = {
    "nodes": [
        {"id": "entity:1", "kind": "entity", "label": "ACME s.r.o.", "ico": "00011122",
         "esa2010": "11002", "provenance": "observed (RPO)"},
        {"id": "person:J N", "kind": "person", "label": "Jan Vzorak",
         "public_official": True, "nationality": "SK",
         "provenance": "observed (RPVS declaration)"},
    ],
    "edges": [
        {"src": "person:J N", "dst": "entity:1", "kind": "beneficial_owner"},
        {"kind": "state_contract", "crz_id": 9001, "subject": "IT services",
         "date_signed": "2022-05-01", "amount_total_eur": 8_000_000,
         "provenance": "observed (CRZ)"},
        {"kind": "state_contract", "crz_id": 9002, "subject": "small job",
         "date_signed": "2021-01-01", "amount_total_eur": 50_000,
         "provenance": "observed (CRZ)"},
    ],
    "signal": {"value": 2.5},
}


def test_builds_nodes_links_and_categories():
    opt = build_graph_option(ANSWER)
    s = opt["series"][0]
    names = [n["name"] for n in s["data"]]
    assert "ACME s.r.o." in names and "Jan Vzorak" in names
    assert any(n["name"].startswith("IT services") for n in s["data"])
    assert len(s["links"]) == 3            # 1 ownership + 2 contracts
    assert s["layout"] == "force"


def test_bigger_contract_gets_a_bigger_node():
    s = build_graph_option(ANSWER)["series"][0]
    big = next(n for n in s["data"] if n["name"].startswith("IT services"))
    small = next(n for n in s["data"] if n["name"].startswith("small job"))
    assert big["symbolSize"] > small["symbolSize"]
    root = next(n for n in s["data"] if n["category"] == CAT_ENTITY)
    assert root["symbolSize"] > big["symbolSize"]      # the firm stays the anchor


def test_every_node_can_state_its_provenance():
    s = build_graph_option(ANSWER)["series"][0]
    for n in s["data"]:
        assert "tooltip" in n and n["tooltip"]["formatter"]
    contract = next(n for n in s["data"] if n["category"] == CAT_CONTRACT)
    assert "CRZ" in contract["tooltip"]["formatter"]


def test_empty_answer_does_not_explode():
    s = build_graph_option({"nodes": [], "edges": []})["series"][0]
    assert s["data"] == [] and s["links"] == []


def test_legend_palette_matches_the_node_colours():
    """A legend that disagrees with the drawing is worse than no legend."""
    from dashboard.echarts_graph import PALETTE
    opt = build_graph_option(ANSWER)
    assert opt["color"] == PALETTE
    for n in opt["series"][0]["data"]:
        assert n["itemStyle"]["color"] == PALETTE[n["category"]]
    # the legend swatch reads the category, so pin the colour there too
    for i, cat in enumerate(opt["series"][0]["categories"]):
        assert cat["itemStyle"]["color"] == PALETTE[i]


def test_only_the_largest_edges_carry_a_label():
    """Labels on every edge crowd the centre; the rest stay hoverable."""
    opt = build_graph_option(ANSWER, label_top=1)
    labelled = [l for l in opt["series"][0]["links"] if l.get("label", {}).get("show")]
    assert len(labelled) == 1
    assert "8.00" in labelled[0]["label"]["formatter"]    # the €8M contract is first
