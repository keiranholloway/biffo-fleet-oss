"""`[intake] label`: the one rule for "may the fleet work this issue" and the one for "may the fleet work this pull
request", and the label on the issues the fleet files.

Every route into an issue calls `may_work_issue()` or `require()`; every route into a pull request calls
`may_work_pr()` or `require_pr()`. With no label set, everything may be worked and nothing is read.

Every `gh issue create` call in `consumer/` goes through `create_args()` (test_intake.py fails on one that does
not), so an issue the fleet files in an enabled repo carries the label from the moment it exists.
"""

from __future__ import annotations

import json
import subprocess

from consumer import config, pool, reads
from consumer.credentials import env_for
from consumer.issue_state import current_issue_labels
from consumer.owner_comments import fleet_bot_login, is_fleet_actor
from consumer.repos import load_enabled_repos


def label() -> str:
    return config.get().intake_label


def is_intake_label(name) -> bool:
    """Label names compare case-insensitively, as GitHub does."""
    wanted = label()
    return bool(wanted) and str(name or "").casefold() == wanted.casefold()


def may_work_issue(repo: str, number: int, labels=None) -> bool | reads.CouldNotRead:
    """Whether the fleet may work this issue. `labels` (names, or gh's {name} rows) just read by the caller are used
    as given; without them they are read live. COULD_NOT_READ when that fails: never "labelled" or "not labelled"."""
    if not label():
        return True
    if labels is None:
        labels = current_issue_labels(repo, number)
        if labels is None:
            return reads.COULD_NOT_READ
    return any(is_intake_label(l.get("name") if isinstance(l, dict) else l) for l in labels)


def require(repo: str, number: int, labels=None) -> bool:
    """may_work_issue() for a route that handles one issue: unreadable labels defer it."""
    allowed = may_work_issue(repo, number, labels)
    if allowed is reads.COULD_NOT_READ:
        pool.defer(f"{repo}#{number}: its labels could not be read, so whether it carries the intake label is unknown",
                   pool.RecordUnread)
    return allowed


def may_reuse(repo: str, number: int, labels=None) -> bool | reads.CouldNotRead:
    """may_work_issue() for a lookup that reuses an issue in a repo other than the item's own (the fleet repo, the
    template repo). A repo that is not enabled never had the label created in it, so nothing is filtered there."""
    return may_work_issue(repo, number, labels) if _enabled(repo) else True


def _enabled(repo: str) -> bool:
    return repo.casefold() in {r.casefold() for r in load_enabled_repos()}


def may_work_pr(repo: str, number: int, author: dict | None = None, labels=None) -> bool | reads.CouldNotRead:
    """Whether the fleet may work this pull request: it opened it, or the PR carries the intake label. The one
    place that rule lives. `author` (an account object) and `labels` just read by the caller are used as given;
    what they do not settle is read live. COULD_NOT_READ when that fails."""
    if not label():
        return True
    if labels is not None and any(is_intake_label(l.get("name") if isinstance(l, dict) else l) for l in labels):
        return True
    if author and is_fleet_actor(author, fleet_bot_login(repo)):
        return True
    if author and labels is not None:
        return False
    return _handled(repo, _get(repo, f"repos/{repo}/pulls/{number}"))


def require_pr(repo: str, number: int, author: dict | None = None, labels=None) -> bool:
    """may_work_pr() for a route that handles one pull request: unreadable defers it."""
    allowed = may_work_pr(repo, number, author, labels)
    if allowed is reads.COULD_NOT_READ:
        pool.defer(f"{repo}#{number}: its author and labels could not be read, so whether the fleet handles it "
                   "is unknown", pool.RecordUnread)
    return allowed


def require_commit(repo: str, sha: str | None) -> bool:
    """Whether a commit came from a pull request the fleet handles (a commit from no pull request did not).
    Unreadable defers."""
    if not label():
        return True
    rows = _get(repo, f"repos/{repo}/commits/{sha}/pulls") if sha else None
    if not isinstance(rows, list):
        pool.defer(f"{repo}@{str(sha)[:10]}: the pull request of this commit could not be read", pool.RecordUnread)
    answers = [_handled(repo, row) for row in rows]
    if True in answers:
        return True
    if reads.COULD_NOT_READ in answers:
        pool.defer(f"{repo}@{sha[:10]}: a pull request of this commit could not be read", pool.RecordUnread)
    return False


def _handled(repo: str, pr) -> bool | reads.CouldNotRead:
    """The rule, on a REST pull request object."""
    if not isinstance(pr, dict) or not isinstance(pr.get("user"), dict) or not isinstance(pr.get("labels"), list):
        return reads.COULD_NOT_READ
    return is_fleet_actor(pr["user"], fleet_bot_login(repo)) \
        or any(is_intake_label(l.get("name")) for l in pr["labels"])


def _get(repo: str, path: str):
    """One `gh api` read; None when it fails."""
    try:
        result = subprocess.run(["gh", "api", path], env=env_for(repo), capture_output=True, text=True)
        return json.loads(result.stdout) if result.returncode == 0 else None
    except (RuntimeError, OSError, json.JSONDecodeError):  # no token for the repo, or unreadable output
        return None


def create_args(repo: str, args: list[str]) -> list[str]:
    """The `issue create` arguments for `repo`, with `--label <intake label>` added when a label is set and the
    repo is enabled; `args` unchanged otherwise. A repo that is not enabled never had the label created in it,
    and `gh issue create` fails on a label the repo does not have."""
    wanted = label()
    if not wanted or not _enabled(repo):
        return args
    return [*args, "--label", wanted]
