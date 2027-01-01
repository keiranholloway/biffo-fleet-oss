"""One automatic round of review-filed issues, in every repo (ADR-0021).

An issue the prosecutor filed from a review of other work is worked automatically. Whatever a review of the work on
such an issue files is held for the owner, however many approvals lie between. That work includes what the fleet split
off the issue (a part, a follow-up, an epic milestone, an issue filed in another repo), followed back to it. The origin
is read from the issue's own body, so issues filed before this rule count too. An origin that cannot be read is held.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Iterable

from consumer.credentials import env_for
from consumer.issue_ref import all_referenced_issues, find_referenced_issue
from consumer.owner_comments import trusted_issues

# The fixed sentences both kinds of review-filed issue open with. Trusted only on issues the fleet filed.
UNRELATED_SENTENCE = "Found by the prosecutor while reviewing PR #"
REMAINING_SENTENCE = "Follow-up for the remaining scope the prosecutor found unaddressed while reviewing PR #"
# A finding added to another issue: its work is review-found too. Only ever causes a hold, so any author's counts.
APPENDED_HEADING = "### Also found (same cause), while reviewing PR #"
# The visible record of an issue's round.
FIRST_ROUND = "Review round: first (worked automatically)."
LATER_ROUND = "Review round: second or later (held for the owner)."

_FILED_RE = re.compile(
    r"^(?:"
    + re.escape(UNRELATED_SENTENCE)
    + "|"
    + re.escape(REMAINING_SENTENCE)
    + r")\d+",
    re.MULTILINE,
)
_APPENDED_RE = re.compile(r"^" + re.escape(APPENDED_HEADING) + r"\d+", re.MULTILINE)
# A part or follow-up the fleet split off an issue names it in this marker: it is still that issue's work.
_PARENT_RE = re.compile(r"<!-- remaining-scope-fork parent:(\d+) hash:[0-9a-f]+ -->")
# The same for an epic's milestone (epic.create_milestone_issues: `Part of #N`, `Part of owner/repo#N` from another repo)
# and for work filed through cross_repo.file_cross_repo_issue (`Filed from owner/repo#N`, which may name a PR).
_ORIGIN_LINE_RE = re.compile(
    r"^(?:Part of|Filed from) ([\w.-]+/[\w.-]+)?#(\d+)[ \t\r]*$", re.MULTILINE
)


def sources_of(pr_body: str | None) -> tuple[int, ...]:
    """The issues a PR is for: the one it names, else every one it references (which of them cannot be told)."""
    named = find_referenced_issue(pr_body)
    return (
        (named,) if named is not None else tuple(sorted(all_referenced_issues(pr_body)))
    )


def _read(repo_full_name: str, number: int) -> dict | None:
    """The issue as the REST API gives it, or None when it cannot be read."""
    try:
        result = subprocess.run(
            ["gh", "api", f"repos/{repo_full_name}/issues/{number}"],
            env=env_for(repo_full_name),
            capture_output=True,
            text=True,
            timeout=120,
        )
        row = json.loads(result.stdout) if result.returncode == 0 else None
    except (RuntimeError, OSError, subprocess.SubprocessError, ValueError):
        return None
    return row if isinstance(row, dict) and "body" in row else None


def next_is_held(repo_full_name: str, sources: Iterable[int | None]) -> bool:
    """True when what a review of the work on `sources` files is held: one of them is review-filed, carries an
    appended finding, was split off such an issue (in this repo or another), or cannot be read."""
    pending = [(repo_full_name, n) for n in sources if n is not None]
    seen: set[tuple[str, int]] = set()
    while pending:
        repo, number = pending.pop()
        if (repo, number) in seen:
            continue
        seen.add((repo, number))
        row = _read(repo, number)
        if row is None:
            print(
                f"review_round: {repo}#{number} could not be read: what its review files is held",
                flush=True,
            )
            return True
        body = row.get("body") or ""
        if _APPENDED_RE.search(body):
            return True
        if (
            "pull_request" in row
        ):  # work was filed from a PR: its origin is that of the issues the PR is for
            pending += [(repo, n) for n in sources_of(body)]
        if trusted_issues([row]):
            if _FILED_RE.search(body):
                return True
            pending += [(repo, int(n)) for n in _PARENT_RE.findall(body)]
            pending += [
                (other or repo, int(n)) for other, n in _ORIGIN_LINE_RE.findall(body)
            ]
    return False
