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

from consumer import intake, just_filed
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
from consumer.reads import COULD_NOT_READ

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
         "--limit", str(OPEN_ISSUE_LIMIT), "--json", "number,body,author,labels"],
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
    return any(marker in (i.get("body") or "")
               and intake.may_work_issue(repo_full_name, i.get("number"), i.get("labels") or []) is True
               for i in trusted_issues(issues))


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
        intake.create_args(repo_full_name, ["gh", "issue", "create", "--repo", repo_full_name, "--title", title,
                                            "--body", body, "--label", STATE_READY]),
        env=env_for(repo_full_name),
    )
    if result.returncode != 0:
        preserve_failed_filing("merged_check", repo_full_name, title, body, result)
        return False
    return True


def check_merged_pr(repo_full_name: str, pr_number: int, head_sha: str,
                    base_ref: str | None, context: str = "webhook") -> str:
    """Inspects the merged PR's full rollup and files one deduped `ready` issue per
    non-required failed check. A check whose dedup lookup could not be read is not filed. Returns a human-readable
    outcome."""
    if not intake.require_pr(repo_full_name, pr_number):
        return "not a pull request the fleet handles, not checked"
    details = failed_check_details(repo_full_name, pr_number)
    if details is COULD_NOT_READ:  # not "no completed failed checks". Not deferred: the handler also ran a deploy.
        return "the check rollup could not be read, not checked"
    unknown = [c["name"] for c in details if c.get("unknown")]
    if unknown:  # a lost runner cannot be told from a failure: no red-check issue is filed for it
        log(f"merged_check: {repo_full_name} PR #{pr_number}: the jobs of {', '.join(unknown)} could not be read, "
            "not filed")
    failed = [c for c in details if c.get("runner_lost") is None and not c.get("unknown")]
    if not failed:
        return ("the failed jobs of " + ", ".join(unknown) + " could not be read, not checked") if unknown \
            else "no completed failed checks"
    base = base_ref or base_branch_name(repo_full_name, pr_number)
    required = required_check_contexts(repo_full_name, base) if base else None
    # `required` None stays "none required": required_check_contexts() gives None for a branch with no protection
    # too, and a red check on such a repo must still be filed. A required check filed by mistake is still a red one.
    offenders = non_required_failures(failed, required)
    if not offenders:
        return "only required checks failed (or none non-required)"
    outcomes = []
    for check in offenders:
        # Held across the lookup and the create: two merges with the same red check file one issue.
        with just_filed.hold(marker_for(repo_full_name, check["name"])):
            tracked = find_open_tracking_issue(repo_full_name, check["name"])
            if tracked:
                outcomes.append(f"{check['name']}: already tracked")
            elif tracked is None:
                # The open issues could not be read, so whether one already tracks this check is unknown: nothing is
                # filed (a duplicate each time the lookup fails). Not deferred: the handler also ran a deploy.
                log(f"merged_check: {repo_full_name} PR #{pr_number} could not read the open issues, so "
                    f"'{check['name']}' is not filed")
                outcomes.append(f"{check['name']}: dedup lookup failed, not filed")
            else:
                filed = file_red_check_issue(repo_full_name, check, pr_number, head_sha)
                outcomes.append(f"{check['name']}: filed={filed}")
    return "; ".join(outcomes)


def find_merged_pr_by_sha(repo_full_name: str, head_sha: str) -> dict | None:
    """The merged PR whose head commit is head_sha, or None (also when the listing could not be read, which is
    logged as "could not read": the late check is then not inspected, as before)."""
    result = _run(
        ["gh", "pr", "list", "--repo", repo_full_name, "--state", "merged", "--search", head_sha,
         "--json", "number,headRefOid,baseRefName", "--limit", "10"],
        env=env_for(repo_full_name),
    )
    if result.returncode != 0:
        log(f"merged_check: could not read the merged PRs of {repo_full_name} for {head_sha[:10]}: "
            f"{(result.stderr or '').strip()[:200]}: no merged-PR check this time")
        return None
    try:
        prs = json.loads(result.stdout)
    except json.JSONDecodeError:
        log(f"merged_check: could not read the merged PRs of {repo_full_name} for {head_sha[:10]}: output is not "
            "JSON: no merged-PR check this time")
        return None
    for pr in prs if isinstance(prs, list) else []:
        if isinstance(pr, dict) and pr.get("headRefOid") == head_sha and pr.get("number"):
            return pr
    return None
