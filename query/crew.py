"""eSK run-time crew over the query tool layer.

Plain-language request (Slovak or English) -> a deterministic keyword planner
picks ONE read-only query tool -> the gated tool runs (amount gate, provenance and
neutral framing travel with the result) -> a template reporter drafts prose. Pure
stdlib + duckdb, deterministic and offline by default; the reporter is pluggable
for a model (the client's via MCP sampling, or local Gemma via Ollama) that only
PHRASES the payload and never invents numbers. No approval gate: every tool is
read-only, there is nothing to veto (revisit at S1 when writes/estimates appear).
"""
from __future__ import annotations

import json
import os
import re
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional

from query import esk_api as api
from query import graph_answer as ga

_ICO_RE = re.compile(r"\b\d{6,8}\b")
_STRIP = [r"kto vlastn\w*", r"who owns", r"vlastn\w*", r"majite\w*", r"owner of",
          r"owners? of", r"owner", r"z[aá]visl\w*", r"intenzit\w*", r"dependence",
          r"conflict of interest", r"konflikt z[aá]ujmov", r"zahrani\w*",
          r"foreign owner\w*", r"d[oô]kaz\w*", r"zmluv\w*", r"contracts?",
          r"evidence", r"data quality", r"kvalita d[aá]t", r"pokrytie",
          r"coverage", r"profil\w*", r"profile", r"uk[aá][zž]\w*", r"show me",
          r"\bof\b", r"\bpre\b", r"\bfor\b", r"state[- ]contract\w*",
          r"intensity", r"\btop\b", r"suppliers?", r"\bmost\b"]


@dataclass
class CrewPlan:
    tool: str
    args: Dict[str, Any] = field(default_factory=dict)
    note: str = ""


def _subject(request: str) -> Optional[str]:
    m = _ICO_RE.search(request or "")
    if m:
        return m.group(0)
    quoted = re.search(r'"([^"]+)"', request or "")
    if quoted:
        return quoted.group(1).strip()
    t = request or ""
    for w in _STRIP:
        t = re.sub(w, " ", t, flags=re.I)
    t = re.sub(r"\s+", " ", t).strip(" ?.,:;„“\"")
    return t or None


def plan(request: str) -> CrewPlan:
    """Deterministic SK/EN keyword planner: request -> one query tool. Unknown
    phrasing degrades to entity_profile (with a subject) or find_entity — never
    an error."""
    t = " " + (request or "").lower().strip() + " "
    subj = _subject(request or "")

    def has(*ws):
        return any(w in t for w in ws)

    if has(" data quality", " kvalita dát", " kvalita dat", " pokrytie",
           " coverage", " exclusions", " koľko firiem", " kolko firiem"):
        return CrewPlan("data_quality", {}, "coverage & exclusions")
    if has(" konflikt", " conflict of interest", " coi ", " verejný činiteľ",
           " verejny cinitel", " stret záujmov", " stret zaujmov"):
        return CrewPlan("owner_public_role", {"top_n": 25}, "owner / public-office overlap")
    if has(" zahranič", " zahranic", " foreign own", " cudzí vlastník",
           " cudzi vlastnik", " foreign owner"):
        return CrewPlan("foreign_owners", {"top_n": 20}, "foreign-owned suppliers")
    if has(" kto vlastní", " kto vlastni", " who owns", " vlastník", " vlastnik",
           " majiteľ", " majitel", " owner", " owns ", " ownership"):
        return CrewPlan("owner_chain", {"q": subj or ""}, "owner chain")
    if has(" dôkaz", " dokaz", " zmluvy", " zmluv ", " evidence", " contracts"):
        return CrewPlan("contract_evidence", {"q": subj or ""}, "contract evidence")
    if has(" závislosť", " zavislost", " intenzit", " intensity", " dependence",
           " ranked", " state-contract", " state contract", " najviac zákaziek",
           " najviac zakaziek", " top dodávatel", " top dodavatel", " top supplier",
           " top state supplier", " most dependent", " most state-dependent",
           " najzávislejš", " najzavislejs", " flag bucket"):
        bucket = "flag" if has(" flag", " shell", " podozri", " dormant") else "ranked"
        return CrewPlan("state_dependence", {"bucket": bucket, "top_n": 15},
                        f"state-contract intensity ({bucket})")
    if has(" viacer", " naprieč", " napriec", " cross-body", " several public",
           " multiple public", " viac úradov", " viac uradov", " viac orgánov",
           " viac organov"):
        return CrewPlan("cross_body_suppliers", {"min_bodies": 3, "top_n": 20},
                        "suppliers paid by several public bodies")
    if has(" zaplat", " uhrad", " faktúr", " faktur", " platb", " paid",
           " payment", " invoice", " koľko dostal", " kolko dostal",
           " koľko dostala", " kolko dostala"):
        return CrewPlan("supplier_payments", {"q": subj or ""},
                        "realised payments to a supplier")
    if subj:
        return CrewPlan("entity_profile", {"q": subj}, "entity profile")
    return CrewPlan("find_entity", {"q": (request or "").strip()}, "entity search")


_DISPATCH = {"find_entity": api.find_entity, "entity_profile": api.entity_profile,
             "state_dependence": api.state_dependence, "owner_chain": api.owner_chain,
             "owner_public_role": api.owner_public_role, "foreign_owners": api.foreign_owners,
             "data_quality": api.data_quality}


def _call(tool: str, args: Dict[str, Any], conn=None) -> Dict[str, Any]:
    if tool == "contract_evidence":
        q = str(args.get("q", "")).strip()
        if q.isdigit() and len(q) > 8:                    # an entity_id
            return api.contract_evidence(int(q), conn=conn)
        fe = api.find_entity(q, conn=conn)
        if not fe.get("nodes"):
            return fe                                     # error / no match payload
        return api.contract_evidence(fe["nodes"][0]["entity_id"], conn=conn)
    fn = _DISPATCH.get(tool)
    if fn is None:
        return {"error": f"Unknown tool '{tool}'.", "disclaimer": ga.DISCLAIMER}
    return fn(conn=conn, **args)


def _fmt_eur(v: Any) -> str:
    try:
        return f"€{float(v) / 1e6:,.1f}M"
    except (TypeError, ValueError):
        return "n/a"


def template_report(payload: Dict[str, Any]) -> str:
    """Deterministic reporter — works with no model. Draws no conclusions."""
    if "error" in payload:
        return f"eSK crew — no answer: {payload['error']}"
    k = payload.get("answer_kind")
    if k == "entity_profile":
        n = payload["nodes"][0]
        sig, ow, g = (payload.get("signal", {}), payload.get("owners", {}),
                      payload.get("gate", {}))
        parts = [f"eSK — {n['label']} (IČO {n.get('ico')}, ESA {n.get('esa2010')})."]
        if sig.get("value") is not None:
            parts.append(f"State-contract intensity {sig['value']}x — ORDINAL "
                         "(contract ≠ payment), not a share of the firm's business.")
        else:
            parts.append("No dependence figure (no resolved turnover / below floor).")
        owner_bits = (", incl. a public official" if ow.get("any_public_official")
                      else "") + (", foreign-owned" if ow.get("any_foreign") else "")
        parts.append(f"{ow.get('count', 0)} current beneficial owner(s){owner_bits}.")
        parts.append(f"{g.get('contracts_shown', 0)} trusted contracts shown, "
                     f"{g.get('contracts_excluded_untrusted', 0)} excluded by the "
                     "amount gate.")
        parts.append("Review with the CRZ evidence.")
        return " ".join(parts)
    if k == "find_entity":
        return (f"eSK — {len(payload.get('nodes', []))} candidate(s) for "
                f"'{payload.get('question')}'. Identity is inferred (confidence < 1.0).")
    if k == "owner_chain":
        if payload.get("direction") == "firm_to_owners":
            ppl = [x["label"] for x in payload["nodes"] if x["kind"] == "person"]
            return (f"eSK — owners of {payload.get('question')}: "
                    f"{', '.join(ppl) or 'none on record'}. RPVS declaration; "
                    "DOB withheld.")
        firms = [x["label"] for x in payload["nodes"] if x["kind"] == "entity"]
        return (f"eSK — firms linked to '{payload.get('question')}': "
                f"{', '.join(firms) or 'none resolved'}. A shared name is not a "
                "shared person (confidence < 1.0).")
    if k == "owner_public_role":
        return (f"eSK — {len(payload.get('flags', []))} firms whose current "
                "beneficial owner also holds public office (review items with "
                "evidence).")
    if k == "foreign_owners":
        return (f"eSK — {len(payload.get('flags', []))} state suppliers with a "
                "non-Slovak beneficial owner. A neutral transparency fact.")
    if k == "state_dependence":
        rk = payload.get("ranked", [])
        top = "; ".join(f"{r['name']} {r['intensity_x']}x" for r in rk[:5])
        return (f"eSK — top state-contract intensity: {top or 'none'}. Ordinal "
                "(contract ≠ payment).")
    if k == "contract_evidence":
        g = payload.get("gate", {})
        return (f"eSK — {g.get('contracts_shown', len(payload.get('edges', [])))} "
                f"trusted contracts, {g.get('contracts_excluded_untrusted', 0)} "
                "excluded by the amount gate. Each carries its CRZ source_url.")
    if k == "data_quality":
        s = payload.get("signal", {})
        return (f"eSK coverage — entities {s.get('entities')}, amount flags "
                f"{s.get('amount_flags')}, dependence buckets "
                f"{s.get('dependence_buckets')}. Gaps reported by design.")
    return "eSK crew — result ready."


def make_llm_reporter(model_call: Callable[[str], Optional[str]]
                      ) -> Callable[[Dict[str, Any]], str]:
    """Reporter that narrates a gated GraphAnswer via model_call(prompt)->str|None.
    Numbers come from the payload (graph_answer.narration_prompt); the model only
    phrases them. Falls back to template_report on ANY failure."""
    def reporter(payload: Dict[str, Any]) -> str:
        try:
            out = model_call(ga.narration_prompt(payload))
            if out and out.strip():
                return out.strip()
        except Exception:
            pass
        return template_report(payload)
    return reporter


def gemma_model_call(prompt: str, model: Optional[str] = None,
                     temperature: float = 0.2, max_tokens: int = 500
                     ) -> Optional[str]:
    """Local Gemma via Ollama. Returns None if the endpoint is
    down — the reporter reads that as 'fall back to deterministic'."""
    model = model or os.environ.get("ESK_OLLAMA_MODEL", "gemma2")
    host = os.environ.get("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
    try:
        body = json.dumps({"model": model, "prompt": prompt, "stream": False,
                           "options": {"temperature": temperature,
                                       "num_predict": max_tokens}}).encode("utf-8")
        req = urllib.request.Request(host + "/api/generate", data=body,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=90) as r:
            return json.loads(r.read().decode("utf-8")).get("response")
    except Exception:
        return None


@dataclass
class CrewResult:
    request: str
    plan: Dict[str, Any]
    tool: str
    gate_ok: bool
    report: str
    stages: list
    payload: Dict[str, Any]

    def as_dict(self) -> Dict[str, Any]:
        return {"request": self.request, "plan": self.plan, "tool": self.tool,
                "gate_ok": self.gate_ok, "report": self.report,
                "stages": self.stages, "disclaimer": ga.DISCLAIMER}


def run_crew(request: str, *, conn=None,
             planner: Optional[Callable[[str], CrewPlan]] = None,
             reporter: Optional[Callable[[Dict[str, Any]], str]] = None
             ) -> CrewResult:
    """Thread a plain-language request through planner -> gated tool -> reporter."""
    stages = []
    p = (planner or plan)(request)
    stages.append(f"planner: {p.note} -> {p.tool}")
    payload = _call(p.tool, p.args, conn=conn)
    gate_ok = "error" not in payload
    stages.append("query: " + ("ok" if gate_ok else "refused"))
    report = (reporter or template_report)(payload)
    stages.append("report: drafted")
    return CrewResult(request, {"tool": p.tool, "args": p.args, "note": p.note},
                      p.tool, gate_ok, report, stages, payload)


if __name__ == "__main__":
    import sys
    q = " ".join(sys.argv[1:]) or "kto vlastní 00000000"
    res = run_crew(q)
    print("REQUEST:", res.request)
    print("PLAN   :", res.plan["note"], "->", res.tool)
    print("STAGES :", " | ".join(res.stages))
    print("REPORT :", res.report)
