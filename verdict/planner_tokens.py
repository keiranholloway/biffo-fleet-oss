"""Planner-verdict vocabulary: has the planner proposed a real milestone breakdown for
an epic, or found that the epic's own text reserves a decision that has to be made first.
Same "no vague/uncertain token, every token is a confirmed specific finding" discipline
as verdict/triage_tokens.py -- PLAN is only ever a real, ordered breakdown, never a shrug
with milestones invented to have something to show; NEEDS_DECISION is only ever a
confirmed, specific reserved decision, quoted from the epic's own text.
BOUNDS_EXTENSION_NEEDED, the third token, means the breakdown needs something outside
fleet-bounds.yml; it becomes a DECISION for the owner (consumer/bounds_extension.py).

There is no "unsure" token: a run that could not finish (ran out of effort, unusable checkout)
writes no VERDICT line, which the fleet counts as unfinished (consumer/no_verdict.py). The planner
never records its own verdict; consumer/epic.py's dispatch_planner() reads it back and acts.
"""
from __future__ import annotations

from verdict.parse import extract_last_verdict

TOKENS = ("BOUNDS_EXTENSION_NEEDED", "NEEDS_DECISION", "PLAN")


def extract(agent_final_message: str) -> str | None:
    return extract_last_verdict(agent_final_message, TOKENS)

