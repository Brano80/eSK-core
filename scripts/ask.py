"""Ask eSK in plain language from the terminal — no MCP needed.

Usage (from repo root):
    python scripts/ask.py "profile FUTBAL TATRAN"
    python scripts/ask.py "kto vlastni 36631124"
    python scripts/ask.py "top state-contract intensity"
    python scripts/ask.py --json "data quality"          # + full GraphAnswer JSON
    python scripts/ask.py --gemma "profile PERSET"        # narrate via local Ollama

Runs the deterministic SK/EN crew over the READ-ONLY DB and prints the report.
Same gated tools the MCP server exposes — this is the MCP-free way to use them.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from query import crew          # noqa: E402


def main() -> None:
    args = list(sys.argv[1:])
    as_json = "--json" in args
    use_gemma = "--gemma" in args
    args = [a for a in args if a not in ("--json", "--gemma")]
    if not args:
        print('Usage: python scripts/ask.py "your question" [--json] [--gemma]')
        return
    q = " ".join(args)
    reporter = crew.make_llm_reporter(crew.gemma_model_call) if use_gemma else None
    res = crew.run_crew(q, reporter=reporter)
    print(f"\nQ: {res.request}")
    print(f"-> {res.tool}   ({res.plan['note']})   gate_ok={res.gate_ok}\n")
    print(res.report)
    if as_json:
        print("\n--- GraphAnswer payload ---")
        print(json.dumps(res.payload, indent=1, default=str, ensure_ascii=False))


if __name__ == "__main__":
    main()
