"""Implementer-verdict vocabulary: did the implementer produce a real, self-verified
implementation of the issue's own stated need, or not. Two tokens for this pilot, same
no-partial-credit discipline as verdict/build_tokens.py -- the implementer never commits,
pushes, or opens a PR itself even on DONE, see consumer/implement.py's
commit_push_and_open_pr().

A real BLOCKED_ON (ADR-0019: a structured target, never free text) is deliberately not a
third token here -- distinguishing "genuinely blocked on something specific" from "just
needs a human" is real, separate scope the biffo-template pilot plan explicitly defers.
Anything the implementer cannot finish routes to COULD_NOT_COMPLETE -> needs-human, where a
person makes that call.
"""
from __future__ import annotations

from verdict.parse import extract_last_verdict

# DONE_PENDING_POST_MERGE: everything verifiable before merge is implemented and verified;
# the remaining done-when items can only happen after merge (release, deploy, live run,
# adoption elsewhere). The PR is opened as for DONE, with a "### Verified after merge" list.
# ALREADY_DONE: the repo at HEAD already contains everything the issue asks for; routes to
# the closure check, never to needs-human. Longest alternatives first (DONE is a prefix).
TOKENS = ("BOUNDS_EXTENSION_NEEDED", "COULD_NOT_COMPLETE", "DONE_PENDING_POST_MERGE", "ALREADY_DONE", "DONE")
# BOUNDS_EXTENSION_NEEDED: the fix needs something outside fleet-bounds.yml; routes to a DECISION
# (consumer/bounds_extension.py), never to code that extends a set.


def extract(agent_final_message: str) -> str | None:
    return extract_last_verdict(agent_final_message, TOKENS)

