"""Decider-verdict vocabulary: OPTIONS means the decider finished: it wrote a 2-4 option proposal
(or an owner-action checklist), or, with no option blocks, found nothing to propose. No verdict at
all means the run never finished (consumer/no_verdict.py).

OPTIONS is the decider's only token, so the line itself carries nothing its output's shape does not:
a final message holding an `### Option:` block, a `No proposal:` line or a `You need to:` checklist
is a finished run with or without it. Each caller still parses that content against its own contract
(decision.parse_decision_options(), owner_steps.parse_checklist()). Seen: complete proposals, which
parsed, discarded as "no verdict line" because the last line was left off (biffo-fleet#1282)."""
from __future__ import annotations

import re

from verdict.parse import extract_last_verdict

TOKENS = ("OPTIONS",)

_FINISHED_SHAPE = re.compile(
    r"^[ \t]*(?:###[ \t]+Option:|\**No proposal:|\**You need to:?\**:?[ \t]*\S)", re.MULTILINE | re.IGNORECASE)


def extract(agent_final_message: str) -> str | None:
    token = extract_last_verdict(agent_final_message, TOKENS)
    if token is None and _FINISHED_SHAPE.search(agent_final_message or ""):
        return "OPTIONS"
    return token
