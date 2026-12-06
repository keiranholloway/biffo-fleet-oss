"""Owner approval trailers (e.g. `Infra-Destroy:`) that a repo's merge guard reads from the
merge commit message. An owner often gives them in a PR/issue COMMENT; this module copies
those exact lines -- owner-authored only, never invented -- so decide() can carry them into
the squash message and the implementer into its commit message.
"""
from __future__ import annotations

import re
import textwrap

from consumer.owner_comments import fetch_raw_comments, filter_owner_comments, fleet_bot_login
from consumer.reads import COULD_NOT_READ

# The one config list of known approval trailers. Add any other trailer a repo's guard documents.
APPROVAL_TRAILERS = ("Infra-Destroy", "Breaking-Change-Approved")

# commitlint's footer-max-line-length.
MAX_LINE = 100

_PATTERN = re.compile(
    r"^[ \t]*(" + "|".join(re.escape(t) for t in APPROVAL_TRAILERS) + r"):[ \t]*(\S.*?)[ \t]*$",
    re.MULTILINE,
)


def extract_trailers(comments: list[dict]) -> list[tuple[str, str]]:
    """(key, reason) pairs from the given (already owner-filtered) comments, deduplicated, in order."""
    found: list[tuple[str, str]] = []
    for c in comments:
        for key, reason in _PATTERN.findall(c.get("body") or ""):
            if (key, reason) not in found:
                found.append((key, reason))
    return found


def _short_trailer(key: str, reason: str) -> str:
    line = f"{key}: {reason}"
    if len(line) <= MAX_LINE:
        return line
    room = MAX_LINE - len(key) - 2
    cut = reason[:room]
    if " " in cut and not reason[room:room + 1].isspace():
        cut = cut.rsplit(" ", 1)[0]
    return f"{key}: {cut.rstrip()}"[:MAX_LINE]


def format_trailers(trailers: list[tuple[str, str]]) -> str:
    """Trailer block: a short trailer line each (<= MAX_LINE chars); any reason too long for
    one line is also wrapped in full into body text placed above the trailers."""
    if not trailers:
        return ""
    body_parts = []
    lines = []
    for key, reason in trailers:
        if len(f"{key}: {reason}") > MAX_LINE:
            body_parts.append("\n".join(textwrap.wrap(f"{key} reason: {reason}", MAX_LINE)))
        lines.append(_short_trailer(key, reason))
    out = ""
    if body_parts:
        out += "\n\n".join(body_parts) + "\n\n"
    return out + "\n".join(lines)


def collect_trailers(repo_full_name: str, numbers: list[int]):
    """Trailers from owner comments on each of the given PR/issue numbers (the same owner filter as
    fetch_owner_comments()). COULD_NOT_READ when any of their comments could not be read: not "no trailers", which
    would merge or commit without the approval the owner gave. Never raises."""
    comments: list[dict] = []
    for n in numbers:
        try:
            raw = fetch_raw_comments(repo_full_name, n)
            if raw is None:
                return COULD_NOT_READ
            comments += filter_owner_comments(raw, fleet_bot_login(repo_full_name))
        except Exception:  # noqa: BLE001 -- no token for the repo, gh not runnable: not "none"
            return COULD_NOT_READ
    return extract_trailers(comments)
