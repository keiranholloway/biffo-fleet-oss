"""Triage-verdict vocabulary. Every token is a CONFIRMED, specific finding, never a vague
"not ready" shrug wearing different names -- an unconfident run writes no verdict line at
all and leaves the issue untouched, same as everywhere else in this pipeline. The triage
agent never applies any label itself; see consumer/triage.py's check_ready_for_triage().

- READY: well-specified enough to hand to an implementer.
- NOT_READY: a real, specific problem needs a human -- a reserved decision, or something
  referenced that doesn't exist here with nowhere named to send it.
- EPIC: a tracker for other issues, no bounded deliverable of its own.
- CROSS_REPO: the real fix belongs entirely in a different, explicitly-named repo.
- BLOCKED_ON: the code or fix lives in a still-open PR; routes to `depends-on:#N`, never
  to a human (consumer/open_pr_dependency.py).
- LOOKS_DONE: the issue's own premise looks already resolved in this checkout -- routes
  to the closer for independent verification, not straight to a human.
- VERIFY: the only remaining work is a live run or post-merge observation, no code change;
  routes to the verifier lane (consumer/verify.py), never to the implementer.

See consumer/epic_state.py (EPIC), consumer/cross_repo.py (CROSS_REPO), consumer/closure.py
(LOOKS_DONE).
"""
from __future__ import annotations

from verdict.parse import extract_last_verdict

TOKENS = ("NOT_READY", "READY", "EPIC", "CROSS_REPO", "LOOKS_DONE", "BLOCKED_ON", "VERIFY")


def extract(agent_final_message: str) -> str | None:
    return extract_last_verdict(agent_final_message, TOKENS)

