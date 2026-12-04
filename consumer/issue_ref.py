"""Extracts which issue, if any, a merged PR's own body names as what it addresses --
the `Refs #N` convention this estate uses deliberately instead of GitHub's native closing
keywords (a Release Guards check blocks those in repos that carry it; see the old
estate's own ADR-0018 context for why). Deliberately conservative: matches only that one
established convention, and refuses to guess when it finds zero or more than one distinct
candidate -- a wrong guess here would run a closure check against the wrong issue
entirely, which is worse than not running one at all.
"""
from __future__ import annotations

import re

_REFS_PATTERN = re.compile(r"\bRefs\s+#(\d+)", re.IGNORECASE)


_BRANCH_PATTERN = re.compile(r"^fleet/issue-(\d+)$")
_FIRST_LINE_PATTERN = re.compile(r"^\s*Refs\s+#(\d+)\s*$", re.IGNORECASE)


def all_referenced_issues(pr_body: str | None) -> set[int]:
    if not pr_body:
        return set()
    return {int(m) for m in _REFS_PATTERN.findall(pr_body)}


def find_referenced_issue(pr_body: str | None, head_ref: str | None = None) -> int | None:
    """Resolution order: (1) a fleet head branch `fleet/issue-<N>`; (2) the body's own
    first non-empty line being exactly `Refs #N` (the implementer's line -- anything below
    it may be quoted issue text); (3) the only distinct `Refs #N` in the body."""
    if head_ref:
        m = _BRANCH_PATTERN.match(head_ref.strip())
        if m:
            return int(m.group(1))
    if not pr_body:
        return None
    for line in pr_body.splitlines():
        if line.strip():
            m = _FIRST_LINE_PATTERN.match(line)
            if m:
                return int(m.group(1))
            break
    matches = all_referenced_issues(pr_body)
    if len(matches) != 1:
        return None
    return matches.pop()
