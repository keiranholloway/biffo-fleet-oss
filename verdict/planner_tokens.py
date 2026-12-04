"""Planner-verdict vocabulary: has the planner proposed a real milestone breakdown for
an epic, or found that the epic's own text reserves a decision that has to be made first.
Same "no vague/uncertain token, every token is a confirmed specific finding" discipline
as verdict/triage_tokens.py -- PLAN is only ever a real, ordered breakdown, never a shrug
with milestones invented to have something to show; NEEDS_DECISION is only ever a
confirmed, specific reserved decision, quoted from the epic's own text.

Two tokens, not three: same reasoning as triage_tokens.py -- a genuinely uncertain run
(ran out of effort, unusable checkout) writes no VERDICT line at all and is left
completely alone, not forced into either bucket. The planner never records its own
verdict; consumer/epic.py's dispatch_planner() reads it back and acts.
"""
from __future__ import annotations

from verdict.parse import extract_last_verdict

TOKENS = ("BOUNDS_EXTENSION_NEEDED", "NEEDS_DECISION", "PLAN")


def extract(agent_final_message: str) -> str | None:
    return extract_last_verdict(agent_final_message, TOKENS)

