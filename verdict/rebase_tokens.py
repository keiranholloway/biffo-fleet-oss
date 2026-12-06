"""Conflict-resolution verdict vocabulary. Three tokens: RESOLVED, COULD_NOT_RESOLVE, and
BOUNDS_EXTENSION_NEEDED (the resolution needs something outside fleet-bounds.yml, see
consumer/bounds_extension.py). Same no-partial-credit discipline as
verdict/build_tokens.py -- the rebaser never commits or pushes itself even on
RESOLVED, see consumer/rebase.py's finish_merge_and_push(), which additionally refuses to
trust a RESOLVED claim at all if any literal conflict marker survives in the resolved
files -- this is the highest-judgment, highest-blast-radius agent in the pipeline
(deciding which side of a real conflict is correct), so nothing here is taken on trust
alone.
"""
from __future__ import annotations

from verdict.parse import extract_last_verdict

TOKENS = ("BOUNDS_EXTENSION_NEEDED", "COULD_NOT_RESOLVE", "RESOLVED")


def extract(agent_final_message: str) -> str | None:
    return extract_last_verdict(agent_final_message, TOKENS)

