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

from consumer import fences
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


BASIS_HEADING = "### Verification basis"
_BASIS_HEADING_RE = re.compile(r"^[ \t]*#{2,3}[ \t]+Verification basis[ \t\r]*$", re.IGNORECASE | re.MULTILINE)
_BASIS_END = re.compile(r"^#{1,3}\s+\S")  # a `####` sub-heading is part of the block
# The first of these after a dash is the bullet's own basis: a later "-- verified:" may be quoted from a comment.
_BASIS_MARKER = re.compile(
    r"\s(?:--|\u2014|\u2013)\s*[*_`]*(?:(?:pr-claim|unobserved|unverified)\b|(?:[\w'-]+[ \t]+){0,3}?verified\b)",
    re.IGNORECASE)
# Says an item was not observed wherever it stands: under a later `###` sub-heading, or in an earlier block.
_BASIS_UNPROVEN = re.compile(
    r"\s(?:--|\u2014|\u2013)\s*[*_`]*(?:pr-claim|unobserved|unverified|not[ \t]+(?:verified|observed))[*_`]*:",
    re.IGNORECASE)
_BASIS_VERIFIED = re.compile(r"\s(?:--|\u2014|\u2013)\s*verified:\s*\S", re.IGNORECASE)


def _basis_lines(agent_final_message: str) -> list[str]:
    """The non-blank lines of the last `### Verification basis` block; [] when there is none. It ends at a heading of
    level 1-3 or the VERDICT line, neither counted inside a fenced code block."""
    starts = fences.headers(_BASIS_HEADING_RE, agent_final_message)
    if not starts:
        return []
    block: list[str] = []
    start = len(agent_final_message[:starts[-1].start()].splitlines())
    for line, seen in fences.lines_after(agent_final_message, start):
        if _VERDICT_LINE.match(seen.strip()) or _BASIS_END.match(seen):
            break
        if line.strip():
            block.append(line.rstrip())
    return block


def _is_verified(line: str) -> bool:
    marker = _BASIS_MARKER.search(line)
    return line.startswith(("- ", "* ")) and bool(marker and _BASIS_VERIFIED.match(line, marker.start()))


def extract_unproven(agent_final_message: str) -> list[str]:
    """Every non-blank line of the last `### Verification basis` block that is not a `- <item> -- verified: <citation>`
    bullet: `pr-claim:`, `unobserved:`, or any other shape (indented, numbered, a sub-heading, a fence), which could
    hide one. Also every line anywhere in the message marked `-- unobserved:`, `-- pr-claim:` or `-- unverified:`. A
    bullet is returned without its `- `. [] when there is neither: see has_basis()."""
    def entry(line: str) -> str:
        return line.strip()[2:].strip() if line.strip().startswith(("- ", "* ")) else line.strip()

    unproven = [entry(line) for line in _basis_lines(agent_final_message) if not _is_verified(line)]
    elsewhere = [entry(line) for line in agent_final_message.splitlines() if _BASIS_UNPROVEN.search(line)]
    return unproven + [e for e in dict.fromkeys(elsewhere) if e not in unproven]


def extract_verified(agent_final_message: str) -> list[str]:
    """The items of the last `### Verification basis` block's `-- verified:` bullets."""
    return [basis_item(line[2:].strip()) for line in _basis_lines(agent_final_message) if _is_verified(line)]


def basis_item(entry: str) -> str:
    """The item an extract_unproven() entry is about, normalised for comparison with a `### Pending` item."""
    marker = _BASIS_MARKER.search(entry)
    return item_key(entry[:marker.start()] if marker else entry)


def item_key(item: str) -> str:
    return " ".join(re.sub(r"[*`]", "", item).split()).rstrip(".:").casefold()


def has_basis(agent_final_message: str) -> bool:
    """True when there is a `### Verification basis` block with at least one bullet."""
    return any(line.startswith(("- ", "* ")) for line in _basis_lines(agent_final_message))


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
