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


def deploy_workflows(repo: str):
    """File names of the repo's active deploy workflows, in listing order; [] when it has none or never deploys
    (never_deploys()), so nothing waits on a deploy. GitHub's own `dynamic/` workflows (Pages) have no file to read a
    trigger from, so they count only when the repo has no other. COULD_NOT_READ when the workflow listing could not be
    read: never "has none" (the change would be taken as delivered at merge). Callers test `is COULD_NOT_READ` before
    anything else."""
    if never_deploys(repo):
        return []
    found = _listed_deploys(repo)
    if found is COULD_NOT_READ:
        return COULD_NOT_READ
    files = [w for w in found if not w[0].startswith("dynamic/")] or found
    return [name for _, name in files]


def deploy_workflow(repo: str):
    """The first of deploy_workflows(), for a caller that asks only whether the repo deploys; None when it has none;
    COULD_NOT_READ as there. What has been delivered is judged by all of them (checks.delivered())."""
    found = deploy_workflows(repo)
    if found is COULD_NOT_READ:
        return COULD_NOT_READ
    return found[0] if found else None


def _listed_deploys(repo: str):
    """(path, file name) of each active deploy workflow; COULD_NOT_READ when the listing could not be read."""
    from consumer import waiting

    data = waiting._gh_json(repo, ["api", f"repos/{repo}/actions/workflows?per_page=100"])
    if not isinstance(data, dict):
        return COULD_NOT_READ
    found = [(str(wf.get("path") or ""), str(wf.get("path") or "").rsplit("/", 1)[-1])
             for wf in data.get("workflows") or []
             if wf.get("state") == "active" and is_deploy_workflow(wf.get("name"))]
    return [(path, name) for path, name in found if name]


def only_skips(repo: str, workflow: str) -> bool:
    """True when the workflow's newest NEVER_DEPLOYED_RUNS runs were all `skipped`: it never deploys here. False when
    it cannot be told."""
    from consumer import waiting

    runs = waiting._gh_json(repo, ["api", f"repos/{repo}/actions/workflows/{workflow}/runs?per_page={NEVER_DEPLOYED_RUNS}"])
    runs = (runs or {}).get("workflow_runs") if isinstance(runs, dict) else None
    return bool(runs) and len(runs) >= NEVER_DEPLOYED_RUNS and all(r.get("conclusion") == "skipped" for r in runs)


def never_deploys(repo: str) -> bool:
    """True for a repo whose deploy workflows never deploy there, so there is no deploy to wait for: the template repo
    (its deploy workflow is distributed to instances and skips itself in the template), or any repo where each active
    deploy workflow only_skips(). Otherwise an item would wait on a template deploy that never comes. False when it
    cannot be told."""
    from consumer import extensions

    if extensions.never_deploys(repo):
        return True
    found = _listed_deploys(repo)
    if found is COULD_NOT_READ:
        return False
    return bool(found) and all(only_skips(repo, name) for _, name in found)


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


def _record_delivery_wait(item: Item, reason: str, repo: str, sha: str) -> bool:
    """Makes `item` wait on delivered(repo, sha), also when that deploy has already failed: refusing the wait would
    make an ordinary failed deploy the fleet's own fault (waiting._refuse()). The next re-check routes it, as it does
    one that fails during the wait (failed_delivery())."""
    from consumer import waiting

    return waiting.wait_or_keep(item, [], reason, checks=[("delivered", (repo, sha))], failed_ok=True)


def failed_in(repo: str, sha: str):
    """Where the failed delivery of `repo` at `sha` failed: (the repos, whether another could not be read, {repo: its
    failed deploy workflows}, empty for a repo with one). For a plugin repo, every vendoring instance whose deploy
    failed; else `repo` itself. COULD_NOT_READ when that could not be read, and when a delivery that must be evaluated
    to say where no longer reads as failed (the next re-check evaluates it again)."""
    from consumer import checks

    path = checks.delivery_path(repo)
    if path == "error":
        return COULD_NOT_READ
    if path == "instance":
        workflows = deploy_workflows(repo)
        if workflows is COULD_NOT_READ:
            return COULD_NOT_READ
        if len(workflows) < 2:
            return [repo], False, {}
        failed = checks.delivered(repo, sha).get("failed_workflows")
        return ([repo], False, failed) if failed else COULD_NOT_READ
    if path != "plugin":
        return [repo], False, {}
    res = checks.delivered(repo, sha)
    failed = res.get("failed_instances")
    if not failed:
        return COULD_NOT_READ
    return failed, bool(res.get("unread_instances")), res.get("failed_workflows") or {}


def tracked_by(item: Item, repo: str, sha: str, where=None):
    """The open issues the failed delivery of `repo` at `sha` is being worked in, as "owner/repo#N": for an instance
    repo, one on its own deploy (_tracked_on()); for a plugin repo, one on the deploy of every vendoring instance that
    failed. "" when a failed deploy has none; COULD_NOT_READ when that could not be read. `where` is failed_in()'s
    answer, when the caller already has it."""
    from consumer import checks

    path = checks.delivery_path(repo)
    if path not in ("instance", "plugin"):
        return COULD_NOT_READ if path == "error" else ""
    where = where or failed_in(repo, sha)
    if where is COULD_NOT_READ:
        return COULD_NOT_READ
    failed, unread, workflows = where
    found = [_tracked_on(item, r, w) for r in failed for w in workflows.get(r) or [None]]
    if any(t is not COULD_NOT_READ and not t for t in found):
        return ""
    if unread or any(t is COULD_NOT_READ for t in found):
        return COULD_NOT_READ
    return ", ".join(dict.fromkeys(found))


def _tracked_on(item: Item, repo: str, workflow: str | None = None):
    """The open issue the failed deploy in `repo` is being worked in, as "owner/repo#N": a deploy-failure issue on its
    deploy workflow (`workflow`, else the repo's one) and base branch, that the fleet may work and that does not wait on `item`; none when `item` is such
    an issue itself. "" when there is none; COULD_NOT_READ when that could not be read."""
    from consumer import checks, config, deploy_watch, intake, waiting

    workflow, issues = workflow or deploy_workflow(repo), deploy_watch.open_deploy_failure_issues(repo)
    if workflow is COULD_NOT_READ or issues is COULD_NOT_READ:
        return COULD_NOT_READ
    listed = checks.list_workflows(repo) if issues else []
    if listed is None:
        return COULD_NOT_READ
    names = {workflow, *(name for file, name in listed if file == workflow)}
    on_it = [(repo, issue["number"]) for issue in issues
             if deploy_watch._body_field(issue.get("body") or "", "Workflow") in names
             and deploy_watch._body_field(issue.get("body") or "", "Branch") == config.get().base_branch]
    me = (item.repo, item.number)
    if me in on_it:  # its own fix failed to deploy: held by another such issue, the two could hold each other
        return ""
    unread = False
    for target in on_it:
        if waiting.reaches(target, me):
            continue
        allowed = intake.may_work_issue(*target)
        if allowed is COULD_NOT_READ:
            unread = True
        elif allowed:
            return waiting._fmt(target)
    return COULD_NOT_READ if unread else ""


def failed_delivery(item: Item, repo: str, sha: str) -> str:
    """The deploy `item` waits on failed. While an open issue is on that failure it goes on waiting: a later deploy
    contains the change too, and meets the same check. Otherwise the failure is routed (route_failed_delivery())."""
    where = failed_in(repo, sha)
    tracked = COULD_NOT_READ if where is COULD_NOT_READ else tracked_by(item, repo, sha, where)
    if tracked is COULD_NOT_READ:
        return "still waiting: its deploy failed, and whether an open issue is on that could not be read"
    if tracked:
        return f"still waiting: its deploy failed; a later one that contains it is awaited, tracked in {tracked}"
    return route_failed_delivery(item, repo, sha, where)


def route_failed_delivery(item: Item, repo: str, sha: str, where=None) -> str:
    """Routes the failed delivered(repo, sha) (route_failed_deploy()), naming each repo whose deploy failed: for a
    plugin repo, its vendoring instances, never the plugin repo itself."""
    where = where or failed_in(repo, sha)
    if where is COULD_NOT_READ:  # not "failed in `repo`": the next re-check reads it again
        return "still waiting: its deploy failed, and where it failed could not be read"
    return route_failed_deploy(item, "delivery", sha, run_repo=", ".join(where[0]))


def _wait_on_delivered(repo: str, issue_number: int, pr_number: int, base_ref: str, sha: str) -> str:
    ok = _record_delivery_wait(Item(repo, issue_number), wait_reason(pr_number, base_ref), repo, sha)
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
    if route["sha"]:  # delivered(), not the workflow's run: an upgrade that changed nothing the deploy acts on has none
        ok = _record_delivery_wait(item, reason, route["repo"], route["sha"])
        where = f"delivered({route['repo']}, {route['sha'][:10]})"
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
        ok = _record_delivery_wait(item, wait_reason(pr_number, base_ref), route["repo"], route["sha"])
        return (f"waiting on delivered({route['repo']}, {route['sha'][:10]})"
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
