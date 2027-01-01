"""Post-merge inspection of a PR's FULL check rollup. GitHub only gates a merge on the
*required* checks, so a deliberately non-required check can be red on a just-merged commit
with nothing noticing. Triggered from two event sources (a merged `pull_request: closed`
and a late `check_suite: completed`) that both call check_merged_pr(), so they converge on
identical, dedup-safe behaviour. A red non-required check produces one `ready` issue (per
check per repo while open), which the normal implement pipeline picks up; its own
MAX_ATTEMPTS -> needs-human escalation is the fallback. red_check_met() is what close_by_code.py reads to close
such an issue with no closer run (ADR-0026).
"""
from __future__ import annotations

import json
import re
import subprocess
from urllib.parse import quote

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
# How far down the default branch the named check's latest completed run is looked for.
COMMIT_LIMIT = 20

_MARKER_RE = re.compile(r"<!-- fleet-merged-red-check: repo=(\S+) check=(.*?) -->")
_WORKFLOW_RE = re.compile(r"^Failure detail: conclusion: \w+, workflow: (.+?)(?:, details: \S+)?$", re.MULTILINE)


def log(msg: str) -> None:
    print(msg, flush=True)


def _run(args: list[str], env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, env=env, capture_output=True, text=True)


def marker_for(repo_full_name: str, check_name: str) -> str:
    return MARKER_TEMPLATE.format(repo=repo_full_name, check=check_name)


def _filed_check(repo: str, title: str, body: str) -> str | None:
    """The check name a red-check issue of `repo` was filed for: its marker and its title name the same one."""
    markers = _MARKER_RE.findall(body)
    if len(markers) != 1 or markers[0][0] != repo:
        return None
    name = markers[0][1]
    return name if re.fullmatch(rf"Non-required check '{re.escape(name)}' is red on merged PR #\d+", title) else None


def is_cut_name(name: str) -> bool:
    """True when GitHub's name is visibly part of a longer one (`JS Dependency Audit (non-blocking,`): it ends in a
    comma or an ellipsis, or leaves a bracket open."""
    return name.rstrip().endswith((",", "...", "\u2026")) or any(
        name.count(a) != name.count(b) for a, b in ("()", "[]", "{}"))


def red_check_met(repo: str, number: int, title: str, body: str) -> str | None:
    """What was read, when `repo`'s red-check issue is done: the named check's latest completed run on the default
    branch passed, on a commit that includes every merged PR referencing the issue. None when it is not, the name is
    cut or matches more than one check, no fix is found, or anything cannot be read (close_by_code.close_if_met(),
    which has checked the author)."""
    name = _filed_check(repo, title, body)
    if name is None or is_cut_name(name):
        return None
    # Lazy: the wait engine imports the poller's half of the fleet.
    from consumer import checks, escalate, waiting

    branch = escalate._default_branch(repo)
    prs = waiting._referencing_prs(repo, number) if branch else None
    fixes = [sha for sha, base in prs or [] if base == branch]
    if not fixes:
        return None
    commits = waiting._gh_json(repo, ["api", f"repos/{repo}/commits?sha={branch}&per_page={COMMIT_LIMIT}"])
    if not isinstance(commits, list):
        return None
    for commit in commits:
        sha = commit.get("sha") if isinstance(commit, dict) else None
        if not sha:
            return None
        path = f"repos/{repo}/commits/{sha}/check-runs?per_page=100&check_name={quote(name, safe='')}"
        page = waiting._gh_json(repo, ["api", path])
        runs = page.get("check_runs") if isinstance(page, dict) else None
        if not isinstance(runs, list) or page.get("total_count") != len(runs):
            return None
        if len(runs) > 1:  # more than one check of this name: which one was red is a guess
            return None
        if not runs or runs[0].get("status") != "completed":
            continue
        run = runs[0]
        if run.get("name") != name or run.get("conclusion") != "success":
            return None
        workflow = _WORKFLOW_RE.search(body.replace("\r\n", "\n"))
        if workflow:  # the same job name in another workflow is another check
            job = waiting._gh_json(repo, ["api", f"repos/{repo}/actions/jobs/{run.get('id')}"])
            if not isinstance(job, dict) or job.get("workflow_name") != workflow.group(1):
                return None
        if not all(checks._compare(repo, fix, sha) is True for fix in fixes):
            return None
        return (f"The check `{name}` passed on `{sha}`, its latest completed run on `{branch}`. That commit includes "
                f"the fix ({', '.join(f'`{fix}`' for fix in fixes)}, the merged PRs referencing this issue).")
    return None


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
