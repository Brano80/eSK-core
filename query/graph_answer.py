"""eSK GraphAnswer — the answer contract + the query-layer guardrails.

Every answer that leaves the query layer is a GRAPH (entity/person nodes +
contract/ownership edges) plus:
  * the DISCLAIMER (what the model is, and what its figures mean),
  * PROVENANCE on every figure (observed / derived / ...),
  * the AMOUNT-GATE result (garbage CRZ amounts filtered; how many excluded),
  * ordinal labeling of state-contract 'intensity' (contract != payment),
  * evidence edges carrying the CRZ source_url, for a human to examine.

Guardrails live HERE (and in mcp_api) so no transport can bypass them. Nothing
here generates numbers; a model narrates via `narration_prompt` using ONLY the
payload. GDPR: person nodes surface name + public-role flag; the date of birth is
a disambiguator held internally and is NEVER emitted (data minimization).
"""
from __future__ import annotations

import functools
import json
from typing import Any, Callable, Dict, List, Optional

DISCLAIMER = (
    "eSK is a consistency-gated model of Slovakia's public economic and financial "
    "registers. Every figure carries its provenance. State-contract 'intensity' is "
    "an ORDINAL ranking on SIGNED contract values (a contract is not a payment), "
    "not a share of a firm's business. Ownership is a legal declaration; "
    "cross-source identity links carry a confidence and are never asserted as "
    "fact. Signals are review items with evidence for a human to examine — the "
    "model draws no conclusions about any party.")

ORDINAL_NOTE = (
    "Ordinal 'intensity' = trusted state contracts SIGNED in the firm's "
    "turnover-years / net turnover over those years. A contract is a commitment, "
    "not a realised payment, so this ranks exposure — it is NOT a '% of business "
    "from the state'. A true share needs the faktúry/objednávky payment layer.")


class ToolError(Exception):
    """User-facing tool failure; the message must be actionable."""

    def __init__(self, message: str, extra: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.extra = extra or {}


def public(fn: Callable) -> Callable:
    """Boundary decorator: a ToolError (or a DB access error) becomes an error
    PAYLOAD carrying the disclaimer — never a traceback, never ungated data."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ToolError as e:
            payload = {"error": str(e), "disclaimer": DISCLAIMER}
            payload.update(e.extra)
            return payload
        except Exception as e:                          # noqa: BLE001
            name = type(e).__name__
            return {"error": f"eSK query failed ({name}): {e}. If a table is "
                             "missing, build it (see scripts/); if the DB is "
                             "write-locked, a sync is running — retry after it "
                             "finishes.", "disclaimer": DISCLAIMER}
    return wrapper


def crz_url(crz_id: Any) -> str:
    return f"https://www.crz.gov.sk/zmluva/{crz_id}/"


def entity_node(entity_id: Any, name: Any, ico: Any,
                terminated: Any = None, esa: Any = None) -> Dict[str, Any]:
    return {"id": f"entity:{entity_id}", "kind": "entity", "entity_id": entity_id,
            "label": name, "ico": ico, "esa2010": esa,
            "terminated": str(terminated) if terminated else None,
            "provenance": "observed (RPO)"}


def person_node(meno: Any, priezvisko: Any, public_official: Any = None,
                nationality: Any = None) -> Dict[str, Any]:
    # GDPR minimization: name + public-role + nationality only; NO date of birth.
    # NOTE: id keys on the full name, so two DISTINCT people who share a name
    # merge into one node within a single answer (the homonym caveat flags it).
    # The real fix is person_entity integration (confidence-scored identity).
    full = " ".join(p for p in (meno, priezvisko) if p)
    return {"id": f"person:{full}", "kind": "person", "label": full,
            "public_official": bool(public_official) if public_official is not None
                               else None,
            "nationality": nationality, "provenance": "observed (RPVS declaration)"}


def ownership_edge(person_id: str, entity_id: Any) -> Dict[str, Any]:
    return {"src": person_id, "dst": f"entity:{entity_id}", "kind": "beneficial_owner",
            "provenance": "observed (RPVS)", "join": "ico_exact",
            "note": "beneficial ownership is a legal declaration in RPVS"}


def contract_edge(entity_id: Any, crz_id: Any, subject: Any, date_signed: Any,
                  amount: Any, flag: Any) -> Dict[str, Any]:
    return {"src": f"entity:{entity_id}", "dst": f"contract:{crz_id}",
            "kind": "state_contract", "crz_id": crz_id, "subject": subject,
            "date_signed": str(date_signed) if date_signed else None,
            "amount_total_eur": amount, "amount_flag": flag,
            "provenance": "observed (CRZ)", "source_url": crz_url(crz_id)}


def answer(kind: str, question: Any, **parts: Any) -> Dict[str, Any]:
    """Assemble a GraphAnswer with the disclaimer and standing caveats."""
    out: Dict[str, Any] = {"disclaimer": DISCLAIMER, "answer_kind": kind,
                           "question": question}
    out.update(parts)
    out.setdefault("caveats", [])
    return out


def narration_prompt(payload: Dict[str, Any]) -> str:
    """Build the MCP-sampling prompt asking the CLIENT's model to narrate a
    GraphAnswer faithfully. The tool never generates numbers; the model uses ONLY
    the payload, keeps the provenance/ordinal/confidence framing, and draws no
    conclusions about any named party."""
    keep = ("answer_kind", "question", "nodes", "edges", "signal", "evidence",
            "gate", "ranked", "flags", "caveats", "note")
    slim = {k: payload[k] for k in keep if k in payload}
    body = json.dumps(slim, default=str, ensure_ascii=False)
    if len(body) > 6000:
        body = body[:6000] + " ...(truncated)"
    return ("You are narrating an answer from eSK, a consistency-gated model of "
            "Slovakia's public economic and financial registers (contracts, "
            "companies, beneficial owners). In 3-6 plain sentences, summarise the "
            "graph below. STRICT RULES: use ONLY the figures in the payload and "
            "invent none; keep each number's provenance; state-contract "
            "'intensity' is an ORDINAL ranking on SIGNED contract values "
            "(contract != payment), not a share of the firm's business; "
            "ownership and identity links keep their confidence and are NOT facts; "
            "these are review items with evidence — draw NO conclusions about the "
            "conduct or character of any named person or firm, and report only "
            "what the payload states. Point to the evidence (contracts, "
            "source_urls) and suggest what an auditor or journalist would verify "
            "next.\n\nANSWER (JSON):\n" + body)
