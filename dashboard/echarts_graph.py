"""Turn a GraphAnswer into an ECharts force-graph option (pure, testable).

Kept free of Streamlit so the shape of the visual is unit-testable: given an
`entity_profile` answer, this returns the ECharts option dict the UI renders.
Node size encodes value (contract amount), colour encodes kind, and every node
carries a tooltip with its provenance — the visual never shows a figure whose
origin the hover cannot state.
"""
from __future__ import annotations

import math
from typing import Any, Dict

CAT_ENTITY, CAT_OWNER, CAT_CONTRACT = 0, 1, 2
PALETTE = ["#378ADD", "#1D9E75", "#D85A30"]          # entity / owner / contract
# the colour lives on the CATEGORY, so the legend swatch and the node can never
# disagree — a legend that contradicts the drawing costs more trust than it adds
CATEGORIES = [{"name": "firma", "itemStyle": {"color": PALETTE[0]}},
              {"name": "vlastník", "itemStyle": {"color": PALETTE[1]}},
              {"name": "zmluva", "itemStyle": {"color": PALETTE[2]}}]


def _size(amount_eur: float | None, lo: int = 14, hi: int = 46) -> int:
    """Area-proportional-ish sizing: sqrt keeps big contracts from swamping."""
    if not amount_eur or amount_eur <= 0:
        return lo
    return int(min(hi, lo + math.sqrt(amount_eur / 1e6) * 4))


def _eur(v: float | None) -> str:
    if not v:
        return "n/a"
    return f"€{v/1e6:,.2f} M" if v >= 1e5 else f"€{v:,.0f}"


def build_graph_option(answer: Dict[str, Any], max_contracts: int = 8,
                       max_owners: int = 8, label_top: int = 5) -> Dict[str, Any]:
    """ECharts option for one entity_profile GraphAnswer."""
    nodes, links = [], []
    ents = [n for n in answer.get("nodes", []) if n.get("kind") == "entity"]
    if not ents:
        return {"series": [{"type": "graph", "data": [], "links": []}]}
    root = ents[0]
    sig = answer.get("signal") or {}
    root_name = str(root.get("label") or "?")
    nodes.append({
        "name": root_name, "category": CAT_ENTITY, "symbolSize": 62,
        "itemStyle": {"color": PALETTE[CAT_ENTITY]},
        "label": {"show": True, "fontSize": 13},
        "tooltip": {"formatter":
                    f"<b>{root_name}</b><br/>IČO {root.get('ico') or '?'}"
                    f"<br/>ESA {root.get('esa2010') or '?'}"
                    f"<br/>intenzita {sig.get('value') if sig.get('value') is not None else '—'}×"
                    f"<br/><i>{root.get('provenance', '')}</i>"},
    })

    for p in [n for n in answer.get("nodes", []) if n.get("kind") == "person"][:max_owners]:
        nm = str(p.get("label") or "?")
        if nm == root_name:
            continue
        role = "verejná funkcia" if p.get("public_official") else ""
        nodes.append({
            "name": nm, "category": CAT_OWNER, "symbolSize": 26,
            "itemStyle": {"color": PALETTE[CAT_OWNER]},
            "tooltip": {"formatter":
                        f"<b>{nm}</b><br/>konečný užívateľ výhod"
                        f"<br/>{p.get('nationality') or ''} {role}"
                        f"<br/><i>{p.get('provenance', '')}</i>"},
        })
        links.append({"source": nm, "target": root_name,
                      "lineStyle": {"width": 2, "type": "dashed",
                                    "color": PALETTE[CAT_OWNER]},
                      "label": {"show": False}})

    contracts = [e for e in answer.get("edges", [])
                 if e.get("kind") == "state_contract"][:max_contracts]
    for i, e in enumerate(contracts):
        amt = e.get("amount_total_eur")
        subj = (str(e.get("subject") or "zmluva")).strip()[:38] or "zmluva"
        nm = f"{subj} · {e.get('crz_id')}"
        nodes.append({
            "name": nm, "category": CAT_CONTRACT, "symbolSize": _size(amt),
            "itemStyle": {"color": PALETTE[CAT_CONTRACT]},
            "label": {"show": False},
            "tooltip": {"formatter":
                        f"<b>{subj}</b><br/>{_eur(amt)}"
                        f"<br/>podpis {e.get('date_signed') or '?'}"
                        f"<br/>CRZ {e.get('crz_id')}"
                        f"<br/><i>{e.get('provenance', '')}</i>"},
        })
        links.append({"source": root_name, "target": nm,
                      "lineStyle": {"width": 1.4, "color": "#B4B2A9"},
                      "label": {"show": i < label_top, "formatter": _eur(amt),
                                "fontSize": 10, "color": "#5F5E5A"}})

    return {
        "backgroundColor": "transparent",
        "color": PALETTE,
        "tooltip": {"trigger": "item", "confine": True},
        "legend": [{"data": [c["name"] for c in CATEGORIES], "bottom": 0,
                    "textStyle": {"fontSize": 11}}],
        "animationDuration": 700,
        "series": [{
            "type": "graph", "layout": "force", "roam": True, "draggable": True,
            "categories": CATEGORIES, "data": nodes, "links": links,
            "label": {"position": "right", "fontSize": 11},
            "emphasis": {"focus": "adjacency",
                         "label": {"show": True, "fontWeight": "bold"}},
            "force": {"repulsion": 320, "edgeLength": [70, 160], "gravity": 0.07},
            "lineStyle": {"curveness": 0.08, "opacity": 0.85},
        }],
    }
