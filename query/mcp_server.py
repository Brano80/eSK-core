#!/usr/bin/env python3
"""eSK MCP server — a thin stdio shim over `query.esk_api`.

Run:      python -m query.mcp_server        (from the repo root)
Requires: pip install "mcp[cli]"            (the tool layer stays pure stdlib+duckdb)

All tools are READ-ONLY. The guardrails live in esk_api / graph_answer and
cannot be bypassed here: every value-weighted figure passes the amount gate,
every payload carries provenance and the disclaimer, state-contract
'intensity' is labeled ordinal (contract != payment), and person payloads never
carry a date of birth (GDPR minimization).
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any, Dict, Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    from mcp.server.fastmcp import FastMCP, Context
    from mcp import types
except ImportError:
    raise SystemExit('The MCP SDK is required to serve eSK over MCP:\n'
                     '    pip install "mcp[cli]"\n'
                     '(query.esk_api works without it — this shim is the only '
                     'dependent file.)')

from query import esk_api as api
from query import graph_answer as ga

mcp = FastMCP("esk_mcp")
_RO = {"readOnlyHint": True, "destructiveHint": False,
       "idempotentHint": True, "openWorldHint": False}


def _dump(payload: Dict[str, Any]) -> str:
    return json.dumps(payload, indent=1, default=str, ensure_ascii=False)


@mcp.tool(name="esk_find_entity",
          annotations={"title": "Resolve a firm by name / IČO / id", **_RO})
def esk_find_entity(q: str) -> str:
    """Resolve a company name, 8-digit IČO, or entity_id to candidate entity nodes
    (with resolution status; identity is inferred, confidence < 1.0). Returns a
    GraphAnswer JSON with `nodes`."""
    return _dump(api.find_entity(q))


@mcp.tool(name="esk_entity_profile",
          annotations={"title": "Full entity graph (facts, intensity, owners, "
                                "contracts)", **_RO})
def esk_entity_profile(q: str, max_evidence: int = 10,
                          max_owners: int = 25) -> str:
    """The flagship: one entity as a graph — RPO facts, state-contract INTENSITY
    (ordinal ranking on SIGNED contracts, NOT a payment share), beneficial owners
    (RPVS declaration; DOB withheld), and top contracts (amount-gated) with CRZ
    source_urls. Returns a GraphAnswer JSON."""
    return _dump(api.entity_profile(q, max_evidence=max_evidence,
                                    max_owners=max_owners))


@mcp.tool(name="esk_contract_evidence",
          annotations={"title": "A firm's state contracts (amount-gated)", **_RO})
def esk_contract_evidence(entity_id: int, limit: int = 15) -> str:
    """The drilldown: state contracts resolved to an entity via the graph, only
    those passing the amount gate, each edge carrying its CRZ source_url. Reports
    how many were excluded as untrusted. Returns a GraphAnswer JSON."""
    return _dump(api.contract_evidence(entity_id, limit=limit))


@mcp.tool(name="esk_state_dependence",
          annotations={"title": "Ranked state-contract intensity", **_RO})
def esk_state_dependence(bucket: str = "ranked", top_n: int = 15) -> str:
    """Firms ranked by state-contract INTENSITY (ordinal; contract != payment), or
    the 'flag' review bucket (low recent turnover + large lifetime state value —
    a data pattern to examine). Returns a GraphAnswer JSON with `ranked`."""
    return _dump(api.state_dependence(bucket=bucket, top_n=top_n))


@mcp.tool(name="esk_owner_chain",
          annotations={"title": "Owners of a firm / firms of a person", **_RO})
def esk_owner_chain(q: str) -> str:
    """Beneficial owners of a firm, or the firms a person owns — whichever `q`
    resolves to (numeric → firm; text → person first, then firm name). Homonym
    caveat attached; DOB withheld. Returns a GraphAnswer JSON."""
    return _dump(api.owner_chain(q))


@mcp.tool(name="esk_owner_public_role",
          annotations={"title": "Owner / public-office overlap", **_RO})
def esk_owner_public_role(top_n: int = 25) -> str:
    """Private state suppliers whose current beneficial owner ALSO holds public
    office — an ownership-transparency overlap, returned as review items with
    evidence (publicly-owned firms are excluded upstream). GraphAnswer JSON."""
    return _dump(api.owner_public_role(top_n=top_n))


@mcp.tool(name="esk_foreign_owners",
          annotations={"title": "Foreign-owned state suppliers", **_RO})
def esk_foreign_owners(top_n: int = 20) -> str:
    """State suppliers whose current beneficial owner's nationality is not Slovak —
    a neutral transparency fact. Returns a GraphAnswer JSON."""
    return _dump(api.foreign_owners(top_n=top_n))


@mcp.tool(name="esk_supplier_payments",
          annotations={"title": "What a supplier was actually PAID", **_RO})
def esk_supplier_payments(q: str, max_bodies: int = 15) -> str:
    """Realised payments to a supplier from § 5b invoices, broken down by public
    body. Supplier-level because per-payment contract linkage is only ~16 %
    reliable; here the euro figure is exact. Coverage is PARTIAL (loaded feeds
    only) and travels in the payload. Returns a GraphAnswer JSON."""
    return _dump(api.supplier_payments(q, max_bodies=max_bodies))


@mcp.tool(name="esk_cross_body_suppliers",
          annotations={"title": "Suppliers paid by several public bodies", **_RO})
def esk_cross_body_suppliers(min_bodies: int = 3, top_n: int = 20) -> str:
    """Firms invoicing several public bodies — a cross-register view no single
    register provides. A structural fact, not a signal about any party. JSON."""
    return _dump(api.cross_body_suppliers(min_bodies=min_bodies, top_n=top_n))


@mcp.tool(name="esk_data_quality",
          annotations={"title": "Coverage & exclusions (the honesty tool)", **_RO})
def esk_data_quality() -> str:
    """The honesty tool: amount-gate flag counts, dependence buckets, ER coverage,
    revenue-map coverage — the twin's own gaps and exclusions on demand. JSON."""
    return _dump(api.data_quality())


@mcp.tool(name="esk_narrate",
          annotations={"title": "Narrate a result via the client's model", **_RO})
async def esk_narrate(ctx: Context, tool: str = "entity_profile",
                         q: Optional[str] = None) -> str:
    """Run one query tool and narrate its GraphAnswer in plain prose using the
    CLIENT's own model via MCP sampling — eSK ships no model. Numbers stay
    authoritative (from the gated tool); the borrowed model only phrases them and
    is instructed to invent nothing and draw no conclusions. `tool` in
    {entity_profile, find_entity, owner_chain, contract_evidence, state_dependence,
    owner_public_role, foreign_owners, data_quality}. Falls back to the numeric payload
    with a `narrative_unavailable` note if the client has no sampling."""
    fn = {"entity_profile": lambda: api.entity_profile(q),
          "find_entity": lambda: api.find_entity(q),
          "owner_chain": lambda: api.owner_chain(q),
          "contract_evidence": lambda: api.contract_evidence(int(q)),
          "state_dependence": lambda: api.state_dependence(q or "ranked"),
          "owner_public_role": api.owner_public_role,
          "foreign_owners": api.foreign_owners,
          "data_quality": api.data_quality}.get(tool)
    if fn is None:
        return _dump({"error": f"Unknown tool '{tool}'.", "disclaimer": ga.DISCLAIMER})
    try:
        payload = fn()
    except Exception as exc:            # e.g. non-numeric q -> int() outside public()
        return _dump({"error": f"Bad request for '{tool}': {exc}",
                      "disclaimer": ga.DISCLAIMER})
    prompt = ga.narration_prompt(payload)
    try:
        msg = await ctx.session.create_message(
            messages=[types.SamplingMessage(
                role="user", content=types.TextContent(type="text", text=prompt))],
            max_tokens=400)
        content = getattr(msg, "content", None)
        payload["narrative"] = getattr(content, "text", str(content))
    except Exception as exc:                             # client without sampling
        payload["narrative_unavailable"] = (
            "This client does not support MCP sampling; numbers returned without "
            "narration (%s)." % type(exc).__name__)
    return _dump(payload)


@mcp.tool(name="esk_crew",
          annotations={"title": "Ask eSK in plain language (SK/EN)", **_RO})
def esk_crew(request: str) -> str:
    """Plain-language entry (Slovak or English): a deterministic planner routes the
    request to ONE read-only query tool, runs it (gated), and returns a template
    report plus the full GraphAnswer. Recognises owner questions ('kto vlastní …' /
    'who owns …'), dependence / intensity, conflict-of-interest, foreign ownership,
    contract evidence, data-quality, or a bare entity name / IČO. Returns JSON
    {request, plan, tool, gate_ok, report, stages, disclaimer}."""
    from query.crew import run_crew
    return _dump(run_crew(request).as_dict())


if __name__ == "__main__":
    mcp.run()
