"""Post-merge inspection of a PR's FULL check rollup. GitHub only gates a merge on the
*required* checks, so a deliberately non-required check can be red on a just-merged commit
with nothing noticing. Triggered from two event sources (a merged `pull_request: closed`
and a late `check_suite: completed`) that both call check_merged_pr(), so they converge on
identical, dedup-safe behaviour. A red non-required check produces one `ready` issue (per
check per repo while open), which the normal implement pipeline picks up; its own
MAX_ATTEMPTS -> needs-human escalation is the fallback.
"""
from __future__ import annotations

import json
import subprocess

from consumer.credentials import env_for
from consumer.decide import (
    base_branch_name,
    failed_check_details,
    required_check_contexts,
    split_failed_checks,
)
from consumer.filing_failure import preserve_failed_filing
from consumer.issue_state import STATE_READY
from consumer.owner_comments import trusted_issues

MARKER_TEMPLATE = "<!-- fleet-merged-red-check: repo={repo} check={check} -->"
OPEN_ISSUE_LIMIT = 500


def log(msg: str) -> None:
    print(msg, flush=True)


def _run(args: list[str], env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, env=env, capture_output=True, text=True)


def marker_for(repo_full_name: str, check_name: str) -> str:
    return MARKER_TEMPLATE.format(repo=repo_full_name, check=check_name)


def non_required_failures(failed: list[dict], required: set[str] | None) -> list[dict]:
    """Pure: the failed-check dicts (from failed_check_details) that are not required.
    `required` None (unreadable) is treated as empty: the PR merged, so every required
    check was green, hence any failure is non-required by construction."""
    names = [c["name"] for c in failed]
    _, other = split_failed_checks(names, required or set())
    other_set = set(other)
    return [c for c in failed if c["name"] in other_set]


def find_open_tracking_issue(repo_full_name: str, check_name: str) -> bool | None:
    """True if an OPEN issue the fleet filed already carries this (repo, check) marker, False if none,
    None if the issue list couldn't be read."""
    result = _run(
        ["gh", "issue", "list", "--repo", repo_full_name, "--state", "open",
         "--limit", str(OPEN_ISSUE_LIMIT), "--json", "number,body,author"],
        env=env_for(repo_full_name),
    )
    if result.returncode != 0:
        return None
    try:
        issues = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(issues, list):
        return None
    marker = marker_for(repo_full_name, check_name)
    return any(marker in (i.get("body") or "") for i in trusted_issues(issues))


def file_red_check_issue(repo_full_name: str, check: dict, pr_number: int, head_sha: str) -> bool:
    name = check["name"]
    title = f"Non-required check '{name}' is red on merged PR #{pr_number}"
    body = (
        f"{marker_for(repo_full_name, name)}\n\n"
        f"PR #{pr_number} (commit `{head_sha}`) merged while the non-required check "
        f"`{name}` was failing. GitHub does not gate merges on it, so nothing else surfaced this.\n\n"
        f"Failure detail: {check['detail']}\n\n"
        f"Done when `{name}` passes on the default branch. If the failure turns out to be "
        "a non-issue, explain why and close this issue."
    )
    result = _run(
        ["gh", "issue", "create", "--repo", repo_full_name, "--title", title,
         "--body", body, "--label", STATE_READY],
        env=env_for(repo_full_name),
    )
    if result.returncode != 0:
        preserve_failed_filing("merged_check", repo_full_name, title, body, result)
        return False
    return True


def check_merged_pr(repo_full_name: str, pr_number: int, head_sha: str,
                    base_ref: str | None, context: str = "webhook") -> str:
    """Inspects the merged PR's full rollup and files one deduped `ready` issue per
    non-required failed check. Returns a human-readable outcome."""
    failed = [c for c in failed_check_details(repo_full_name, pr_number) if c.get("runner_lost") is None]
    if not failed:
        return "no completed failed checks"
    base = base_ref or base_branch_name(repo_full_name, pr_number)
    required = required_check_contexts(repo_full_name, base) if base else None
    offenders = non_required_failures(failed, required)
    if not offenders:
        return "only required checks failed (or none non-required)"
    outcomes = []
    for check in offenders:
        tracked = find_open_tracking_issue(repo_full_name, check["name"])
        if tracked:
            outcomes.append(f"{check['name']}: already tracked")
        elif tracked is None:
            # Can't verify dedup; fail loud rather than silent -- file anyway.
            outcomes.append(f"{check['name']}: dedup lookup failed, filed={file_red_check_issue(repo_full_name, check, pr_number, head_sha)}")
        else:
            outcomes.append(f"{check['name']}: filed={file_red_check_issue(repo_full_name, check, pr_number, head_sha)}")
    return "; ".join(outcomes)


def find_merged_pr_by_sha(repo_full_name: str, head_sha: str) -> dict | None:
    """The merged PR whose head commit is head_sha, or None."""
    result = _run(
        ["gh", "pr", "list", "--repo", repo_full_name, "--state", "merged", "--search", head_sha,
         "--json", "number,headRefOid,baseRefName", "--limit", "10"],
        env=env_for(repo_full_name),
    )
    if result.returncode != 0:
        return None
    try:
        prs = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    for pr in prs if isinstance(prs, list) else []:
        if isinstance(pr, dict) and pr.get("headRefOid") == head_sha and pr.get("number"):
            return pr
    return None
