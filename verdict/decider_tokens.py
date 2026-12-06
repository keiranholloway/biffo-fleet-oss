"""Decider-verdict vocabulary: OPTIONS means the decider finished: it wrote a 2-4 option proposal
(or an owner-action checklist), or, with no option blocks, found nothing to propose. No verdict at
all means the run never finished (consumer/no_verdict.py)."""
from __future__ import annotations

from verdict.parse import extract_last_verdict

TOKENS = ("OPTIONS",)


def extract(agent_final_message: str) -> str | None:
    return extract_last_verdict(agent_final_message, TOKENS)
