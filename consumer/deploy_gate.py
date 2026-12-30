"""Live verification waits for the deploy of the merge commit (ADR-0020 §1).

A merged PR whose issue has live done-when items is checked against the deployed system, so the
verifier must not run before the merge is deployed. When the repo has a deploy workflow,
after_merge() records the issue as `waiting` on `check(workflow_succeeded, repo, workflow, sha)`
(the existing check primitive, released by waiting.check_pass()). waiting.recheck() hands the
released item to release_after_deploy(), which runs the verifier once. A deploy that failed is a
fleet-detected fault: the item goes to `needs-human` and the verifier never runs.
A repo with no deploy workflow verifies at merge, as before. The fleet's own repo waits the same way while a
merged release is pending the poller's restart (self_deploy.release_pending()), and for an item saying the poller
runs the merged commit until the running poller contains it.
"""
from __future__ import annotations

import re
import time

from consumer import pool, self_deploy
from consumer.reads import COULD_NOT_READ
from consumer.closure import check_closure_from_merged_pr, fetch_issue, is_closed, unverified_at_merge
from consumer.deploy_watch import is_deploy_workflow
from consumer.issue_ref import find_referenced_issue
from consumer.live_done_when import classify_issue_body
from consumer.transition import Item

DEPLOY_WAIT_REASON = "Waiting on the deploy of the merge commit before live verification"
_REASON_RE = re.compile(r"^" + re.escape(DEPLOY_WAIT_REASON) + r" \(PR #(\d+), base (\S+)\)$")


def log(msg: str) -> None:
    print(msg, flush=True)


def wait_reason(pr_number: int, base_ref: str) -> str:
    return f"{DEPLOY_WAIT_REASON} (PR #{pr_number}, base {base_ref})"


def parse_wait_reason(reason) -> tuple[int, str] | None:
    m = _REASON_RE.match(reason or "")
    return (int(m.group(1)), m.group(2)) if m else None


NEVER_DEPLOYED_RUNS = 5  # this many newest deploy runs on the default branch all `skipped`: the repo never deploys


def deploy_workflow(repo: str):
    """File name of the repo's active deploy workflow; None when it has none or never deploys (never_deploys()), so
    nothing waits on a deploy. COULD_NOT_READ when the workflow listing could not be read: never "has none" (the
    change would be taken as delivered at merge). Callers test `is COULD_NOT_READ` before anything else."""
    from consumer import waiting

    if never_deploys(repo):
        return None
    data = waiting._gh_json(repo, ["api", f"repos/{repo}/actions/workflows?per_page=100"])
    if not isinstance(data, dict):
        return COULD_NOT_READ
    for wf in data.get("workflows") or []:
        if wf.get("state") == "active" and is_deploy_workflow(wf.get("name")):
            return str(wf.get("path") or "").rsplit("/", 1)[-1] or None
    return None


def never_deploys(repo: str) -> bool:
    """True for a repo whose deploy workflow never deploys there, so there is no deploy to wait for: the template repo
    (its deploy workflow is distributed to instances and skips itself in the template), or any repo whose newest
    NEVER_DEPLOYED_RUNS deploy runs on its default branch were all `skipped`. Otherwise an item would
    wait on a template deploy that never comes. False when it cannot be told."""
    from consumer import extensions, waiting

    if extensions.never_deploys(repo):
        return True
    data = waiting._gh_json(repo, ["api", f"repos/{repo}/actions/workflows?per_page=100"])
    if not isinstance(data, dict):
        return False
    for wf in data.get("workflows") or []:
        if wf.get("state") != "active" or not is_deploy_workflow(wf.get("name")):
            continue
        file = str(wf.get("path") or "").rsplit("/", 1)[-1]
        runs = waiting._gh_json(repo, ["api", f"repos/{repo}/actions/workflows/{file}/runs?per_page={NEVER_DEPLOYED_RUNS}"])
        runs = (runs or {}).get("workflow_runs") if isinstance(runs, dict) else None
        return bool(runs) and len(runs) >= NEVER_DEPLOYED_RUNS and all(r.get("conclusion") == "skipped" for r in runs)
    return False


def wait_for_deploy(repo: str, pr: dict, issue_number: int | None = None) -> str | None:
    """None when live verification should run now (no live items, no merge sha, no deploy workflow,
    already verified); else an outcome string: the issue now waits on the deploy. In the fleet's own repo nothing
    waits once the running poller contains the merged commit; until then an item waits while a release is pending the
    restart, and one saying the poller runs the merged commit waits either way."""
    from consumer import self_verify
    from consumer.verify import already_verified

    sha = (pr.get("merge_commit_sha") or "").lower()
    pr_number = pr.get("number")
    base_ref = (pr.get("base") or {}).get("ref")
    if not sha or not pr_number or not base_ref:
        return None
    fleet = self_verify.is_fleet_repo(repo)
    # An unread running commit is not "contains it": the wait below goes on, and its delivered() check reads it again.
    if fleet and self_deploy.running_includes(sha) is True:
        return None
    if issue_number is None:
        issue_number = find_referenced_issue(pr.get("body"), (pr.get("head") or {}).get("ref"))
    if issue_number is None:
        return None
    issue = fetch_issue(repo, issue_number)
    if issue is None or is_closed(issue):  # a closed issue waits on nothing
        return None
    cls = classify_issue_body(issue.get("body", "") or "")
    if not (cls.live_items or cls.post_merge_items):
        return None
    if (fleet and not self_deploy.release_pending()
            and not self_verify.needs_running_commit(cls.live_items + cls.post_merge_items)):
        return None
    if already_verified(repo, issue_number, pr_number):
        return None
    from consumer import checks

    if fleet:
        return _wait_on_delivered(repo, issue_number, pr_number, base_ref, sha)
    workflow = deploy_workflow(repo)
    if workflow is COULD_NOT_READ:  # not "has none": the change is not taken as delivered at merge; redelivered
        pool.defer(f"{repo}#{issue_number}: its deploy workflows could not be read", pool.RecordUnread)
    if workflow is None and never_deploys(repo):
        return _wait_for_delivery(repo, issue_number, pr_number, base_ref, sha)
    if checks.delivery_path(repo) == "none":
        return None  # nothing runs this repo's code: delivered at merge
    return _wait_on_delivered(repo, issue_number, pr_number, base_ref, sha)


def _wait_on_delivered(repo: str, issue_number: int, pr_number: int, base_ref: str, sha: str) -> str:
    from consumer import waiting

    ok = waiting.wait_or_keep(Item(repo, issue_number), [], wait_reason(pr_number, base_ref),
                         checks=[("delivered", (repo, sha))])
    return (f"issue #{issue_number}: waiting on delivered({repo}, {sha[:10]}) before live verification"
            if ok else f"issue #{issue_number}: wait on the delivery FAILED to record")


DELIVERY_RECHECK_SECONDS = 15 * 60  # the check pass interval: how often a not-yet-delivered change is looked for


def _wait_for_delivery(repo: str, issue_number: int, pr_number: int, base_ref: str, sha: str) -> str | None:
    """A merged change in a repo that never deploys (the template repo) reaches dev only through another repo: an
    extension names that route (extensions.delivery_route). The issue waits on the deploy there, or, while the change
    has not been delivered, on a timed re-check (delivery_step). None when no extension names a route, so live
    verification runs now as before. A route that could not be read defers the step (pool.RecordUnread)."""
    from consumer import extensions, waiting

    route = extensions.delivery_route(repo, pr_number, sha)
    if route is COULD_NOT_READ:  # not "no route": verifying now would run before the change is delivered
        pool.defer(f"{repo}#{issue_number}: the delivery route of PR #{pr_number} could not be read", pool.RecordUnread)
    if route is None:
        return None
    item, reason = Item(repo, issue_number), wait_reason(pr_number, base_ref)
    if route["sha"]:
        ok = waiting.wait_or_keep(item, [], reason,
                             checks=[("workflow_succeeded", (route["repo"], route["workflow"], route["sha"]))])
        where = f"{route['workflow']} succeeding in {route['repo']} for {route['sha'][:10]}"
    else:
        ok = waiting.wait_until(item, reason, DELIVERY_RECHECK_SECONDS)
        where = f"the change to reach {route['repo']} through a core upgrade and its {route['workflow']}"
    return (f"issue #{issue_number}: waiting on {where} before live verification"
            if ok else f"issue #{issue_number}: wait on the deploy FAILED to record")


def delivery_step(item: Item, rec: dict, deploy_wait: tuple[int, str]) -> str | None:
    """A deploy wait in a repo that never deploys with no check recorded yet (the change had not been delivered): look
    for the route again. Returns the outcome while it still waits (now on the instance's deploy, or on a later timed
    re-check); None when no extension names a route, so the caller runs live verification. A route that could not be
    read is still a wait (the record is kept, the next check pass looks again): never "no route". Not a deferral:
    this runs in the check pass, where nothing redelivers."""
    from consumer import extensions, waiting

    pr_number, base_ref = deploy_wait
    route = extensions.delivery_route(item.repo, pr_number, "")
    if route is COULD_NOT_READ:
        return f"still waiting: the route of PR #{pr_number} to a deploy could not be read, read again next pass"
    if route is None:
        return None
    if route["sha"]:
        ok = waiting.wait_or_keep(item, [], wait_reason(pr_number, base_ref),
                             checks=[("workflow_succeeded", (route["repo"], route["workflow"], route["sha"]))])
        return (f"waiting on {route['workflow']} succeeding in {route['repo']} for {route['sha'][:10]}"
                if ok else "wait on the instance deploy FAILED to record")
    ok = waiting.update_record(item, recheck_at=time.time() + DELIVERY_RECHECK_SECONDS)
    return (f"still waiting for the change to reach {route['repo']}" if ok
            else "timed re-check FAILED to record")


def route_failed_deploy(item: Item, workflow: str, sha: str, dispatched: bool = False, run_repo: str = "") -> str:
    """The deploy of the merge (or, `dispatched`, the dev run the fleet dispatched for the closer: dev_dispatch)
    failed: a fleet-detected fault, so the item goes to `needs-human` with it as its cause; the verifier does not run.
    The condition is dropped only once that failure is written: a decider cut short by a usage limit
    (pool.UsageLimited), or a failed write, leaves it for the next re-check, which would otherwise find nothing left
    to wait for and run the verifier. The issue's closure lease is held, so it is routed once at a time."""
    from consumer import lease, waiting
    from consumer.escalate import FAULT_DEPLOY, Fault, fail_on_fault

    detail = (f"the {workflow} run the fleet dispatched on dev at {sha} failed in {run_repo or item.repo}" if dispatched
              else f"the {workflow} deploy of merge commit {sha} failed in {run_repo or item.repo}")
    fault = Fault(FAULT_DEPLOY, detail, detail,
                  f"The {workflow} deploy succeeds for the merge commit {sha}", keep_paths=True)
    with lease.hold(lease.closure_lease(item.repo, item.number)) as held:
        if not held:
            return "its next step is already running"
        if not fail_on_fault(item, "deploy", "FAILED", fault):
            return "deploy failed, needs-human FAILED, wait kept for the next re-check"
        waiting._clear(item)
    log(f"deploy_gate: {item.repo}#{item.number} {detail}; needs-human")
    return "deploy failed, needs-human"


def release_after_deploy(item: Item, pr_number: int, base_ref: str) -> str:
    """The deploy succeeded: run the verifier once for the merged PR (closure check when it
    does not take over). A read it rests on that failed (the merged PR, the prosecutor's verdict, the issue, its
    comments or labels) defers the step (pool.RecordUnread): _next_step puts the met checks back, so the next pass
    runs it again; it is never a returned string, which would leave the item waiting on nothing."""
    from consumer.verify import verify_from_merged_pr
    from consumer import waiting

    data = waiting._gh_json(item.repo, ["api", f"repos/{item.repo}/pulls/{pr_number}"])
    if not isinstance(data, dict):  # not a returned string: _next_step has dropped the met checks, which a deferral puts back
        pool.defer(f"{item.repo}#{pr_number}: the merged PR could not be read", pool.RecordUnread)
    body, head_ref = data.get("body"), (data.get("head") or {}).get("ref")
    unverified = unverified_at_merge(item.repo, pr_number)
    if unverified is COULD_NOT_READ:  # not "nothing unchecked": left for redelivery
        pool.defer(f"{item.repo}#{pr_number}: the prosecutor's verdict could not be read", pool.RecordUnread)
    outcome = verify_from_merged_pr(item.repo, pr_number, body, base_ref, head_ref, unverified, item.number)
    if outcome is not None:
        return f"live verification: {outcome}"
    return f"closure check: {check_closure_from_merged_pr(item.repo, body, base_ref, head_ref, unverified, item.number)}"
