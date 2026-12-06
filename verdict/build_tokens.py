"""Builder-verdict vocabulary: did the builder produce a real, self-verified fix for the
prosecutor's own findings, or not. Three tokens: FIXED, COULD_NOT_FIX, and
BOUNDS_EXTENSION_NEEDED (the fix needs something outside fleet-bounds.yml, see
consumer/bounds_extension.py). Same no-partial-credit discipline as
verdict/closure_tokens.py -- and the builder never commits or pushes itself even on
FIXED, see consumer/build.py's commit_and_push().
"""
from __future__ import annotations

from verdict.parse import extract_last_verdict

TOKENS = ("BOUNDS_EXTENSION_NEEDED", "COULD_NOT_FIX", "FIXED")


def extract(agent_final_message: str) -> str | None:
    return extract_last_verdict(agent_final_message, TOKENS)

