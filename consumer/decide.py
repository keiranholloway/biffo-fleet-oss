"""Decides what to actually DO with a verdict: merge, or hand the PR on (work, wait, decide). The one place
in this pipeline that takes an action with real, hard-to-reverse consequences -- kept small
and separate on purpose, so a change to merge behaviour touches exactly one file.
"""
from __future__ import annotations

import json
import re
import subprocess
import time
from typing import NamedTuple

from consumer.approval_trailers import collect_trailers, format_trailers
from consumer.credentials import env_for
from consumer.dispatch import post_comment, prosecute_pr
from consumer.issue_ref import find_referenced_issue
from consumer.prosecutor_remaining_scope import filed_issue_links
from consumer.routes import KEEP, route_for


def log(msg: str) -> None:
    print(msg, flush=True)


class Decision(NamedTuple):
    """decide()'s result. `action` is the real, structured value a caller branches on -- what
    happens to the PR next (ADR-0020 path 6: a PR is in the issue states):
    FIX (WORKING: the builder runs under the PR's lease), REBASE (WORKING: the rebaser does),
    WAIT (`waiting` on its head sha's check suite), `needs-human` (a person clears it: escalate.fail), or None
    (merged, or nothing to do). `reason` is free text for logging/comments only and must never be parsed
    for meaning.
    """
    merged: bool
    action: str | None
    reason: str
    text: str = ""  # the reasoning work_on() posted: the builder's brief when action is FIX

ACTION_NEEDS_HUMAN = "needs-human"

# What a failed merge (and a verdict) asks the fleet to do next. Not labels: only `waiting` and `needs-human`
# are ever written to a PR, and only through transition()/waiting.wait_on()/escalate.fail().
ACTION_FIX = "fix"
ACTION_REBASE = "rebase"
ACTION_WAIT = "wait"
ACTION_BEHIND = "behind"
ACTION_REVIEW = "review"
ACTION_RERUN = "rerun"  # a required check whose runner died: re-run the job, not a code defect
ACTION_RETRY_MERGE = "retry-merge"  # mergeStateStatus was UNKNOWN and settled to CLEAN: merge again now

# GitHub reports mergeStateStatus=UNKNOWN until it recomputes mergeability after the base moved, usually
# within seconds: re-read it this many times, this far apart (about 30 seconds), before deciding anything.
UNKNOWN_RETRIES = 6
UNKNOWN_RETRY_SECONDS = 5.0

# CodeQL severity levels this pipeline refuses to merge past automatically. Below this
# (medium/low/warning/note) stays visible on GitHub but does not stall the pipeline --
# the bar matches "genuinely dangerous, don't auto-ship", not "the scanner said anything
# at all", or CodeQL's own routine noise would stall the whole fleet.
CODEQL_BLOCKING_SEVERITIES = frozenset({"critical", "high"})


def _run(args: list[str], env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, env=env, capture_output=True, text=True)


# Paths whose change is the owner's call, never the fleet's: the bounds manifest, the
# CODEOWNERS that protects it, and the guard (test + scanner) that enforces it.
BOUNDS_OWNED_PATHS = frozenset({
    "fleet-bounds.yml",
    "CODEOWNERS",
    "consumer/test_bounds.py",
    "consumer/bounds.py",
    "scripts/check_bounds.py",
})
BOUNDS_MANIFEST_PATH = "fleet-bounds.yml"


FILES_API_CAP = 3000  # GitHub lists at most 3,000 files of a PR; at the cap the list may be incomplete


def pr_diff(repo_full_name: str, pr_number: int) -> str | None:
    """The PR's unified diff, or None when it cannot be read. GitHub refuses a diff over 20,000 lines (HTTP 406; e.g. a PR of vendored files): it is then rebuilt from the files API, which carries every path and,
    below its own size limit, each patch -- all the bounds check reads."""
    result = _run(["gh", "pr", "diff", str(pr_number), "--repo", repo_full_name], env=env_for(repo_full_name))
    if result.returncode == 0:
        return result.stdout
    if "too_large" not in (result.stderr or "") and "406" not in (result.stderr or ""):
        return None
    listed = _run(["gh", "api", "--paginate", f"repos/{repo_full_name}/pulls/{pr_number}/files?per_page=100",
                   "--jq", ".[] | {filename, previous_filename, patch}"], env=env_for(repo_full_name))
    if listed.returncode != 0:
        return None
    try:
        files = [json.loads(line) for line in listed.stdout.splitlines() if line.strip()]
    except json.JSONDecodeError:
        return None
    if not files or len(files) >= FILES_API_CAP:
        return None
    out = []
    for f in files:
        out.append(f"diff --git a/{f.get('previous_filename') or f['filename']} b/{f['filename']}")
        if f.get("patch"):
            out.append(f["patch"])
    return "\n".join(out) + "\n"


def parse_diff(diff: str) -> dict[str, list[str]]:
    """{path: [added/removed content lines, each prefixed '+' or '-']} from a unified diff.
    Both sides of a rename are recorded, so a rename away from an owned path is still seen."""
    files: dict[str, list[str]] = {}
    current: list[str] | None = None
    in_hunk = False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            in_hunk = False
            current = None
            parts = line[len("diff --git "):].split(" b/")
            old = parts[0][2:] if parts[0].startswith("a/") else parts[0]
            new = parts[-1]
            files.setdefault(old, [])
            current = files.setdefault(new, [])
            if old != new:
                files[old] = current
        elif line.startswith("@@"):
            in_hunk = True
        elif in_hunk and current is not None and line[:1] in ("+", "-"):
            current.append(line)
    return files


def bounds_touched(diff: str) -> tuple[list[str], bool]:
    """(owned paths this diff touches, whether it is a pure net shrink: it touches only
    the manifest and adds no line to it)."""
    files = parse_diff(diff)
    touched = sorted(p for p in files if p in BOUNDS_OWNED_PATHS)
    shrink = touched == [BOUNDS_MANIFEST_PATH] and set(files) == {BOUNDS_MANIFEST_PATH} and not any(
        line.startswith("+") for line in files[BOUNDS_MANIFEST_PATH]
    ) and any(line.startswith("-") for line in files[BOUNDS_MANIFEST_PATH])
    return touched, shrink


def bounds_change_section(pr_body: str | None) -> str | None:
    """The PR body's '### Bounds change' section text, or None when absent/empty."""
    if not pr_body:
        return None
    lines = pr_body.splitlines()
    for i, line in enumerate(lines):
        if line.strip().lower().rstrip(":") == "### bounds change":
            out = []
            for nxt in lines[i + 1:]:
                if nxt.startswith("#"):
                    break
                out.append(nxt)
            text = "\n".join(out).strip()
            return text or None
    return None


def format_bounds_ask(touched: list[str], shrink: bool, pr_body: str | None) -> str:
    if shrink:
        return "**DECISION for the owner: approve shrink** -- this PR only removes entries from `fleet-bounds.yml`."
    paths = ", ".join(f"`{p}`" for p in touched) or "(unreadable)"
    section = bounds_change_section(pr_body)
    head = f"**DECISION for the owner: bounds change.** This PR touches {paths}, which the fleet never auto-merges.\n\n"
    if section is None:
        return head + (
            "The PR has no `### Bounds change` section. It must state what is added, why existing "
            "members can't express it, the live items that need it, and the expected cost."
        )
    return head + "### Bounds change\n" + section


def current_head_sha(repo_full_name: str, pr_number: int) -> str | None:
    result = _run(
        ["gh", "pr", "view", str(pr_number), "--repo", repo_full_name, "--json", "headRefOid", "--jq", ".headRefOid"],
        env=env_for(repo_full_name),
    )
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def current_labels(repo_full_name: str, pr_number: int) -> set[str] | None:
    result = _run(
        ["gh", "pr", "view", str(pr_number), "--repo", repo_full_name, "--json", "labels", "--jq", "[.labels[].name]"],
        env=env_for(repo_full_name),
    )
    if result.returncode != 0:
        return None
    try:
        return set(json.loads(result.stdout))
    except json.JSONDecodeError:
        return None


def default_squash_body(repo_full_name: str, pr_number: int) -> str | None:
    """The PR's commit messages as GitHub's COMMIT_MESSAGES squash body would list them,
    or None if they can't be read."""
    result = _run(
        ["gh", "pr", "view", str(pr_number), "--repo", repo_full_name, "--json", "commits", "--jq", ".commits"],
        env=env_for(repo_full_name),
    )
    if result.returncode != 0:
        return None
    try:
        commits = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(commits, list):
        return None
    parts = []
    for c in commits:
        if not isinstance(c, dict):
            continue
        part = f"* {c.get('messageHeadline') or ''}"
        if (c.get("messageBody") or "").strip():
            part += f"\n\n{c['messageBody'].strip()}"
        parts.append(part)
    return "\n\n".join(parts)


def merge(repo_full_name: str, pr_number: int, body: str | None = None) -> bool:
    args = ["gh", "pr", "merge", str(pr_number), "--repo", repo_full_name, "--squash", "--delete-branch"]
    if body is not None:
        args += ["--body", body]
    result = _run(args, env=env_for(repo_full_name))
    return result.returncode == 0


def squash_body_with_trailers(repo_full_name: str, pr_number: int, pr_body: str | None) -> str | None:
    """Default squash body plus owner-written approval trailers from the PR's and its linked
    issue's owner comments; None (merge with GitHub's default) when there are none, or the
    default body can't be read (never merge with a body that would drop the commit messages)."""
    numbers = [pr_number]
    issue = find_referenced_issue(pr_body)
    if issue is not None and issue != pr_number:
        numbers.append(issue)
    trailers = collect_trailers(repo_full_name, numbers)
    if not trailers:
        return None
    default = default_squash_body(repo_full_name, pr_number)
    if default is None:
        return None
    return f"{default}\n\n{format_trailers(trailers)}" if default else format_trailers(trailers)


def update_branch(repo_full_name: str, pr_number: int) -> bool:
    """Merges the base branch into the PR's branch via GitHub's own update-branch API --
    purely mechanical (no conflicts possible or this wouldn't be the BEHIND case), no
    agent needed. Pushing the merge commit changes the PR's head SHA, which the existing
    webhook already reacts to as an ordinary `synchronize` event -- a fresh prosecution
    and merge decision follow automatically, nothing further to do here.
    """
    result = _run(
        ["gh", "api", "-X", "PUT", f"repos/{repo_full_name}/pulls/{pr_number}/update-branch"],
        env=env_for(repo_full_name),
    )
    return result.returncode == 0


UPDATE_POLL_SECONDS = 1.0


def head_after_update(repo_full_name: str, pr_number: int, old_sha: str, tries: int = 5) -> str | None:
    """The PR's head sha after update_branch() (GitHub moves it a moment after the call returns);
    the old one if it has not moved yet -- the `synchronize` event then re-dispatches the PR."""
    sha = old_sha
    for _ in range(tries):
        sha = current_head_sha(repo_full_name, pr_number) or sha
        if sha != old_sha:
            break
        time.sleep(UPDATE_POLL_SECONDS)
    return sha


_FAILED_CONCLUSIONS = frozenset({"FAILURE", "TIMED_OUT", "CANCELLED", "STARTUP_FAILURE", "ACTION_REQUIRED"})
_FAILED_STATES = frozenset({"FAILURE", "ERROR"})


_JOB_ID = re.compile(r"/job/(\d+)")
_RUN_ID = re.compile(r"/actions/runs/(\d+)")
# A checkout that cannot clear the runner's workspace (files an earlier job left owned by another user): the host,
# not the change.
_WORKSPACE_MESSAGES = ("eacces", "file was unable to be removed")
_RUNNER_MESSAGES = ("lost communication with the server", "was not acquired by runner") + _WORKSPACE_MESSAGES
# The job was never started: the account's GitHub billing (payments or spending limit), not the change. Re-running
# on the same workflow fails the same way; a branch updated from a base whose workflow runs self-hosted does not.
_BILLING_MESSAGES = ("recent account payments have failed", "spending limit needs to be increased")
_JOB_FAILED = frozenset({"failure", "timed_out", "startup_failure"})
# A cancelled job is stopped from outside its steps (a newer request in its concurrency group, a person, a runner
# shutdown), not failed by the change -- except when it ran past its own timeout-minutes, which reports `cancelled`.
_TIME_LIMIT_MESSAGES = ("exceeded the maximum execution time",)


def job_id_of(url: str | None) -> int | None:
    """The job id: the `/job/<id>` tail of a check's detailsUrl."""
    m = _JOB_ID.search(url or "")
    return int(m.group(1)) if m else None


def _api_json(repo_full_name: str, path: str):
    result = _run(["gh", "api", f"repos/{repo_full_name}/{path}"], env=env_for(repo_full_name))
    if result.returncode != 0:
        return None
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return None


def run_id_of(url: str | None) -> int | None:
    """The workflow run id: the `/actions/runs/<id>` part of a check's detailsUrl."""
    m = _RUN_ID.search(url or "")
    return int(m.group(1)) if m else None


def job_failure_cause(repo_full_name: str, job_id: int | str | None, job: dict | None = None) -> tuple[str, int] | None:
    """Why the job failed when the cause is not the change: ("billing", attempt) when GitHub never started it for the
    account's billing, ("runner", attempt) when its runner died (a failure-level runner annotation, or no steps at
    all), ("cancelled", attempt) when it was cancelled other than by its own time limit, else None. Only those
    messages count: any other annotation ("Node.js 20 is deprecated") is not a cause. `job`: the job, when the
    caller already read it."""
    if job_id is None:
        return None
    if job is None:
        job = _api_json(repo_full_name, f"actions/jobs/{job_id}")
    if not isinstance(job, dict) or job.get("conclusion") not in _JOB_FAILED | {"cancelled"}:
        return None
    attempt = int(job.get("run_attempt") or 1)
    annotations = _api_json(repo_full_name, f"check-runs/{job_id}/annotations")
    failures = [(a.get("message") or "").lower() for a in (annotations if isinstance(annotations, list) else [])
                if isinstance(a, dict) and a.get("annotation_level") == "failure"]
    if job.get("conclusion") == "cancelled":
        return None if any(m in text for text in failures for m in _TIME_LIMIT_MESSAGES) else ("cancelled", attempt)
    if any(m in text for text in failures for m in _BILLING_MESSAGES):
        return "billing", attempt
    if not job.get("steps") or any(m in text for text in failures for m in _RUNNER_MESSAGES):
        return "runner", attempt
    # A runner shut down mid-step: the running step is `cancelled`, no step `failure`, no annotation. A step
    # cancelled for exceeding its own timeout-minutes stays a real failure.
    conclusions = [(st.get("conclusion") or "") for st in job["steps"] if isinstance(st, dict)]
    if (job.get("conclusion") == "failure" and "failure" not in conclusions and "cancelled" in conclusions
            and not any(m in text for text in failures for m in _TIME_LIMIT_MESSAGES)):
        return "runner", attempt
    return None


def runner_lost(repo_full_name: str, job_id: int | str | None) -> int | None:
    """The job's `run_attempt` when it failed for an infrastructure reason (job_failure_cause), else None."""
    cause = job_failure_cause(repo_full_name, job_id)
    return cause[1] if cause else None


def behind_base(repo_full_name: str, pr_number: int) -> bool:
    """True when the PR's head is behind its base branch: updating it restarts CI on the base's workflows."""
    view = _run(["gh", "pr", "view", str(pr_number), "--repo", repo_full_name, "--json", "baseRefName,headRefOid"],
                env=env_for(repo_full_name))
    try:
        pr = json.loads(view.stdout) if view.returncode == 0 else {}
    except json.JSONDecodeError:
        return False
    compare = _api_json(repo_full_name, f"compare/{pr.get('baseRefName')}...{pr.get('headRefOid')}") if pr else None
    return isinstance(compare, dict) and int(compare.get("behind_by") or 0) > 0


def rerun_job(repo_full_name: str, job_id: int | str) -> bool:
    result = _run(["gh", "api", "-X", "POST", f"repos/{repo_full_name}/actions/jobs/{job_id}/rerun"],
                  env=env_for(repo_full_name))
    return result.returncode == 0


def rerun_jobs(repo_full_name: str, jobs: list[tuple[int | None, int | str]]) -> bool:
    """Re-runs (run_id, job_id) pairs: one rerun-failed-jobs call for a run with several of them (re-running one job
    starts the run's next attempt, so its other jobs can no longer be re-run one by one), one job re-run otherwise.
    True only if every call succeeded."""
    by_run: dict = {}
    for run_id, job_id in jobs:
        by_run.setdefault(run_id if run_id is not None else ("job", job_id), []).append(job_id)
    ok = True
    for run_id, job_ids in by_run.items():
        if isinstance(run_id, tuple) or len(job_ids) == 1:
            ok = rerun_job(repo_full_name, job_ids[0]) and ok
        else:
            result = _run(["gh", "api", "-X", "POST", f"repos/{repo_full_name}/actions/runs/{run_id}/rerun-failed-jobs"],
                          env=env_for(repo_full_name))
            ok = result.returncode == 0 and ok
    return ok


def failed_check_details(repo_full_name: str, pr_number: int) -> list[dict]:
    """Checks on the PR that have already COMPLETED unsuccessfully, as dicts with `name`,
    `detail` (conclusion/state plus any URL the rollup carries). Empty if none or if the
    rollup can't be read (callers then treat the block as merely pending). Only genuinely
    COMPLETED checks count; one still running produces no entry.
    """
    result = _run(
        ["gh", "pr", "view", str(pr_number), "--repo", repo_full_name, "--json", "statusCheckRollup", "--jq", ".statusCheckRollup"],
        env=env_for(repo_full_name),
    )
    if result.returncode != 0:
        # Still treated as "pending" by callers, but never silently: an App missing
        # checks:read hid every red PR this way for hours.
        log(f"decide: could not read the check rollup of {repo_full_name}#{pr_number}: "
            f"{(result.stderr or '').strip()[:200]}")
        return []
    try:
        rollup = json.loads(result.stdout)
    except json.JSONDecodeError:
        return []
    if not isinstance(rollup, list):
        return []
    found = []
    spans = {}
    for c in _newest_runs(rollup):
        if not isinstance(c, dict):
            continue
        if c.get("status") == "COMPLETED" and c.get("conclusion") in _FAILED_CONCLUSIONS:
            name = c.get("name") or c.get("workflowName") or "unnamed check"
            detail = f"conclusion: {c.get('conclusion')}"
            if c.get("workflowName"):
                detail += f", workflow: {c.get('workflowName')}"
            if c.get("detailsUrl"):
                detail += f", details: {c.get('detailsUrl')}"
            job_id = job_id_of(c.get("detailsUrl"))
            job = _api_json(repo_full_name, f"actions/jobs/{job_id}") if job_id is not None else None
            cause = job_failure_cause(repo_full_name, job_id, job)
            if isinstance(job, dict):
                spans[job_id] = (job.get("started_at") or "", job.get("completed_at") or "")
            found.append({"name": name, "detail": detail, "job_id": job_id, "run_id": run_id_of(c.get("detailsUrl")),
                          "runner_lost": cause[1] if cause else None, "billing": bool(cause and cause[0] == "billing"),
                          "cancelled": bool(cause and cause[0] == "cancelled"),
                          "attempt": int(job.get("run_attempt") or 1) if isinstance(job, dict) else None})
        elif c.get("state") in _FAILED_STATES:  # legacy commit-status contexts
            name = c.get("context") or "unnamed check"
            detail = f"state: {c.get('state')}"
            if c.get("targetUrl"):
                detail += f", details: {c.get('targetUrl')}"
            found.append({"name": name, "detail": detail, "job_id": None, "runner_lost": None})
    _excuse_downstream_of_lost_runners(found, spans)
    return found


def _excuse_downstream_of_lost_runners(found: list[dict], spans: dict) -> None:
    """A gate that `needs:` a job whose runner was lost fails with a real failed step, and re-running the gate alone
    reads the same lost result. A failed job of the same run that started once a lost job had completed (as every job
    that `needs:` it does) is therefore not the change's: it takes the loss's attempt as `runner_lost`, and names the
    lost jobs in `after_lost` so they are re-run with it. A failure that was already running then still counts, as
    does everything once no lost job is left in the run. Cancellations and billing are not lost runners: a fail-fast
    matrix cancels the siblings of a real failure. `spans`: job id -> the job's (started_at, completed_at)."""
    lost = [d for d in found if d.get("runner_lost") is not None and not d.get("cancelled") and not d.get("billing")]
    for d in found:
        if d.get("runner_lost") is not None:
            continue
        started = spans.get(d.get("job_id"), ("", ""))[0]
        upstream = [x for x in lost if started and d.get("run_id") is not None and x.get("run_id") == d["run_id"]
                    and "" < spans.get(x["job_id"], ("", ""))[1] <= started]
        if upstream:
            d["runner_lost"] = max(x["runner_lost"] for x in upstream)
            d["after_lost"] = [x["job_id"] for x in upstream]


def _newest_runs(rollup: list) -> list:
    """The rollup with each check run reduced to its newest run per (workflow, name): a re-run supersedes the run
    before it, as it does for GitHub's own mergeability. A PR can carry a cancelled
    run superseded minutes later by a successful re-run; counting the cancelled one made a
    green PR read as failed. Commit-status contexts and entries without a time pass through unchanged."""
    newest: dict = {}
    rest = []
    for c in rollup:
        if not isinstance(c, dict) or not c.get("name") or not (c.get("completedAt") or c.get("startedAt")):
            rest.append(c)
            continue
        key = (c.get("workflowName") or "", c["name"])
        when = c.get("completedAt") or c.get("startedAt") or ""
        if key not in newest or when >= (newest[key].get("completedAt") or newest[key].get("startedAt") or ""):
            newest[key] = c
    return rest + list(newest.values())


def split_failed_checks(failed: list[str], required: set[str] | frozenset[str]) -> tuple[list[str], list[str]]:
    """The one definition of required vs. non-required failures: (required_failed,
    non_required_failed), preserving order."""
    return [n for n in failed if n in required], [n for n in failed if n not in required]


def required_check_contexts(repo_full_name: str, base_branch: str) -> set[str] | None:
    """The base branch's real required_status_checks.contexts, or None if it can't be
    read (no protection, no permission, API error) -- callers must not assume "empty".
    """
    result = _run(
        ["gh", "api", f"repos/{repo_full_name}/branches/{base_branch}/protection", "--jq", ".required_status_checks.contexts"],
        env=env_for(repo_full_name),
    )
    if result.returncode != 0:
        return None
    try:
        contexts = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(contexts, list):
        return None
    return {c for c in contexts if isinstance(c, str)}


def base_branch_name(repo_full_name: str, pr_number: int) -> str | None:
    result = _run(
        ["gh", "pr", "view", str(pr_number), "--repo", repo_full_name, "--json", "baseRefName", "--jq", ".baseRefName"],
        env=env_for(repo_full_name),
    )
    name = result.stdout.strip() if result.returncode == 0 else ""
    return name or None


REVIEW_MISSING = frozenset({"REVIEW_REQUIRED", "CHANGES_REQUESTED"})


def read_merge_state(repo_full_name: str, pr_number: int) -> tuple[str, str]:
    """(mergeStateStatus, reviewDecision) of the PR; empty strings when unreadable."""
    result = _run(
        ["gh", "pr", "view", str(pr_number), "--repo", repo_full_name, "--json", "mergeStateStatus,reviewDecision"],
        env=env_for(repo_full_name),
    )
    status, review = "", ""
    if result.returncode == 0:
        try:
            data = json.loads(result.stdout)
            status = str(data.get("mergeStateStatus") or "")
            review = str(data.get("reviewDecision") or "")
        except (json.JSONDecodeError, AttributeError):
            pass
    return status, review


def settle_merge_state(repo_full_name: str, pr_number: int) -> str:
    """mergeStateStatus, re-read while GitHub still reports UNKNOWN (about 30 seconds at most)."""
    status, _ = read_merge_state(repo_full_name, pr_number)
    for _ in range(UNKNOWN_RETRIES if status == "UNKNOWN" else 0):
        time.sleep(UNKNOWN_RETRY_SECONDS)
        status, _ = read_merge_state(repo_full_name, pr_number)
        if status != "UNKNOWN":
            break
    return status


def first_run_failures(details: list[dict], names: list[str]) -> list[str]:
    """Of the failed checks `names`, those whose every failed job is still on its first run: a failure is re-run once
    on the same head before it counts as the change's (a check can fail on a transient registry 404 that hits other
    PRs in the same minute, and the PR would go to the builder as a code defect).
    A check with no readable job (a commit status) is never re-run."""
    fresh = []
    for name in dict.fromkeys(names):
        jobs = [d for d in details if d["name"] == name and d.get("runner_lost") is None]
        if jobs and all(d.get("job_id") and d.get("attempt") == 1 for d in jobs):
            fresh.append(name)
    return fresh


CI_BRIEF_JOBS = 3
CI_BRIEF_LINES = 40
CI_BRIEF_CHARS = 3000


def ci_failure_brief(repo_full_name: str, pr_number: int) -> str:
    """The builder's view of its PR's failed CI: each failed job (at most CI_BRIEF_JOBS), how to read its whole log,
    and the tail of that log. Empty when nothing failed. The builder used to get the failed checks' names only, never the test or error that failed."""
    try:
        return _ci_failure_brief(repo_full_name, pr_number)
    except Exception as e:  # noqa: BLE001 -- the brief is context; never the reason a builder does not run
        log(f"decide: could not read the failed CI of {repo_full_name}#{pr_number}: {e!r}")
        return ""


def _ci_failure_brief(repo_full_name: str, pr_number: int) -> str:
    failed = [d for d in failed_check_details(repo_full_name, pr_number)
              if d.get("runner_lost") is None and d.get("job_id")]
    if not failed:
        return ""
    parts = ["", "", "## Failed CI on this head (read these logs first)"]
    for d in failed[:CI_BRIEF_JOBS]:
        cmd = f"gh run view {d.get('run_id')} --repo {repo_full_name} --job {d['job_id']} --log-failed"
        parts += ["", f"### {d['name']}", f"Whole log: `{cmd}`"]
        log_run = _run(["gh", "run", "view", "--repo", repo_full_name, "--job", str(d["job_id"]), "--log-failed"],
                       env=env_for(repo_full_name))
        lines = [line.split("\t", 2)[-1] for line in (log_run.stdout or "").splitlines() if line.strip()]
        tail = "\n".join(lines[-CI_BRIEF_LINES:])[-CI_BRIEF_CHARS:]
        if log_run.returncode == 0 and tail:
            parts += ["```", tail, "```"]
    if len(failed) > CI_BRIEF_JOBS:
        parts += ["", f"{len(failed) - CI_BRIEF_JOBS} more failed job(s): `gh pr checks {pr_number} --repo {repo_full_name}`"]
    return "\n".join(parts)


def never_reported_required_checks(repo_full_name: str, pr_number: int) -> list[str]:
    """Required status contexts that have no check run and no status on the PR's head at all, while every check
    suite on that head has already completed: nothing is still to report, so waiting cannot resolve it (e.g. a job became a matrix and its context no longer reported). Empty when anything
    is unreadable or a suite is still running -- the caller then waits, as it always did."""
    try:
        head = current_head_sha(repo_full_name, pr_number)
        base = base_branch_name(repo_full_name, pr_number) if head else None
        required = required_check_contexts(repo_full_name, base) if base else None
        if not head or not required:
            return []
        data = _api_json(repo_full_name, f"commits/{head}/check-suites")
        suites = data.get("check_suites") if isinstance(data, dict) else None
        if not isinstance(suites, list):
            return []
        # A suite with no check runs is not counted (a runner app leaves one `queued` on every commit: waiting.py).
        counted = [x for x in suites if isinstance(x, dict) and x.get("latest_check_runs_count") != 0]
        if not counted or any(str(x.get("status") or "").lower() != "completed" for x in counted):
            return []
        runs = _api_json(repo_full_name, f"commits/{head}/check-runs?per_page=100")
        statuses = _api_json(repo_full_name, f"commits/{head}/status")
        if not isinstance(runs, dict) or not isinstance(runs.get("check_runs"), list) or not isinstance(statuses, dict):
            return []
        if int(runs.get("total_count") or 0) > len(runs["check_runs"]):
            return []  # paged: cannot say a context is absent
        reported = {r.get("name") for r in runs["check_runs"] if isinstance(r, dict)}
        reported |= {s.get("context") for s in statuses.get("statuses") or [] if isinstance(s, dict)}
        return sorted(required - reported)
    except Exception as e:  # noqa: BLE001 -- unreadable is "may still resolve"
        log(f"decide: could not look for never-reported checks of {repo_full_name}#{pr_number}: {e!r}")
        return []


def merge_block_reason(repo_full_name: str, pr_number: int) -> tuple[str, str]:
    """Diagnoses why a SURVIVES PR failed to actually merge, from GitHub's own
    mergeStateStatus (and reviewDecision), as (action, reason): what the fleet does next.
    ACTION_REBASE for a real conflict, ACTION_FIX for required checks that already failed or never reported,
    ACTION_BEHIND for a branch behind its base (the caller updates it), ACTION_REVIEW when a
    required review is missing (a DECISION), ACTION_WAIT for everything else (a check that may
    still complete, or any other block): the PR waits on its head sha's check suite.
    """
    status, review = read_merge_state(repo_full_name, pr_number)
    if status == "UNKNOWN":
        # Not a failure: GitHub is still computing. Wait it out; never decide on UNKNOWN while tries remain.
        for _ in range(UNKNOWN_RETRIES):
            time.sleep(UNKNOWN_RETRY_SECONDS)
            status, review = read_merge_state(repo_full_name, pr_number)
            if status != "UNKNOWN":
                break
        if status == "CLEAN":
            return ACTION_RETRY_MERGE, "GitHub's mergeability was still being computed and is now CLEAN -- merging again"
    review_msg = f"a required review is missing (reviewDecision={review}) -- a person has to review this PR"

    if status == "DIRTY":
        return ACTION_REBASE, "real git merge conflicts -- needs a rebase or merge from the base branch"
    if status in ("BEHIND", "BLOCKED"):
        # Failed checks win over BEHIND: in a busy strict-protection repo a red PR is almost
        # always also behind, and only updating the branch restarts CI, so it never reaches the
        # builder.
        details = failed_check_details(repo_full_name, pr_number)
        # A runner loss or a cancellation is not a code failure: only the real failures can need a fix.
        real = {d["name"] for d in details if d.get("runner_lost") is None}
        failed = [d["name"] for d in details if d["name"] in real]
        lost = [d["name"] for d in details if d["name"] not in real]
        if failed or lost:
            base = base_branch_name(repo_full_name, pr_number)
            required = required_check_contexts(repo_full_name, base) if base else None
            blocking = failed if required is None else [n for n in failed if n in required]
            if blocking and (required is not None or status == "BLOCKED") and (
                    status == "BEHIND" or behind_base(repo_full_name, pr_number)):
                # The failure may be the base's own: update first, wait on the new head's checks, and send the
                # builder only if they fail again. An update is progress, not a builder attempt
                # (e.g. a dependency audit failing for want of a pin the base has).
                return ACTION_BEHIND, (
                    f"check(s) failed on a head that is behind its base: {', '.join(blocking)} -- updating the "
                    "branch from its base first, the builder is sent only if they fail again on the new head"
                )
            fresh = first_run_failures(details, failed if required is None else
                                       [n for n in failed if n in required])
            if fresh and (required is not None or status == "BLOCKED"):
                return ACTION_RERUN, (
                    f"check(s) failed on their first run: {', '.join(fresh)} -- re-run once before the builder is "
                    "sent (a registry or network blip is not a code failure)"
                )
            if required is None:
                if status == "BLOCKED" and failed:
                    # Can't tell which are required: don't claim they are.
                    return ACTION_FIX, (
                        f"check(s) already completed and failed: {', '.join(failed)} "
                        "(could not determine which are required) -- will not resolve on its own, needs a fix"
                    )
            else:
                required_failed, other_failed = split_failed_checks(failed, required)
                if required_failed:
                    msg = (
                        f"required check(s) already completed and failed: {', '.join(required_failed)} -- "
                        "will not resolve on its own, needs a fix"
                    )
                    if other_failed:
                        msg += f". Other check(s) also failed (not blocking): {', '.join(other_failed)}"
                    return ACTION_FIX, msg
                lost_required = [n for n in dict.fromkeys(lost) if n in required]
                if lost_required and status != "BEHIND":
                    if behind_base(repo_full_name, pr_number):  # GitHub reports BLOCKED, not BEHIND, while a check is red
                        return ACTION_BEHIND, (
                            f"required check(s) failed for an infrastructure reason: {', '.join(lost_required)}, and the "
                            "branch is behind its base -- updating it restarts CI"
                        )
                    cancelled = {d["name"] for d in details if d.get("cancelled")}
                    why = ("were cancelled" if cancelled >= set(lost_required) else "lost their runner"
                           if not cancelled & set(lost_required) else "lost their runner or were cancelled")
                    return ACTION_RERUN, (
                        f"required check(s) {why}: {', '.join(lost_required)} -- not a code failure, the job is re-run"
                    )
            # Only non-required checks failed: they are not the cause of the block.
        if status == "BEHIND":
            return ACTION_BEHIND, "branch protection requires this PR to be up to date with its base branch first"
        if review in REVIEW_MISSING:
            return ACTION_REVIEW, review_msg
        if status == "BLOCKED" and (missing := never_reported_required_checks(repo_full_name, pr_number)):
            return ACTION_FIX, (
                f"required check(s) never reported on this head: {', '.join(missing)} -- every check suite has "
                "completed, so it will not resolve on its own; the fix is usually in the PR's own CI config"
            )
        return ACTION_WAIT, "a required status check is not yet satisfied -- may resolve once checks complete"
    if review in REVIEW_MISSING:
        return ACTION_REVIEW, review_msg
    return ACTION_WAIT, f"could not merge (GitHub reports mergeStateStatus={status or 'UNKNOWN'})"


def open_high_severity_codeql_alerts(repo_full_name: str, pr_number: int) -> list[dict] | None:
    """Open CodeQL code-scanning alerts introduced by this PR, at CODEQL_BLOCKING_SEVERITIES
    or above. GitHub's own mergeStateStatus -- the only thing merge_block_reason() reads --
    does NOT reflect CodeQL unless it is configured as a required status check, and it
    usually is not: a PR can carry open high-severity
    alerts (introduced by this pipeline's own generated fix) and would merge
    automatically regardless, since every REQUIRED check was green.

    Returns None -- treated as "nothing to block on", not "unknown" -- when the API call
    itself fails. Deliberately fails OPEN here, the opposite of current_head_sha()'s
    fail-closed default just below: the overwhelmingly common reason this call fails is
    that the target repo has no CodeQL analysis configured at all (true of most of this
    fleet's enabled repos, including this one), not a transient error hiding a real
    finding. Fail-closed here would stall every merge on every repo that simply doesn't
    run CodeQL, not just ones that do and have a real finding.
    """
    result = _run(
        ["gh", "api", f"repos/{repo_full_name}/code-scanning/alerts?pr={pr_number}&state=open"],
        env=env_for(repo_full_name),
    )
    if result.returncode != 0:
        return None
    try:
        alerts = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(alerts, list):
        return None
    return [
        alert for alert in alerts
        if isinstance(alert, dict)
        and alert.get("rule", {}).get("security_severity_level") in CODEQL_BLOCKING_SEVERITIES
    ]


def format_codeql_comment(alerts: list[dict]) -> str:
    lines = []
    for alert in alerts:
        rule = alert.get("rule", {})
        location = alert.get("most_recent_instance", {}).get("location", {})
        severity = rule.get("security_severity_level", "unknown").upper()
        description = rule.get("description") or rule.get("id") or "unknown rule"
        path = location.get("path", "?")
        line = location.get("start_line", "?")
        lines.append(f"- **{severity}**: {description} ({path}:{line})")
    return (
        f"Prosecutor verdict **SURVIVES** and all required checks passed, but "
        f"{len(alerts)} open CodeQL alert(s) at {'/'.join(sorted(CODEQL_BLOCKING_SEVERITIES))} "
        f"severity were found on this PR -- not merged automatically:\n\n" + "\n".join(lines)
    )


def needs_human(repo_full_name: str, pr_number: int, situation: str, agent: str, outcome: str, cause: str,
                detail: str = "") -> Decision:
    """The PR goes to `needs-human` with what stopped it (escalate.fail()); a person clears it. Never merges."""
    from consumer import routes  # lazy: routes imports transition, which imports this module

    if (agent, outcome) in routes.ROUTES and routes.ROUTES[(agent, outcome)].human == routes.FAILURE:
        # A failure route resolves its precondition first (a named condition, a gap, a running suite): only
        # when none applies is it `needs-human` (consumer/precondition.py).
        ok = routes.apply_route(agent, outcome, repo_full_name, pr_number, item_kind="pr", cause=cause,
                                detail=detail or cause)
    else:
        from consumer.escalate import fail

        from consumer.transition import Item

        ok = fail(Item(repo_full_name, pr_number, "pr"), agent, outcome, cause, detail or cause)
    return Decision(merged=False, action=ACTION_NEEDS_HUMAN,
                    reason=f"{situation}: {'needs-human' if ok else 'label FAILED'}, not merged")


def _head_with_ci_running(repo_full_name: str, pr_number: int) -> str | None:
    """The PR's head while a check suite on it is still running, else None (also when either cannot be read: the
    builder then runs, as it always did)."""
    try:
        head = current_head_sha(repo_full_name, pr_number)
        data = _api_json(repo_full_name, f"commits/{head}/check-suites") if head else None
        suites = data.get("check_suites") if isinstance(data, dict) else None
        # A suite with no check runs is not counted (a runner app leaves one `queued` on every commit: waiting.py).
        running = isinstance(suites, list) and any(str(x.get("status") or "").lower() != "completed"
                                                    for x in suites if x.get("latest_check_runs_count") != 0)
        return head if running else None
    except Exception as e:  # noqa: BLE001
        log(f"decide: could not read the CI of {repo_full_name}#{pr_number}'s head: {e!r}")
        return None


def work_on(repo_full_name: str, pr_number: int, action: str, situation: str, comment: str | None = None) -> Decision:
    """WORKING: the builder (ACTION_FIX) or rebaser (ACTION_REBASE) runs on this PR under its
    lease. Writes no label; `comment` (the reasoning the builder reads as its brief) is posted
    first. The caller (poll.py) dispatches the agent through budget.allow().

    The builder runs only on the finished CI of the head it would change: while a check suite on that head is still
    running, the PR waits on it instead, and its completion re-dispatches the PR (otherwise several builder runs in minutes, each push cancelling the CI of the one before, so no builder saw the test the
    second run broke)."""
    if action == ACTION_FIX and (head := _head_with_ci_running(repo_full_name, pr_number)):
        return wait_for_checks(repo_full_name, pr_number, head,
                               f"{situation}: CI on {head[:8]} is still running, the builder waits for its result")
    if comment:
        post_comment(repo_full_name, pr_number, comment)
    return Decision(merged=False, action=action, reason=f"{situation}: {action} under the PR's lease, not merged",
                    text=comment or "")


def wait_for_checks(repo_full_name: str, pr_number: int, head_sha: str, situation: str) -> Decision:
    """`waiting` on event(check_suite, <head sha>), recorded by waiting.wait_on(); a completed
    check suite for that sha re-dispatches the PR."""
    from consumer import waiting  # lazy: waiting imports transition, which imports this module
    from consumer.transition import Item

    waited = waiting.wait_on(Item(repo_full_name, pr_number, "pr"), [], situation,
                             events=[("check_suite", head_sha)])
    state = "waiting on its check suite" if waited else "wait FAILED"
    return Decision(merged=False, action=ACTION_WAIT, reason=f"{situation}: {state}, not merged")


def route_verdict(repo_full_name: str, pr_number: int, route, token: str, prosecutor_text: str = "",
                  pr_title: str = "") -> Decision:
    """The next step a verdict's route names. A KEEP route (BROKEN, INERT) is WORKING. UNVERIFIED below HIGH
    confidence (the prosecutor could not verify the claim, or lacks an ability) goes to `needs-human`."""
    if route.state == KEEP:
        return work_on(repo_full_name, pr_number, ACTION_FIX, token)
    from consumer.abilities import parse_missing
    from consumer.escalate import item_cause
    from consumer.prosecutor_confidence import parse_confidence_block

    missing = parse_missing(prosecutor_text)
    confidence = (parse_confidence_block(prosecutor_text) or ("none stated", ""))[0]
    named = f", names missing ability `{missing.name}`" if missing is not None else ""
    return needs_human(repo_full_name, pr_number, f"{token}: the claim could not be verified", "prosecutor", token,
                       item_cause(f"the prosecutor could not verify the claim (confidence {confidence}){named}", pr_title),
                       prosecutor_text or f"Prosecutor verdict {token}, with no reasoning recorded.")


def decide(
    repo_full_name: str,
    pr_number: int,
    token: str | None,
    verdict_head_sha: str,
    confidence: str | None = None,
    pr_title: str = "",
    pr_body: str | None = None,
    prosecutor_text: str = "",
) -> Decision:
    """Acts on a verdict. Returns a Decision naming what happened, for the caller to log
    and to branch on (`.merged`, `.action`) -- never by parsing `.reason`'s free text.

    The one real safety check: re-reads the PR's CURRENT head SHA immediately before
    merging and refuses unless it still matches the SHA the verdict was actually recorded
    against. A verdict about commit A must never authorize merging commit B -- a
    `synchronize` event landing between the verdict being recorded and this decision
    running is exactly the race this closes, fail closed (no merge) if the check itself
    cannot be read.

    An UNVERIFIED verdict with confidence == "HIGH" on a PR that references its issue takes that exact same path
    below (no separate check): the issue's post-merge step checks what the prosecutor could not
    (closure.unverified_at_merge()). LOW, missing, no linked issue or anything else goes to `needs-human`
    (route_verdict(), with `prosecutor_text`, the prosecutor's full output).

    SURVIVES-INCOMPLETE takes the same merge path as SURVIVES, but only once its remaining
    scope has been forked (the PR carries the remaining-scope `filed` marker). Without the
    marker the prosecutor is re-dispatched ONCE to produce the block; if the scope still
    can't be forked, the PR goes to `needs-human`.
    """
    confidence_merge = token == "UNVERIFIED" and confidence == "HIGH" and find_referenced_issue(pr_body) is not None

    # Ratchet: a PR touching the bounds manifest, CODEOWNERS or the guard is never
    # auto-merged, whatever the verdict. It becomes a DECISION for the owner. Fails
    # closed: an unreadable diff is held too.
    diff = pr_diff(repo_full_name, pr_number)
    if diff is None:
        return needs_human(
            repo_full_name, pr_number,
            f"{token}: could not read the PR diff to check for bounds changes (fail closed)",
            "merge", "DIFF_UNREADABLE", "the PR diff could not be read to check for bounds changes",
        )
    # Verdict and checks are routed first, as for any PR: a bounds PR is held for the owner only once it
    # would otherwise merge (see bounds_hold below).
    touched, shrink = bounds_touched(diff)

    def bounds_hold() -> Decision:
        return needs_human(
            repo_full_name, pr_number, f"{token}: touches bounds-owned path(s), owner sign-off required",
            "merge", "BOUNDS_SIGN_OFF", f"touches bounds-owned path(s) {', '.join(touched)}, owner sign-off required",
            format_bounds_ask(touched, shrink, pr_body),
        )

    if token is None:
        return _no_progress(repo_full_name, pr_number)

    route = route_for("prosecutor", token)
    # A KEEP route (BROKEN, INERT: the builder works on the PR) is unconditional: a confidence
    # merge can only ever override `needs-human`, never a defect verdict.
    if route.state == KEEP or (route.state is not None and not confidence_merge):
        return route_verdict(repo_full_name, pr_number, route, token, prosecutor_text, pr_title)

    fork_links: list[str] | None = None
    if token == "SURVIVES-INCOMPLETE":
        fork_links = filed_issue_links(repo_full_name, pr_number)
        if fork_links is None:
            reprosecution: dict = {}
            new_token = prosecute_pr(
                repo_full_name, pr_number, verdict_head_sha, pr_title, pr_body, result=reprosecution
            )
            if new_token is None:
                return _no_progress(repo_full_name, pr_number)
            new_route = route_for("prosecutor", new_token)
            if new_route.state == KEEP:
                return route_verdict(repo_full_name, pr_number, new_route, new_token, reprosecution.get("full_text") or "", pr_title)
            if new_token == "SURVIVES-INCOMPLETE":
                fork_links = filed_issue_links(repo_full_name, pr_number)
                if fork_links is None:
                    reason = "the re-prosecution produced no fileable '### Remaining scope' block, or filing it failed"
                    return needs_human(
                        repo_full_name, pr_number, f"{token}: remaining scope could not be forked",
                        "prosecutor", "SCOPE_NOT_FORKED", f"remaining scope could not be forked: {reason}",
                    )
            else:
                token = new_token  # re-prosecution changed the verdict: judge it on its own terms
                if new_route.state is not None:
                    return route_verdict(repo_full_name, pr_number, new_route, token, reprosecution.get("full_text") or "", pr_title)

    # Only remaining cases: SURVIVES, SURVIVES-INCOMPLETE (scope forked), or UNVERIFIED with HIGH confidence -- mergeable.
    label_token = "UNVERIFIED (HIGH confidence)" if confidence_merge else token
    live_sha = current_head_sha(repo_full_name, pr_number)
    if live_sha is None:
        # Never left stateless: re-dispatched once after a short delay (a second failure is a DECISION).
        return retry_clean_merge(
            repo_full_name, pr_number, verdict_head_sha, token,
            f"{label_token}: could not read current head sha, not merged (fail closed)",
            "the PR's current head sha could not be read")
    if live_sha != verdict_head_sha:
        # The new head has its own check suite: wait on it.
        return wait_for_checks(
            repo_full_name, pr_number, live_sha,
            f"{label_token}: stale verdict (was for {verdict_head_sha}, PR is now at {live_sha}), not merged")

    codeql_alerts = open_high_severity_codeql_alerts(repo_full_name, pr_number)
    if codeql_alerts:
        # Same comment-then-auto-fix flow a prosecutor's own blocking verdict already uses -- a
        # real, fixable-sounding defect, whatever found it: the next new check this pipeline
        # gates on reuses this path with zero changes here.
        return work_on(
            repo_full_name, pr_number, ACTION_FIX,
            f"{label_token}: {len(codeql_alerts)} open high/critical CodeQL alert(s)",
            comment=format_codeql_comment(codeql_alerts),
        )

    squash_body = squash_body_with_trailers(repo_full_name, pr_number, pr_body)

    if touched and read_merge_state(repo_full_name, pr_number)[0] in ("CLEAN", "UNSTABLE", "HAS_HOOKS"):
        return bounds_hold()

    def try_merge() -> bool:
        if touched:
            return False  # the ratchet: the fleet never merges a bounds PR
        return merge(repo_full_name, pr_number) if squash_body is None else merge(repo_full_name, pr_number, body=squash_body)

    if try_merge():
        return _merged(repo_full_name, pr_number, label_token, fork_links)

    action, reason = merge_block_reason(repo_full_name, pr_number)
    if touched and action == ACTION_RETRY_MERGE:
        return bounds_hold()
    situation = f"{label_token}: merge failed ({reason})"
    comment = f"Prosecutor verdict **{token}**, but could not merge: {reason}."

    if action == ACTION_RETRY_MERGE:
        if try_merge():
            return _merged(repo_full_name, pr_number, label_token, fork_links)
        action, reason = ACTION_WAIT, CLEAN_MERGE_FAILED + " after its mergeability settled"
        situation = f"{label_token}: merge failed ({reason})"

    if action == ACTION_BEHIND:
        from consumer import merge_order  # lazy: merge_order imports this module

        ahead = merge_order.ahead_of(repo_full_name, pr_number)
        if ahead is not None:
            return merge_order.wait_for_turn(repo_full_name, pr_number, ahead, f"{label_token}: behind base")
        if update_branch(repo_full_name, pr_number):
            # A mechanical fix, not a hold: the PR waits on the check suite of the head the
            # update produces.
            new_sha = head_after_update(repo_full_name, pr_number, live_sha)
            from consumer import budget  # lazy
            from consumer import poll  # lazy: poll imports this module

            # Progress, not a builder attempt: if the checks fail again on the new head, the builder is sent
            # even with the budget spent (the merge commit is a fleet push, so GitHub shows no human progress).
            budget.record_progress(repo_full_name, pr_number, "updated from base after a failed check")

            poll.carry_verdict(repo_full_name, pr_number, new_sha)
            return wait_for_checks(
                repo_full_name, pr_number, new_sha or live_sha,
                f"{label_token}: was behind base, updated from it -- a fresh check will follow",
            )
        return needs_human(repo_full_name, pr_number, situation, "merge", "UPDATE_FAILED",
                        "updating the branch from its base failed", f"{comment} Updating the branch from its base failed.")
    if action == ACTION_RERUN:
        return rerun_lost_runners(repo_full_name, pr_number, live_sha, situation, comment)
    if action in (ACTION_FIX, ACTION_REBASE):
        return work_on(repo_full_name, pr_number, action, situation, comment=comment)
    if action == ACTION_REVIEW:
        return needs_human(repo_full_name, pr_number, situation, "merge", "REVIEW_REQUIRED", reason, comment)
    if reason.startswith(UNKNOWN_MERGE_FAILED) or (
            token in ("SURVIVES", "SURVIVES-INCOMPLETE") and reason.startswith(CLEAN_MERGE_FAILED)):
        # CLEAN, or still UNKNOWN after the re-reads: the check suite at this head has already completed, so
        # waiting on it would never be released. Retry the merge once after a delay instead.
        return retry_clean_merge(repo_full_name, pr_number, live_sha, token, situation, reason)
    return wait_for_checks(repo_full_name, pr_number, live_sha, situation)


CLEAN_MERGE_FAILED = "could not merge (GitHub reports mergeStateStatus=CLEAN)"
UNKNOWN_MERGE_FAILED = "could not merge (GitHub reports mergeStateStatus=UNKNOWN)"


def _merged(repo_full_name: str, pr_number: int, label_token: str, fork_links: list[str] | None) -> Decision:
    """After a successful merge: clear the state, link forked scope."""
    # A merged PR keeps no state label (state labels left on merged PRs are stale).
    from consumer.transition import Item, transition
    try:
        transition(Item(repo_full_name, pr_number, "pr"), None)
    except Exception as e:  # noqa: BLE001 -- the merge happened; clearing is best-effort
        log(f"decide: {repo_full_name}#{pr_number} merged but state clear failed: {e}")
    if fork_links is not None:
        post_comment(
            repo_full_name, pr_number,
            "Merged on a **SURVIVES-INCOMPLETE** verdict; the remaining scope was forked into follow-up issue(s):\n\n"
            + "\n".join(f"- {link}" for link in fork_links),
        )
    return Decision(merged=True, action=None, reason=f"{label_token}: merged")


def retry_clean_merge(repo_full_name: str, pr_number: int, live_sha: str, token: str, situation: str,
                      reason: str) -> Decision:
    """A merge failed on a CLEAN, passing PR with a SURVIVES verdict: never left stateless. The first
    failure records `waiting` on the head's next check_suite and re-dispatches the PR once after a
    short delay through the pool; a second consecutive failure puts the PR at `needs-human` with the error."""
    from consumer import waiting  # lazy: waiting imports transition, which imports this module
    from consumer.pool import submit_background
    from consumer.transition import Item

    item = Item(repo_full_name, pr_number, "pr")
    _, rec = waiting.find_record(item)
    if waiting.MERGE_RETRY_MARK in (rec or {}).get("reason", ""):
        return needs_human(
            repo_full_name, pr_number, situation, "merge", "MERGE_FAILED",
            f"the merge failed twice in a row although GitHub reports the PR CLEAN: {reason}",
            f"Prosecutor verdict **{token}**, but the merge failed twice in a row while GitHub reports "
            f"the PR CLEAN: {reason}.",
        )
    if not waiting.wait_for_merge_retry(item, live_sha, situation):
        return Decision(merged=False, action=ACTION_WAIT, reason=f"{situation}: wait FAILED, not merged")
    submit_background(waiting.release_merge_retry, repo_full_name, pr_number)
    return Decision(merged=False, action=ACTION_WAIT,
                    reason=f"{situation}: waiting, re-dispatched once after a short delay, not merged")


def rerun_lost_runners(repo_full_name: str, pr_number: int, live_sha: str, situation: str, comment: str) -> Decision:
    """Required checks that failed for an infrastructure reason, on a branch up to date with its base. A lost runner
    (spot instances are reclaimed as a matter of course) is re-run on every attempt and the PR waits on the head's
    check suite: never terminal. A cancelled job is re-run once; cancelled again on its re-run, it is not a one-off
    and the PR goes to `needs-human` under that cause. A job GitHub would not start for the account's billing goes to the owner,
    the only one who can fix billing. A required check that failed on its first run (first_run_failures()) is re-run
    once the same way; failing again on the same head, it goes to the builder, as does a re-run that cannot be
    started."""
    base = base_branch_name(repo_full_name, pr_number)
    required = required_check_contexts(repo_full_name, base) if base else None
    every = failed_check_details(repo_full_name, pr_number)
    details = [d for d in every if required is None or d["name"] in required]
    lost = [d for d in details if d.get("runner_lost") is not None]
    fresh = first_run_failures(details, [d["name"] for d in details])
    billing = [d["name"] for d in lost if d.get("billing")]
    if billing:
        return needs_human(repo_full_name, pr_number, situation, "merge", "BILLING",
                           "GitHub did not start required checks because of the account's billing", (
            f"{comment} GitHub did not start {', '.join(billing)} because of the account's billing (payments or "
            "spending limit), and the branch is up to date with its base. Only you can fix billing: reply here once "
            "it is fixed and the fleet re-runs it."))
    again = [d["name"] for d in lost if d.get("cancelled") and d["runner_lost"] > 1]
    if again:
        return needs_human(repo_full_name, pr_number, situation, "merge", "CANCELLED_AGAIN",
                        f"required check(s) cancelled again after a re-run: {', '.join(again)}",
                        f"{comment} {', '.join(again)} was cancelled again after the fleet re-ran it.")
    rerun = lost + [d for d in details if d["name"] in fresh and d.get("runner_lost") is None]
    # A required gate cannot pass until the lost job it follows is re-run too, required or not.
    needed = {job_id for d in rerun for job_id in d.get("after_lost", ())}
    rerun += [d for d in every if d.get("job_id") in needed and d not in rerun]
    jobs = list(dict.fromkeys((d.get("run_id"), d["job_id"]) for d in rerun if d.get("job_id")))
    if not jobs or not rerun_jobs(repo_full_name, jobs):
        # The one re-run could not be started (a run too old to re-run, a job with no id): the failure is not
        # a decision, so the builder reads the failed logs as it would after a second failure. It used to go to
        # needs-human.
        return work_on(repo_full_name, pr_number, ACTION_FIX, situation,
                       comment=f"{comment} The fleet could not re-run the failed job(s), so the builder reads "
                               "the failed logs instead.")
    attempts = ", ".join(f"{d['name']} attempt {d['runner_lost'] or d.get('attempt')}"
                         f"{' (cancelled)' if d.get('cancelled') else ''}{'' if d.get('runner_lost') else ' (first run)'}"
                         for d in rerun)
    return wait_for_checks(repo_full_name, pr_number, live_sha, f"{situation}: re-ran {len(jobs)} failed job(s) ({attempts})")


def _no_progress(repo_full_name: str, pr_number: int) -> Decision:
    """The prosecutor produced no verdict: the PR goes to `needs-human`."""
    return needs_human(repo_full_name, pr_number, "NONE: the prosecutor produced no verdict", "prosecutor", "NONE",
                       "the prosecutor produced no verdict for this PR")
