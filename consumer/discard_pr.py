"""An owner decision that discards a stuck PR releases the issue from it.

When the owner's resolved option says to discard/close/abandon the existing PR, or to re-dispatch
from the default branch, the open PR(s) linked to the issue are closed with a comment linking the
decision, before triage re-runs. Triage never records a BLOCKED_ON wait on a discarded PR
(otherwise the wait is re-recorded on the PR the owner said to discard, and nothing would
ever close it).
"""
from __future__ import annotations
from consumer.branding import PRODUCT_NAME

import re

from consumer import intake
from consumer.credentials import env_for
from consumer.reads import COULD_NOT_READ
from consumer.open_pr_dependency import _run, issue_references_pr, list_open_prs, log, select_linkable_prs

_DISCARD = re.compile(
    r"\b(?:discard|abandon|close|drop|scrap)\w*\b[^.\n]{0,80}\b(?:pr|pull request|branch)\b"
    r"|\bre-?dispatch\b[^.\n]{0,80}\bdefault branch\b"
    r"|\bfrom (?:the )?(?:current )?default branch\b",
    re.IGNORECASE,
)


def option_discards(option_body: str, option_name: str = "") -> bool:
    return bool(_DISCARD.search(f"{option_name}\n{option_body or ''}"))


def discarded_pr_numbers(repo: str, issue_number: int, issue_title: str, issue_body: str,
                         option_body: str, option_name: str, decision: str, any_author: bool = False):
    """Open PRs an owner decision discards: those linked to the issue, or named by the decision. Only those the fleet
    may work (intake.may_work_pr()), so this is the list it may close; `any_author` keeps the rest too, for a caller
    that only avoids waiting on them. COULD_NOT_READ when the decision discards and the open PRs, or whether the fleet
    handles one, could not be read: never "none"."""
    if not option_discards(option_body, option_name):
        return []
    prs = list_open_prs(repo)
    if prs is COULD_NOT_READ:
        return COULD_NOT_READ
    nums = set(select_linkable_prs(prs, issue_number, issue_title, issue_body, repo))
    text = f"{decision}\n{option_name}\n{option_body}"
    for pr in prs:
        n = pr.get("number")
        if n != issue_number and re.search(rf"(?<![\w/])#{n}(?!\d)", text):
            nums.add(n)
    if any_author:
        return sorted(nums)
    mine = []
    for pr in prs:
        n = pr.get("number")
        if n not in nums:
            continue
        allowed = intake.may_work_pr(repo, n, pr.get("author"), pr.get("labels"))
        if allowed is COULD_NOT_READ:
            return COULD_NOT_READ
        if allowed:
            mine.append(n)
        else:
            log(f"discard_pr: {repo}#{n} is not the fleet's and lacks the intake label: left open")
    return sorted(mine)


def resolved_discards(repo: str, issue_number: int, issue_title: str, issue_body: str):
    """PR numbers discarded by the owner's newest resolved decision on the issue ([] if it resolves none, or discards
    none). COULD_NOT_READ when the comments, or the open PRs a discarding decision names, could not be read: never
    "none", which would let triage wait on a PR the owner said to discard."""
    try:
        from consumer.decision_reply import resolve_decision
        from consumer.owner_comments import fetch_raw_comments, fleet_bot_login

        comments = fetch_raw_comments(repo, issue_number)
        if comments is None:
            log(f"discard_pr: could not read: the comments of {repo}#{issue_number}")
            return COULD_NOT_READ
        resolved = resolve_decision(comments, fleet_bot_login(repo))
        if not resolved:
            return []
        option, decision = resolved
        return discarded_pr_numbers(repo, issue_number, issue_title, issue_body, option.body, option.name, decision,
                                    any_author=True)
    except Exception as e:  # noqa: BLE001 -- not "no decision": the caller leaves the step for redelivery
        log(f"discard_pr: could not read: the decision on {repo}#{issue_number}: {e!r}")
        return COULD_NOT_READ


def close_discarded_prs(repo: str, issue_number: int, issue_title: str, issue_body: str,
                        option_body: str, option_name: str, decision: str,
                        numbers: list[int] | None = None) -> list[int]:
    """Closes each discarded PR with a comment linking the decision. Returns the closed numbers. `numbers`: the PRs
    the caller already read (discarded_pr_numbers()). When the open PRs could not be read the step is left for
    redelivery (pool.RecordUnread): never "none to close"."""
    closed = []
    if numbers is None:
        numbers = discarded_pr_numbers(repo, issue_number, issue_title, issue_body, option_body, option_name, decision)
    if numbers is COULD_NOT_READ:
        from consumer import pool

        pool.defer(f"{repo}#{issue_number}: its open PRs could not be read, so the discarded PR is not closed",
                   pool.RecordUnread)
    for n in numbers:
        r = _run(["gh", "pr", "close", str(n), "--repo", repo, "--comment",
                  f"Closed: the owner decided to discard this PR (option '{option_name}'"
                  f"{f' of: {decision}' if decision else ''}) on "
                  f"https://github.com/{repo}/issues/{issue_number}. The issue is re-dispatched from the "
                  f"default branch.\n\n(via {PRODUCT_NAME})"], env=env_for(repo))
        if r.returncode == 0:
            closed.append(n)
        else:
            log(f"discard_pr: {repo}#{issue_number} could not close PR #{n}")
    return closed
