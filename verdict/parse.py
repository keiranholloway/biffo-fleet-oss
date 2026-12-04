"""Shared verdict-line parsing: the `VERDICT: <TOKEN>` contract every agent this repo
dispatches ends on, whatever its own token vocabulary is (prosecution's SURVIVES/BROKEN/...,
closure's CLOSE/NOT_CLOSE). Only the token list changes between callers -- the parsing rule
(last matching line wins, full-line anchored match) is the same one both need.
"""
from __future__ import annotations

import re


def extract_last_verdict(agent_final_message: str, tokens: tuple[str, ...]) -> str | None:
    """Returns the token from the LAST line matching `VERDICT: <TOKEN>`, or None if no such
    line exists. `tokens` should list the most specific/longest alternatives first when any
    one token is a prefix of another (e.g. SURVIVES-INCOMPLETE before SURVIVES) -- combined
    with the trailing `\\s*$` anchor below, either defense alone is enough to stop a
    truncated match, but both are kept since each was independently verified by breaking it
    in isolation (see verdict/tokens.py's own docstring for how).
    """
    pattern = re.compile(r"^VERDICT:\s*(" + "|".join(tokens) + r")\s*$")
    token = None
    for line in agent_final_message.splitlines():
        m = pattern.match(line.strip())
        if m:
            token = m.group(1)
    return token
