"""Closure-verdict vocabulary: does an issue's own stated need actually hold in the
current checkout (post-merge), not whether one PR's diff looked right beforehand. Per the
old estate's ADR-0018 ("completed-work-is-closed-by-derivation"): correct-but-unexecuted
work is never closed, so a real, CONFIRMED residual (including one the delivering PR's
own author admitted was never executed) means NOT_CLOSE, full stop, not a lesser
SURVIVES-style pass.

Three tokens, not two: NOT_CLOSE and UNVERIFIED are deliberately distinct outcomes, not
one "didn't close" bucket -- collapsing "I tested this and it's genuinely not done" (a
confirmed gap) together with "I could not determine either way" (needs a human, not a
defect) would mean an ambiguous case reads identically to a real one. NOT_CLOSE is the
confirmed case; UNVERIFIED gets its own handling in consumer/closure.py (a
distinct needs-human label), mirroring how verdict/tokens.py keeps SURVIVES-*/UNVERIFIED
separate from BROKEN for the same reason.
"""
from __future__ import annotations

import re

from verdict.parse import extract_last_verdict

TOKENS = ("UNVERIFIED", "NOT_CLOSE", "CLOSE")


def extract(agent_final_message: str) -> str | None:
    return extract_last_verdict(agent_final_message, TOKENS)



_PENDING_HEADING = re.compile(r"^#{2,3}\s+Pending\s*$", re.IGNORECASE)
_ANY_HEADING = re.compile(r"^#{1,6}\s+\S")
_VERDICT_LINE = re.compile(r"^VERDICT:")
_BULLET = re.compile(r"^[-*]\s+(.+?)\s+(?:--|—|–)\s+waits on:\s*(\S.*?)\s*$", re.IGNORECASE)
_WORK_BULLET = re.compile(r"^[-*]\s+(.+?)\s+(?:--|—|–)\s+needs work in this repo:\s*(\S.*?)\s*$", re.IGNORECASE)
_ISSUE_TARGET = re.compile(r"^`?((?:[\w.-]+/)?[\w.-]+)?#(\d+)`?$")


def extract_pending(agent_final_message: str) -> list[tuple[str, str]] | None:
    """Parses the closer's `### Pending` block into [(item, waits_on), ...]. Each entry
    is one bullet: `- <item> -- waits on: <target>`, where <target> is an issue/PR ref
    (`#N`, `repo#N`, `owner/repo#N`) or free text (a release, a deploy, the fleet's next
    real dispatch). The LAST such block wins; it ends at the next heading or the VERDICT
    line. A non-blank line that is not a well-formed bullet is skipped (never guessed at;
    see `extract_pending_unparsed`) and does not discard the well-formed bullets. A block
    with no well-formed bullet is ABSENT -- returns None.
    """
    return _pending_scan(agent_final_message)[0] or None


def extract_pending_unparsed(agent_final_message: str) -> list[str]:
    """The non-blank lines of the last `### Pending` block that are neither a `waits on:`
    nor a `needs work in this repo:` bullet: reported as not parsed, never turned into a condition."""
    return _pending_scan(agent_final_message)[1]


_OWNER_CHOICE = re.compile(
    r"\b(?:needs?|requires?|awaits?|waits? for)\s+(?:the\s+)?owner(?:'s|\u2019s)?\s+(?:explicit\s+)?"
    r"(?:approval|decision|choice|sign-?off)\b", re.IGNORECASE)


def extract_owner_choices(agent_final_message: str) -> list[str]:
    """The not-parsed `### Pending` lines that name a precondition only the owner can meet (e.g. a paid live run
    awaiting the owner's approval): a reserved choice (ADR-0020 A1.4), not something to wait on or re-check."""
    return [u for u in extract_pending_unparsed(agent_final_message) if _OWNER_CHOICE.search(u)]


def _pending_scan(agent_final_message: str) -> tuple[list[tuple[str, str]], list[str]]:
    lines = agent_final_message.splitlines()
    start = None
    for i, line in enumerate(lines):
        if _PENDING_HEADING.match(line.strip()):
            start = i
    if start is None:
        return [], []
    entries: list[tuple[str, str]] = []
    unparsed: list[str] = []
    for line in lines[start + 1:]:
        line = line.strip()
        if not line:
            continue
        if _VERDICT_LINE.match(line) or _ANY_HEADING.match(line):
            break
        if _WORK_BULLET.match(line):
            continue  # in-repo work: see extract_in_repo_work
        m = _BULLET.match(line)
        if not m:
            unparsed.append(line)
            continue
        entries.append((m.group(1), m.group(2)))
    return entries, unparsed


def extract_in_repo_work(agent_final_message: str) -> list[str] | None:
    """In-repo work from the `### Pending` block: bullets of the form
    `- <item> -- needs work in this repo: <what>`. This is work an implementer can do now
    (e.g. a resync PR), NOT something waiting on an external event, so the caller
    re-queues the issue as ready. Returns "<item> -- <what>" strings, or None when the
    block is absent/malformed or has no such bullet.
    """
    lines = agent_final_message.splitlines()
    start = None
    for i, line in enumerate(lines):
        if _PENDING_HEADING.match(line.strip()):
            start = i
    if start is None:
        return None
    work: list[str] = []
    for line in lines[start + 1:]:
        line = line.strip()
        if not line:
            continue
        if _VERDICT_LINE.match(line) or _ANY_HEADING.match(line):
            break
        m = _WORK_BULLET.match(line)
        if m:
            work.append(f"{m.group(1)} -- {m.group(2)}")
        elif not _BULLET.match(line):
            return None
    return work or None


_REPO_QUALIFIED_REF = re.compile(r"(?<![\w./-])([\w.-]+/[\w.-]+#\d+)\b")


def pending_issue_target(waits_on: str) -> str | None:
    """The depends-on label suffix (`#N`, `repo#N`, `owner/repo#N`) if `waits_on` names
    an issue or PR; None for free text (release, deploy, next dispatch). Text that is not
    a bare reference but names exactly one repo-qualified reference yields that reference.
    """
    m = _ISSUE_TARGET.match(waits_on.strip())
    if m:
        return f"{m.group(1) or ''}#{m.group(2)}"
    refs = set(_REPO_QUALIFIED_REF.findall(waits_on))
    if len(refs) == 1:
        return refs.pop()
    return None
