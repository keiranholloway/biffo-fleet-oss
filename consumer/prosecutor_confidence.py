"""Parses the prosecutor's `### Confidence` block (asked for by dispatch.build_brief() only
when the verdict is UNVERIFIED) out of the same raw prosecutor text dispatch.py already
threads to dispatch_prosecutor_defects(). Mirrors prosecutor_defects.parse_defect_blocks()'s
shape. Pure parsing: acting on it is decide()'s job.
"""
from __future__ import annotations

import re

CONFIDENCE_HEADER = re.compile(r"^### Confidence\s*$", re.MULTILINE)
ANY_HEADER = re.compile(r"^### \S.*$", re.MULTILINE)
VALID_LEVELS = ("HIGH", "LOW")


def parse_confidence_block(text: str | None) -> tuple[str, str] | None:
    """Returns (level, reason) with level 'HIGH' or 'LOW', or None if the block is
    missing, has no recognisable level, or is ambiguous (more than one block) -- callers
    treat None exactly like LOW. The line right after the header is the level; everything
    after it (up to the next '###' header or a trailing 'VERDICT: ...' line) is the reason.
    """
    if not text:
        return None
    matches = list(CONFIDENCE_HEADER.finditer(text))
    if len(matches) != 1:
        return None
    start = matches[0].end()
    end = next((m.start() for m in ANY_HEADER.finditer(text) if m.start() >= start), len(text))
    block = re.sub(r"\n?VERDICT:\s*\S+\s*$", "", text[start:end]).strip()
    lines = block.splitlines()
    if not lines:
        return None
    level = lines[0].strip().upper()
    if level not in VALID_LEVELS:
        return None
    return level, "\n".join(lines[1:]).strip()
