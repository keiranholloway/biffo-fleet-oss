"""Deploy-failure watch: when a tracked branch's deploy workflow run fails, have the closer
diagnose it from the real run/logs and file the finding as its own `deploy-failure` issue.

Deliberately independent of consumer/poll.py: watch_deploy_failure() takes plain arguments
and can be called and tested with nothing else wired up. Mirrors
consumer/prosecutor_defects.py's parse-a-structured-block-then-act shape.
"""
from __future__ import annotations

import sys
import json
import re
import subprocess
from pathlib import Path

from consumer import run_item
from consumer import fences, intake, no_verdict, pool, reads
from consumer import config
from consumer.environment_brief import with_safety_rule
from consumer.credentials import agent_env_for, env_for
from consumer.filing_failure import preserve_failed_filing
from consumer.reads import COULD_NOT_READ
from consumer.dispatch import AGENT_TIMEOUT_SECONDS, agent_timeout_for, ORCHESTRATOR_HOME, run_bounded, killed, kill_reason, agent_output_path, checkout_pr, cleanup, read_result_text, write_dispatch_status

DEPLOY_FAILURE_LABEL = "deploy-failure"
TRACKED_BRANCHES = {config.get().base_branch, "staging", "main"}
DIAGNOSIS_HEADER = re.compile(r"^### Diagnosis:[ \t]*(.*?)[ \t]*$", re.MULTILINE)


def log(msg: str) -> None:
    print(msg, flush=True)


def _run(args: list[str], cwd: Path | None = None, env: dict | None = None, timeout: int | None = None) -> subprocess.CompletedProcess:
    return run_bounded(args, cwd=cwd, env=env, timeout=timeout)


def is_deploy_workflow(name: str) -> bool:
    return "deploy" in (name or "").lower()


def _list_open(reader: str, repo_full_name: str, args: list[str], parse):
    """`gh issue list` of the repo's open deploy-failure issues, read with reads.read()'s tries; `parse(result)` of the
    first that answers, COULD_NOT_READ when none does (gh failing, no token for the owner, output that does not parse)."""
    def run():
        try:
            env = env_for(repo_full_name)
        except RuntimeError as e:  # no token for the repo
            run.why = f"{type(e).__name__}: {e}"
            return None
        return _run(["gh", "issue", "list", "--repo", repo_full_name, "--label", DEPLOY_FAILURE_LABEL,
                     "--state", "open", *args], env=env)

    run.why = ""

    def answer(result: subprocess.CompletedProcess):
        return COULD_NOT_READ if result.returncode != 0 else parse(result)

    return reads.read(f"deploy_watch.{reader}", repo_full_name, run, answer, lambda: run.why)


def _unread(repo_full_name: str, what: str):
    """Leaves the delivery for redelivery: a lookup that failed is neither "an issue is open" (the failure would be
    skipped and the event acked) nor "none is" (a duplicate would be filed) nor "nothing to do"."""
    pool.defer(f"{repo_full_name}: {what} could not be read", pool.RecordUnread)


def already_has_open_deploy_failure_issue(repo_full_name: str) -> bool:
    """Dedup guard, run BEFORE any checkout. Open `Workflow: CI` issues are ignored: they belong to the CI watch and
    must not suppress deploy-failure reporting. A failed lookup defers the delivery (pool.RecordUnread): it is neither
    "one is open" (the failure skipped and the event acked, never reported) nor "none" (a duplicate-issue flood).
    An issue without the intake label does not count; unreadable labels defer."""
    found = _list_open(
        "already_has_open_deploy_failure_issue", repo_full_name,
        ["--json", "number,body", "--jq",
         '.[] | select((.body // "") | test("(?m)^Workflow:[ \\t]*CI[ \\t]*\\r?$") | not) | .number'],
        lambda result: [int(n) for n in result.stdout.split()])
    if found is COULD_NOT_READ:
        _unread(repo_full_name, "its open deploy-failure issues")
    return any(intake.require(repo_full_name, n) for n in found)


@with_safety_rule
def build_deploy_failure_brief(repo_full_name: str, workflow_name: str, run_id: int | str,
                               run_url: str, head_branch: str, workdir: Path) -> str:
    """Names the failed run and leaves the investigation to the closer -- the failure log
    is deliberately never pasted in here.
    """
    return (
        f"The repository is checked out at: {workdir}\n\n"
        f"A deploy workflow run failed in {repo_full_name}:\n\n"
        f"Workflow: {workflow_name}\n"
        f"Run ID: {run_id}\n"
        f"Run URL: {run_url}\n"
        f"Branch: {head_branch}\n\n"
        "This is a diagnosis task, not an issue-closure check. Investigate the failure "
        f"yourself: run `gh run view {run_id} --repo {repo_full_name} --log-failed` and use "
        "`gh api` for anything further, then compare against the checkout. Find the root cause.\n\n"
        "Write your finding as exactly one block in this format:\n\n"
        "### Diagnosis: <short title>\n"
        "<body: root cause, evidence from the run, and the suggested fix>\n\n"
        "Do not write a CLOSE/NOT_CLOSE verdict."
    )


def run_deploy_diagnosis(workdir: Path, brief: str, repo_full_name: str, timeout: int | None = None,
                         result: dict | None = None) -> str | None:
    """Runs consumer/runner/ (closer) directly (there is no CLOSE/NOT_CLOSE verdict to extract).
    Returns the closer's full final text, or None if it produced no output at all. The diagnosis
    block is its verdict: without one result["cause"] names why (one of no_verdict.CAUSES).
    """
    result = {} if result is None else result
    timeout = timeout or agent_timeout_for(repo_full_name)
    output_path = agent_output_path("closer")
    try:
        try:
            with run_item.triggered_by(run_item.DEPLOY_DIAGNOSIS):
                run = _run(
                    [sys.executable, "-m", "consumer.runner", "closer", brief, str(output_path), str(workdir)],
                    cwd=ORCHESTRATOR_HOME,
                    env=agent_env_for(repo_full_name),
                    timeout=timeout,
                )
        except subprocess.TimeoutExpired as e:
            log(f"deploy_watch: closer {kill_reason(e, timeout)}")
            result["cause"] = no_verdict.cause_of_kill(e)
            return None
        if run.returncode != 0 or not output_path.exists():
            result["cause"] = no_verdict.NO_OUTPUT
            return None
        text = read_result_text(output_path)
        if parse_diagnosis_block(text) is None:
            result["cause"] = no_verdict.NO_VERDICT_LINE
        return text
    finally:
        cleanup(output_path.parent)


def _no_diagnosis(text: str | None) -> bool:
    return text is None or parse_diagnosis_block(text) is None


def parse_diagnosis_block(text: str) -> tuple[str, str] | None:
    """Parses the one '### Diagnosis: <title>' block into (title, body); None if there is
    no block or it lacks a title or body. Only the first block counts.
    """
    matches = fences.headers(DIAGNOSIS_HEADER, text)
    if not matches:
        return None
    start = matches[0].end()
    end = matches[1].start() if len(matches) > 1 else len(text)
    body = re.sub(r"\n?VERDICT:\s*\S+\s*$", "", text[start:end].strip()).strip()
    title = matches[0].group(1).strip()
    if not title or not body:
        return None
    return title, body


def file_deploy_failure_issue(repo_full_name: str, title: str, body: str, run_url: str,
                              workflow_name: str = "", head_branch: str = "") -> int | None:
    """Opens the issue with the deploy-failure label. Returns None (never raises) on failure."""
    full_body = f"Deploy failure diagnosed from workflow run {run_url}.\n\n"
    if workflow_name and head_branch:
        full_body += f"Workflow: {workflow_name}\nBranch: {head_branch}\n\n"
    full_body += body
    result = _run(
        intake.create_args(repo_full_name, ["gh", "issue", "create", "--repo", repo_full_name, "--title", title,
                                            "--body", full_body, "--label", DEPLOY_FAILURE_LABEL]),
        env=env_for(repo_full_name),
    )
    if result.returncode != 0:
        preserve_failed_filing("deploy_watch", repo_full_name, title, full_body, result)
        return None
    match = re.search(r"/issues/(\d+)", result.stdout.strip())
    return int(match.group(1)) if match else None


def _failed_job_ids(repo_full_name: str, run_id: int | str) -> list:
    """The ids of the run's failed jobs. Defers when the jobs cannot be read: never "no failed job"."""
    from consumer.decide import _api_json  # lazy: decide imports dispatch

    data = _api_json(repo_full_name, f"actions/runs/{run_id}/jobs")
    jobs = data.get("jobs") if isinstance(data, dict) else None
    if not isinstance(jobs, list):
        _unread(repo_full_name, f"the jobs of run {run_id}")
    return [j.get("id") for j in jobs if isinstance(j, dict)
            and j.get("conclusion") in ("failure", "timed_out", "startup_failure")]


def rerun_lost_deploy_jobs(repo_full_name: str, run_id: int | str) -> bool:
    """True if every failed job of the run lost its runner (on any attempt: spot runners are reclaimed as a matter of
    course) and was re-run. Defers when that cannot be told because a job or its annotations could not be read."""
    from consumer.decide import job_failure_cause, rerun_jobs  # lazy: decide imports dispatch

    failed = _failed_job_ids(repo_full_name, run_id)
    if not failed:
        return False
    unread: list = []
    for job_id in failed:
        before = len(unread)
        cause = job_failure_cause(repo_full_name, job_id, unread=unread)
        if len(unread) == before and (cause or ("",))[0] != "runner":
            return False  # read, and not a lost runner: whatever the others are, nothing is re-run
    if unread:
        _unread(repo_full_name, f"why the failed jobs of run {run_id} failed")
    return rerun_jobs(repo_full_name, [(int(run_id), j) for j in failed])


def watch_deploy_failure(repo_full_name: str, workflow_name: str, run_id: int | str,
                         run_url: str, head_branch: str, default_branch: str) -> str:
    """The whole pipeline: workflow-name + branch check, dedup check, checkout, brief,
    diagnose, parse, file. Returns a human-readable outcome string.
    """
    if not is_deploy_workflow(workflow_name):
        return f"workflow {workflow_name!r} is not a deploy workflow: skipped"
    if head_branch not in TRACKED_BRANCHES:
        return f"branch {head_branch!r} is not tracked: skipped"

    if rerun_lost_deploy_jobs(repo_full_name, run_id):
        return "every failed job lost its runner: re-ran them, no closer started"

    if already_has_open_deploy_failure_issue(repo_full_name):
        return "an open deploy-failure issue already exists (or could not be checked): skipped"

    workdir = checkout_pr(repo_full_name, default_branch)
    write_dispatch_status(workdir, repo_full_name, run_id, "diagnosing deploy failure")
    try:
        brief = build_deploy_failure_brief(repo_full_name, workflow_name, run_id, run_url, head_branch, workdir)
        settled = no_verdict.settle_unattached(  # a run on no item
            repo_full_name, "closer", run_url,
            lambda timeout, result: run_deploy_diagnosis(workdir, brief, repo_full_name, timeout=timeout, result=result),
            missing=_no_diagnosis)
        text = settled.value
    finally:
        cleanup(workdir)

    if settled.waiting:
        return f"{settled.waiting}: nothing filed"

    if text is None:
        return "the closer produced no output: nothing filed"
    parsed = parse_diagnosis_block(text)
    if parsed is None:
        return "no parseable '### Diagnosis:' block: nothing filed"

    title, body = parsed
    issue_number = file_deploy_failure_issue(repo_full_name, title, body, run_url, workflow_name, head_branch)
    if issue_number is None:
        return "filing the deploy-failure issue failed: left unrecorded"
    return f"filed deploy-failure issue #{issue_number}: {title}"


def _body_field(body: str, name: str) -> str | None:
    match = re.search(rf"^{name}:[ \t]*(.+?)[ \t]*$", body or "", re.MULTILINE)
    return match.group(1) if match else None


def _issues_answer(result: subprocess.CompletedProcess):
    try:
        issues = json.loads(result.stdout or "[]")
    except json.JSONDecodeError:
        return COULD_NOT_READ
    if not isinstance(issues, list):
        return COULD_NOT_READ
    return [i for i in issues if isinstance(i, dict) and "number" in i]


def open_deploy_failure_issues(repo_full_name: str):
    """Open deploy-failure issues (number/title/body); COULD_NOT_READ on a failed or unparseable lookup: never [],
    which would read as "nothing to do". The callers defer."""
    return _list_open("open_deploy_failure_issues", repo_full_name, ["--json", "number,title,body"], _issues_answer)


def clear_deploy_failures_on_success(repo_full_name: str, workflow_name: str, run_id: int | str,
                                     run_url: str, head_branch: str, default_branch: str) -> str:
    """A successful deploy run is evidence for the closure check of any open deploy-failure
    issue filed for the same workflow and branch. Other workflows/branches are left alone.
    An issue already checked is not checked again until something changes (later_green.check()).
    """
    if not is_deploy_workflow(workflow_name):
        return f"workflow {workflow_name!r} is not a deploy workflow: skipped"
    if head_branch not in TRACKED_BRANCHES:
        return f"branch {head_branch!r} is not tracked: skipped"

    from consumer import later_green  # lazy: it imports waiting, which reaches this module

    outcomes = []
    open_issues = open_deploy_failure_issues(repo_full_name)
    if open_issues is COULD_NOT_READ:  # not "no open deploy-failure issue": the success would clear none
        _unread(repo_full_name, "its open deploy-failure issues")
    for issue in open_issues:
        body = issue.get("body") or ""
        # Issues filed before the Workflow/Branch fields existed carry neither; they must still be
        # re-checked (the closer verifies), or they stay open and block new filings forever.
        filed_workflow, filed_branch = _body_field(body, "Workflow"), _body_field(body, "Branch")
        if (filed_workflow is not None and filed_workflow != workflow_name) or \
           (filed_branch is not None and filed_branch != head_branch):
            continue
        if not intake.require(repo_full_name, issue["number"]):  # defers when its labels could not be read
            continue
        evidence = (
            f"A later run of the same deploy workflow {workflow_name!r} on branch {head_branch!r} "
            f"SUCCEEDED: run {run_id} ({run_url}). If this issue's diagnosis names a cause that a "
            "later successful deploy clears (e.g. a transient error), the issue is resolved; if the "
            "cause is one a success does not clear, do not close it on this evidence."
        )
        outcome = later_green.check(repo_full_name, issue["number"], issue.get("title") or "",
                                    body, default_branch, evidence)
        outcomes.append(f"#{issue['number']}: {outcome}")
    if not outcomes:
        return "no open deploy-failure issue for this workflow and branch: nothing to do"
    return "; ".join(outcomes)


# --- CI watch: the default branch's required-checks workflow -------------------------------------
# Kept apart from the deploy functions above (is_deploy_workflow() is unchanged). CI failures are filed with the
# same label and the same one-open-issue guard, scoped by the issue body's `Workflow:` field.

CI_WORKFLOW_NAME = "CI"
_WORKSPACE_INFRA_MARKERS = ("eacces: permission denied", "permission denied, unlink", "fetch_head")


def is_ci_workflow(name: str) -> bool:
    return (name or "") == CI_WORKFLOW_NAME


def open_ci_failure_issues(repo_full_name: str):
    """Open deploy-failure-labelled issues filed for the CI workflow (body `Workflow: CI`); COULD_NOT_READ when they
    could not be read (never []: the callers defer)."""
    found = open_deploy_failure_issues(repo_full_name)
    if found is COULD_NOT_READ:
        return COULD_NOT_READ
    return [i for i in found if _body_field(i.get("body") or "", "Workflow") == CI_WORKFLOW_NAME]


def _workspace_failure(repo_full_name: str, run_id: int | str):
    """True when the run's failed-step log shows a reused-workspace permission failure (infrastructure);
    COULD_NOT_READ when the log could not be read."""
    result = _run(["gh", "run", "view", str(run_id), "--repo", repo_full_name, "--log-failed"],
                  env=env_for(repo_full_name))
    if result.returncode != 0:
        log(f"deploy_watch: could not read the failed-step log of {repo_full_name} run {run_id}: "
            f"gh_exit={result.returncode} error={reads.error_line(result.stderr)}")
        return COULD_NOT_READ
    text = (result.stdout or "").lower()
    return "eacces" in text and any(m in text for m in _WORKSPACE_INFRA_MARKERS)


def rerun_infra_ci_failure(repo_full_name: str, run_id: int | str) -> bool:
    """Re-runs the failed jobs ONCE when the failure is infrastructure (any failed job lost its runner, or a
    workspace permission failure). One lost job is enough: a gate job that `needs:` it fails with a real failed
    step and must not veto the re-run. A run already on attempt 2+ is never re-run again: it is filed, so a real
    failure alongside the lost job is diagnosed then. Defers when the run, its jobs, or (with nothing else showing
    an infrastructure failure) a job, its annotations or the failed-step log cannot be read: never "not
    infrastructure", which would skip the one re-run and file an issue for what may be a lost runner."""
    from consumer.decide import _api_json, job_failure_cause, rerun_jobs  # lazy: decide imports dispatch

    run = _api_json(repo_full_name, f"actions/runs/{run_id}")
    if not isinstance(run, dict):  # not "a first attempt" (the one-re-run bound) and not "not infrastructure"
        _unread(repo_full_name, f"run {run_id}")
    if int(run.get("run_attempt") or 1) > 1:
        return False
    failed = _failed_job_ids(repo_full_name, run_id)
    if not failed:
        return False
    unread: list = []
    lost = any((job_failure_cause(repo_full_name, j, unread=unread) or ("",))[0] == "runner" for j in failed)
    if not lost:
        workspace = _workspace_failure(repo_full_name, run_id)
        if workspace is COULD_NOT_READ or (not workspace and unread):
            _unread(repo_full_name, f"whether run {run_id} failed for an infrastructure reason")
        if not workspace:
            return False
    return rerun_jobs(repo_full_name, [(int(run_id), j) for j in failed])


def watch_ci_failure(repo_full_name: str, workflow_name: str, run_id: int | str,
                     run_url: str, head_branch: str, default_branch: str) -> str:
    """A failed `CI` run on the default branch: re-run once if infrastructure, else dedup, diagnose, file."""
    if not is_ci_workflow(workflow_name):
        return f"workflow {workflow_name!r} is not the CI workflow: skipped"
    if head_branch != default_branch:
        return f"branch {head_branch!r} is not the default branch: skipped"

    if rerun_infra_ci_failure(repo_full_name, run_id):
        return "infrastructure failure: re-ran the failed jobs once, no closer started"

    if already_has_open_deploy_failure_issue_lookup_failed(repo_full_name):  # defers when it could not be read
        return "an open CI failure issue already exists: skipped"
    open_ci = open_ci_failure_issues(repo_full_name)
    if open_ci is COULD_NOT_READ:
        _unread(repo_full_name, "its open CI failure issues")
    if any(intake.require(repo_full_name, i["number"]) for i in open_ci):
        return "an open CI failure issue already exists: skipped"

    workdir = checkout_pr(repo_full_name, default_branch)
    write_dispatch_status(workdir, repo_full_name, run_id, "diagnosing CI failure")
    try:
        brief = build_deploy_failure_brief(repo_full_name, workflow_name, run_id, run_url, head_branch, workdir)
        brief = brief.replace("A deploy workflow run failed", "A CI workflow run failed", 1)
        settled = no_verdict.settle_unattached(  # a run on no item
            repo_full_name, "closer", run_url,
            lambda timeout, result: run_deploy_diagnosis(workdir, brief, repo_full_name, timeout=timeout, result=result),
            missing=_no_diagnosis)
        text = settled.value
    finally:
        cleanup(workdir)

    if settled.waiting:
        return f"{settled.waiting}: nothing filed"

    if text is None:
        return "the closer produced no output: nothing filed"
    parsed = parse_diagnosis_block(text)
    if parsed is None:
        return "no parseable '### Diagnosis:' block: nothing filed"
    title, body = parsed
    issue_number = file_deploy_failure_issue(repo_full_name, title, body, run_url, workflow_name, head_branch)
    if issue_number is None:
        return "filing the CI failure issue failed: left unrecorded"
    return f"filed CI failure issue #{issue_number}: {title}"


def already_has_open_deploy_failure_issue_lookup_failed(repo_full_name: str) -> bool:
    """False when the open-issue lookup succeeds (its answer is not what this reports); when it itself fails the
    delivery is deferred (pool.RecordUnread), never skipped as "an issue is open" and never filed over one."""
    found = _list_open("already_has_open_deploy_failure_issue_lookup_failed", repo_full_name,
                       ["--json", "number"], lambda result: False)
    if found is COULD_NOT_READ:
        _unread(repo_full_name, "its open deploy-failure issues")
    return False


def clear_ci_failures_on_success(repo_full_name: str, workflow_name: str, run_id: int | str,
                                 run_url: str, head_branch: str, default_branch: str) -> str:
    """A successful default-branch `CI` run is evidence for the closure check of the open CI failure issue, which is
    not checked again until something changes (later_green.check())."""
    if not is_ci_workflow(workflow_name):
        return f"workflow {workflow_name!r} is not the CI workflow: skipped"
    if head_branch != default_branch:
        return f"branch {head_branch!r} is not the default branch: skipped"

    from consumer import later_green  # lazy: it imports waiting, which reaches this module

    outcomes = []
    open_ci = open_ci_failure_issues(repo_full_name)
    if open_ci is COULD_NOT_READ:  # not "no open CI failure issue": the success would clear none
        _unread(repo_full_name, "its open CI failure issues")
    for issue in open_ci:
        if not intake.require(repo_full_name, issue["number"]):  # defers when its labels could not be read
            continue
        evidence = (
            f"A later run of the CI workflow on the default branch {head_branch!r} SUCCEEDED: run {run_id} "
            f"({run_url}). If this issue's diagnosis names a cause that a later green CI run clears, the "
            "issue is resolved; if the cause is one a success does not clear, do not close it on this evidence."
        )
        outcome = later_green.check(repo_full_name, issue["number"], issue.get("title") or "",
                                    issue.get("body") or "", default_branch, evidence)
        outcomes.append(f"#{issue['number']}: {outcome}")
    return "; ".join(outcomes) or "no open CI failure issue: nothing to do"
