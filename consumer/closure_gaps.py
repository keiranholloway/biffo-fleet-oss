"""Closure gap lists: a closer NOT_CLOSE with a concrete gap list is WORK, not a question.

The closer lists confirmed gaps under a `### Gaps` heading (`- <title> -- <detail>`). The
fleet records them in a marker comment carrying a stable signature (hash of the normalised
gap titles). The next closure pass re-queues the gap as work
again (a loop that makes no progress is bounded by consumer/budget.py). The implementer reads the last
marker comment's gap list as an owner-style section of its brief (same channel as
consumer/owner_comments.py).
"""
from __future__ import annotations

import hashlib
import re

from consumer import fences
from consumer.owner_comments import fetch_raw_comments, fleet_bot_login, trusted_comments
from consumer.reads import COULD_NOT_READ

MARKER_PREFIX = "<!-- fleet-closure-gaps"
MARKER_END = "<!-- /fleet-closure-gaps -->"
_MARKER_RE = re.compile(r"<!-- fleet-closure-gaps sig=([0-9a-f]+) -->\n(.*?)\n" + re.escape(MARKER_END), re.DOTALL)
_GAPS_HEADING = re.compile(r"^#{2,3}\s+Gaps\s*$", re.IGNORECASE)
_BULLET = re.compile(r"^(?:[-*+]|\d{1,3}[.)])\s+(\S.*)$")


def extract_gaps(text: str) -> list[str] | None:
    """Parses the LAST `### Gaps` block into bullet strings; ends at the next heading or
    the VERDICT line. None when absent or without bullets."""
    lines = text.splitlines()
    start = None
    for i, line in enumerate(lines):
        if _GAPS_HEADING.match(line.strip()):
            start = i
    if start is None:
        return None
    gaps: list[str] = []
    for line, seen in fences.lines_after(text, start):
        s = line.strip()
        if seen.strip().startswith(("VERDICT:", "#")):
            break
        m = _BULLET.match(s)
        if m:
            gaps.append(m.group(1).strip())
        elif s and gaps:
            gaps[-1] += " " + s
    return gaps or None


_LIMIT_RES = [re.compile(p, re.IGNORECASE) for p in (
    r"\b(?:could\s*not|couldn't|can(?:not|'t)|unable\s+to|was\s+not\s+able\s+to|failed\s+to)\s+(?:\w+\s+){0,2}?(?:run|execute|invoke|reach|observe|access|launch)\b",
    r"\b(?:tests?|checks?|pytest|node|suite)\b[^.]{0,40}\b(?:not|never)\s+(?:been\s+)?(?:run|executed)\b",
    r"\binstall\s+(?:the\s+)?(?:test\s+)?(?:deps|dependencies|pytest|node)\b",
    r"\b(?:missing|not\s+installed|unavailable|not\s+available)\s+(?:from|in)\s+(?:the\s+|my\s+|this\s+)?(?:closer'?s?\s+)?(?:sandbox|environment|checkout)\b",
)]


# An edit to the issue's own text (its Done-when or body wording) is not a change to the repo: an
# "Amend the done-when ... edit the issue text" gap was re-queued to an implementer that cannot do it, so a
# Done-when edit that is only wording is dropped.
# The target must be the issue's own text: "issue text/body/description", or a done-when that is explicitly the issue's
# (possessive/"in the issue") or that ends the title or is followed only by a text noun. A bare "done-when <thing>"
# ("Rewrite the done-when parser") is a repo change.
_TEXT_NOUN = r"(?:text|wording|section|criteri\w+|line|lines|clauses?|items?|list|entry|entries)"
# The text noun ends the target: end of title, punctuation, or a connective -- not another noun ("issue text parser"
# or "issue body renderer" is code).
_TEXT_END = (r"(?=[.,;:!?\u2026)'\"]|\s*$|\s+(?:[-\u2013\u2014`(]|to|so|that|because|and|with|for|by|from|accordingly|is|are|needs?|must|should|"
             r"still|says|in\s+(?:the|this)\s+issue)\b)")
_WORDING_RES = [re.compile(p, re.IGNORECASE) for p in (
    r"^\W*(?:amend|edit|update|reword|rewrite|correct|clarify|change)\w*\s+(?:the\s+|this\s+)?"
    r"(?:issue'?s?\s+(?:done[- ]when\b|(?:text|body|description|wording)" + _TEXT_END + r")"
    r"|done[- ]when(?:\s+" + _TEXT_NOUN + r")?\s*(?:\W*$|\s+in\s+(?:the|this)\s+issue\b)"
    r"|(?:issue|body)\s+(?:text|body|description|wording)" + _TEXT_END + r"|body\s+text" + _TEXT_END + r")",
    r"\b(?:issue'?s?\s+done[- ]when|issue\s+(?:text|body|description))" + _TEXT_END + r"[^.]{0,40}"
    r"\b(?:amend|edit|reword|rewrit|wording)",
)]
# A title naming a repo artifact (file, path, code, config, docs...) is a change to the repo, not to the issue's text,
# even when it also says "done-when" or "wording".
_REPO_TARGET_RE = re.compile(
    r"[`/\\]|\b\w[\w-]*\.(?:md|rst|txt|py|js|ts|sh|ya?ml|json|toml|ini|cfg|conf|html|tf)\b"
    r"|\b(?:code|config\w*|readme|docs?|documentation|files?|paths?|workflows?|scripts?|tests?|source|repo(?:sitory)?|"
    r"modules?|function|class|template|prompt|comments?|docstring)\b",
    re.IGNORECASE,
)


def _is_wording_only(title: str) -> bool:
    return not _REPO_TARGET_RE.search(title) and any(r.search(title) for r in _WORDING_RES)


def is_verification_limit(gap: str) -> bool:
    """True when a gap is about the closer's OWN ability to run or observe a check (tests it
    could not execute, tools missing from its environment, a live check it could not reach), or is
    only an edit to the issue's own wording -- not a change to the repository's code or configuration.
    The implementer cannot fix either."""
    title = gap_title(gap)
    return any(r.search(title) for r in _LIMIT_RES) or _is_wording_only(title)


def gap_title(gap: str) -> str:
    return gap.split(" -- ", 1)[0]


def normalise_title(title: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[`*_]", "", title)).strip().lower().rstrip(".:")


def gap_signature(gaps: list[str]) -> str:
    titles = sorted({normalise_title(gap_title(g)) for g in gaps})
    return hashlib.sha256("\n".join(titles).encode()).hexdigest()[:16]


def format_marker(gaps: list[str]) -> str:
    body = "\n".join(f"- {g}" for g in gaps)
    return f"{MARKER_PREFIX} sig={gap_signature(gaps)} -->\n{body}\n{MARKER_END}"


def last_marker(comments: list[dict]) -> tuple[str, list[str]] | None:
    """(signature, gaps) from the most recent fleet comment carrying a marker, else None."""
    for c in reversed(trusted_comments(comments)):
        found = _MARKER_RE.findall(c.get("body") or "")
        if found:
            sig, block = found[-1]
            gaps = [m.group(1).strip() for m in (_BULLET.match(l.strip()) for l in block.splitlines()) if m]
            return sig, gaps
    return None


def _comments_or_unread(repo_full_name: str, issue_number: int):
    """The issue's comments, or COULD_NOT_READ (a failed read, or no token for the owner)."""
    try:
        comments = fetch_raw_comments(repo_full_name, issue_number)
    except Exception:  # noqa: BLE001
        return COULD_NOT_READ
    return COULD_NOT_READ if comments is None else comments


def fetch_last_marker(repo_full_name: str, issue_number: int):
    """last_marker() of the issue's comments: (signature, gaps), or None when there is none. COULD_NOT_READ when the
    comments could not be read: never "no marker"."""
    comments = _comments_or_unread(repo_full_name, issue_number)
    if comments is COULD_NOT_READ:
        return COULD_NOT_READ
    return last_marker(comments) if comments else None


CLOSER_VERDICT_PREFIX = "Closure check:"  # every closer verdict comment opens with it (closure.py)


def requeued_gaps(comments: list[dict], bot_login: str | None) -> list[str] | None:
    """The gap list of the latest closer verdict when that verdict re-queued the issue with it (its comment
    carries the marker), else None: a later closer verdict without gaps supersedes an earlier gap list."""
    for c in reversed(trusted_comments(comments, bot_login=bot_login)):
        body = (c.get("body") or "").lstrip()
        if body.startswith(CLOSER_VERDICT_PREFIX):
            found = last_marker([c])
            return (found[1] or None) if found else None
    return None


def fetch_requeued_gaps(repo_full_name: str, issue_number: int):
    """requeued_gaps() of the issue's live comments: the gap list, or None when the latest verdict re-queued none.
    COULD_NOT_READ when the comments could not be read: never "no gaps" (a re-queued issue would be routed as
    live-only or ordinary work, losing its gaps). Callers defer (pool.RecordUnread)."""
    comments = _comments_or_unread(repo_full_name, issue_number)
    if comments is COULD_NOT_READ:
        return COULD_NOT_READ
    try:
        return requeued_gaps(comments, fleet_bot_login(repo_full_name)) if comments else None
    except Exception:  # noqa: BLE001
        return COULD_NOT_READ


def format_gaps_section(gaps: list[str]) -> str:
    if not gaps:
        return ""
    return (
        "\n\nClosure gaps (owner-style: the closer independently confirmed these are still "
        "unmet after a previous delivery; build against them, not the body alone):\n\n"
        + "\n".join(f"- {g}" for g in gaps)
    )


def fetch_gaps_section(repo_full_name: str, issue_number: int):
    """The brief's closure-gaps section ("" when there is none). COULD_NOT_READ when the marker could not be read:
    never "no gaps" (the implementer would build without the closer's findings). Callers defer."""
    marker = fetch_last_marker(repo_full_name, issue_number)
    if marker is COULD_NOT_READ:
        return COULD_NOT_READ
    return format_gaps_section(marker[1]) if marker else ""
