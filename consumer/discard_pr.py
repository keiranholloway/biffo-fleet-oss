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

from consumer.credentials import env_for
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
                         option_body: str, option_name: str, decision: str) -> list[int]:
    """Open PRs an owner decision discards: those linked to the issue, or named by the decision."""
    if not option_discards(option_body, option_name):
        return []
    prs = list_open_prs(repo)
    nums = set(select_linkable_prs(prs, issue_number, issue_title, issue_body, repo))
    text = f"{decision}\n{option_name}\n{option_body}"
    for pr in prs:
        n = pr.get("number")
        if n != issue_number and re.search(rf"(?<![\w/])#{n}(?!\d)", text):
            nums.add(n)
    return sorted(nums)


def resolved_discards(repo: str, issue_number: int, issue_title: str, issue_body: str) -> list[int]:
    """PR numbers discarded by the owner's newest resolved decision on the issue ([] if none)."""
    try:
        from consumer.decision_reply import resolve_decision
        from consumer.owner_comments import fetch_raw_comments, fleet_bot_login

        resolved = resolve_decision(fetch_raw_comments(repo, issue_number), fleet_bot_login(repo))
        if not resolved:
            return []
        option, decision = resolved
        return discarded_pr_numbers(repo, issue_number, issue_title, issue_body, option.body, option.name, decision)
    except Exception:  # noqa: BLE001 -- detection only; the normal pipeline still runs
        return []


def close_discarded_prs(repo: str, issue_number: int, issue_title: str, issue_body: str,
                        option_body: str, option_name: str, decision: str) -> list[int]:
    """Closes each discarded PR with a comment linking the decision. Returns the closed numbers."""
    closed = []
    for n in discarded_pr_numbers(repo, issue_number, issue_title, issue_body, option_body, option_name, decision):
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
