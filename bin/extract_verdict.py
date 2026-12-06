#!/usr/bin/env python3
"""CLI: extract the verdict token from an agent's captured --output-format json output.

    bin/extract_verdict.py <kind> <path-to-captured-json>

<kind> selects the verdict vocabulary: prosecutor, build, closure, implementer, planner,
rebase or triage.

Prints the token to stdout and exits 0 if found; exits 1 (nothing printed to stdout)
otherwise -- the run then has no verdict, never a default one, and the caller routes it by
consumer/no_verdict.py: it is counted and retried once, and a second run without a verdict
on the same input waits on a fleet-gap issue. Field name (`result`) confirmed empirically
against a real `claude -p ... --output-format json` run, not assumed from memory.
"""
from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

KINDS = {
    "prosecutor": "verdict.tokens",
    "build": "verdict.build_tokens",
    "closure": "verdict.closure_tokens",
    "implementer": "verdict.implementer_tokens",
    "planner": "verdict.planner_tokens",
    "rebase": "verdict.rebase_tokens",
    "triage": "verdict.triage_tokens",
}


def main() -> int:
    if len(sys.argv) != 3 or sys.argv[1] not in KINDS:
        print(f"usage: extract_verdict.py <{'|'.join(KINDS)}> <path-to-captured-json>", file=sys.stderr)
        return 2

    extract = importlib.import_module(KINDS[sys.argv[1]]).extract

    raw = Path(sys.argv[2]).read_text()
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as e:
        print(f"extract_verdict: could not parse captured output as JSON: {e}", file=sys.stderr)
        return 1

    result = payload.get("result")
    if not isinstance(result, str):
        print("extract_verdict: captured output has no string 'result' field", file=sys.stderr)
        return 1

    token = extract(result)
    if token is None:
        print("extract_verdict: no VERDICT: <TOKEN> line found -- no progress", file=sys.stderr)
        return 1

    print(token)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
