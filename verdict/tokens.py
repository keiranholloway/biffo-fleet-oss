"""The verdict-token vocabulary (ported from the old estate's bin/verdict.py).

SURVIVES-INCOMPLETE starts with SURVIVES. Two independent,
redundant defenses against a truncated match, each verified by breaking it in isolation:
the longest-first TOKENS ordering (regex alternation tries earlier options first), and
the trailing whitespace-then-end-of-line anchor on the compiled pattern below (forces a
full-line match, so a partial "SURVIVES" prefix match gets backtracked past). Breaking
either one alone still passes every test; only breaking both together reproduces the bug.
"""
from __future__ import annotations

from verdict.parse import extract_last_verdict

TOKENS = ("SURVIVES-INCOMPLETE", "SURVIVES", "INERT", "BROKEN", "UNVERIFIED")


def extract(agent_final_message: str) -> str | None:
    """The prosecutor's contract: the LAST line matching `VERDICT: <TOKEN>` wins.

    Returns None if no such line exists -- the caller must treat that as no progress at
    all, never as a default verdict (an agent that reasoned well but never stated its own
    conclusion in this exact form gets no credit for the reasoning).
    """
    return extract_last_verdict(agent_final_message, TOKENS)

