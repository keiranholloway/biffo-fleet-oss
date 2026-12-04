"""Decider-verdict vocabulary: OPTIONS means a full 2-4 option proposal was written; no
verdict at all means the decider could not propose real options and nothing is posted."""
from __future__ import annotations

from verdict.parse import extract_last_verdict

TOKENS = ("OPTIONS",)


def extract(agent_final_message: str) -> str | None:
    return extract_last_verdict(agent_final_message, TOKENS)
