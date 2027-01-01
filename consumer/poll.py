#!/usr/bin/env python3
"""Reads GitHub webhook deliveries from the configured event source (consumer/event_source.py: SQS by
default, or the App's delivery log), verifies each one, and dispatches
pull_request events to the prosecutor, and issues events to triage (on open), the
implementer (a `ready` label), or an epic's plan/validation DECISION (an owner comment). An
outbound-only connection this process initiates -- it never accepts inbound traffic,
unlike a webhook listener would.

    QUEUE_URL=... GITHUB_WEBHOOK_SECRET=... python3 consumer/poll.py     # [events] source = "sqs"
    python3 consumer/poll.py                                             # [events] source = "delivery-log"
"""
from __future__ import annotations
from consumer import run_item
from consumer.branding import PRODUCT_NAME

import contextlib
import functools
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from consumer import intake, no_verdict
from consumer import config, event_source, event_state, fleet_metrics, lease, loop_breaker, usage_limit
from consumer.pool import Dispatcher, get_dispatcher, set_dispatcher, submit_background
from consumer.build import fix_broken_pr
from consumer.closure import CLOSURE_NOT_READ, check_closure_from_merged_pr, check_issue_closure
from consumer.verify import verify_from_merged_pr
from consumer.live_done_when import is_live_only_body
from consumer.credentials import env_for
from consumer.escalate import APPROVAL_ASKS
from consumer.prosecutor_confidence import parse_confidence_block
from consumer.deploy_watch import (clear_ci_failures_on_success, clear_deploy_failures_on_success, is_ci_workflow,
                                   watch_ci_failure, watch_deploy_failure)
from consumer.decide import (
    ACTION_ADDRESS_REVIEW,
    ACTION_FIX,
    ACTION_REBASE,
    decide,
    pr_diff,
)
import consumer.decide as _decide_module
from consumer.dispatch import prosecute_pr
from consumer.epic import (
    CLOSURE_INPUTS_UNREAD, CLOSURE_RUNNING, CLOSURE_UNREAD, CLOSURE_USAGE_LIMITED, PHASE_PLAN, closure_ran,
    dispatch_planner, epic_decision_phase, has_milestones, is_epic_acceptance, process_plan_approval,
    run_counted_epic_closure,
)
from consumer.epic_state import STATE_EPIC
from consumer import budget, reads, retry, waiting
from consumer.implement import implement_issue
from consumer.merged_check import check_merged_pr, find_merged_pr_by_sha
from consumer.issue_ref import find_referenced_issue
from consumer.issue_state import (
    RECOGNISED_STATE_LABELS,
    STATE_NEEDS_HUMAN, STATE_READY, STATE_WAITING, claim_ready_issue, current_issue_labels, current_issue_view,
    in_progress_issue_numbers, is_in_progress, repo_at_capacity,
)
from consumer.routes import apply_route
from consumer.transition import Item, transition
from consumer.rebase import resolve_conflict
from consumer.transition import Item, transition
from consumer import missing_tool, pool, self_deploy, tmp_hygiene
from consumer.owner_comments import (OWNER_ASSOCIATIONS, fleet_bot_login, is_fleet_actor, is_fleet_login,
                                     is_owner_comment)
from consumer.repos import load_enabled_repos
from consumer.decision_options import option_action
from consumer.signature import verify
from consumer import capability_gap, owner_answer
from consumer.capability_gap import held_for_owner, is_fleet_capability_issue
from consumer.triage import check_ready_for_triage
from webhook.rules import (  # noqa: F401
    HANDLED_ACTIONS, ISSUE_HANDLED_ACTIONS, LABELED_TRIGGERS, WORKFLOW_RUN_HANDLED_ACTIONS,
)

# HANDLED_ACTIONS / WORKFLOW_RUN_HANDLED_ACTIONS / ISSUE_HANDLED_ACTIONS / LABELED_TRIGGERS come
# from webhook.rules, shared with the edge forwarder so the two cannot drift.
# "opened" (new issue -> triage) and "labeled" (a human `ready` -> claim+implement) are different transitions on different fields, so
# handle_issue_message() branches on `action` itself. Fleet-applied labels never trigger here.

# An owner comment / body edit on a needs-human item is itself the trigger to look again (by
# design) -- no `ready` label needed. Issues: needs-human. PRs: `waiting` or needs-human (a PR
# with neither is WORKING under its lease, or has nothing to re-check).
# A comment is routed by owner_reply(), whatever the state; a body edit still re-triages a needs-human issue.
PR_STATE_LABELS = frozenset({STATE_WAITING, STATE_NEEDS_HUMAN})
MAINTAINER_PERMISSIONS = frozenset({"admin", "maintain", "write"})

def is_repo_maintainer(repo_full_name: str, login: str) -> bool | reads.CouldNotRead:
    """Whether `login` has write access on the repo (body edit payloads carry no author association), or
    COULD_NOT_READ when the lookup failed: never "no"."""
    no_token: list[str] = []

    def run() -> subprocess.CompletedProcess | None:
        try:
            env = env_for(repo_full_name)
        except RuntimeError as e:  # no token for the owner: a mint failure can be temporary
            no_token.append(str(e))
            return None
        return subprocess.run(
            ["gh", "api", f"repos/{repo_full_name}/collaborators/{login}/permission", "--jq", ".permission"],
            env=env, capture_output=True, text=True,
        )

    def answer(result: subprocess.CompletedProcess):
        if result.returncode == 0:
            permission = result.stdout.strip()
            return permission in MAINTAINER_PERMISSIONS if permission else reads.COULD_NOT_READ
        return False if "is not a user" in (result.stderr or "") else reads.COULD_NOT_READ

    return reads.read("poll.is_repo_maintainer", f"{repo_full_name} user={login}", run, answer,
                      lambda: no_token[-1] if no_token else "")


def _is_fork_pr(pr: dict) -> bool:
    """True for a PR whose head repo is not the base repo. Only someone with write access can push a
    branch in the base repo, so a fork PR is never acted on, whoever opened it."""
    base = ((pr.get("base") or {}).get("repo") or {}).get("full_name")
    head = ((pr.get("head") or {}).get("repo") or {}).get("full_name")
    if base and head:
        return base != head
    # `head.repo` is null once a fork is deleted: that is still a fork.
    if pr.get("head") is not None and "repo" in pr["head"] and not head:
        return True
    return bool(pr.get("isCrossRepository"))


def issue_author_trusted(repo_full_name: str, issue: dict) -> tuple[bool | reads.CouldNotRead, str]:
    """Whether the author of an issue may start the pipeline on it: a fleet login, a GitHub App bot,
    or someone with write/maintain/admin on the repo (the collaborator permission API, never
    `author_association`). Returns (trusted, reason); `trusted` is COULD_NOT_READ when that lookup failed."""
    user = issue.get("user") or {}
    login = user.get("login")
    if is_fleet_actor(user, fleet_bot_login(repo_full_name)):
        return True, f"author {login} is a fleet login"
    if user.get("type") == "Bot":
        return True, f"author {login} is a GitHub App bot"
    if login:
        maintainer = is_repo_maintainer(repo_full_name, login)
        if maintainer is reads.COULD_NOT_READ:
            return maintainer, f"the write access of author {login} could not be read"
        if maintainer:
            return True, f"author {login} has write access"
    return False, f"author {login or 'unknown'} has no write access on {repo_full_name}"


def _is_bot_actor(repo_full_name: str, login: str | None, user_type: str | None) -> bool:
    if not login or user_type == "Bot" or login.endswith("[bot]"):
        return True
    return is_fleet_login(login, fleet_bot_login(repo_full_name), account_type=user_type)


def log(msg: str) -> None:
    print(msg, flush=True)


def _verdict_path(repo_full_name: str, pr_number: int) -> Path:
    base = lease.state_dir() / "verdicts"
    base.mkdir(parents=True, exist_ok=True)
    return base / f"{repo_full_name.replace('/', '__')}#{pr_number}.verdict.json"


def pr_diff_fingerprint(repo_full_name: str, pr_number: int) -> str | None:
    """A hash of the PR's own diff against its base, or None if it can't be read. `index`
    lines are dropped: a merge of the base branch that doesn't touch the PR's files leaves
    the fingerprint unchanged, so the PR does not need judging again."""
    try:
        diff = pr_diff(repo_full_name, pr_number)
    except Exception as e:  # noqa: BLE001 -- an unreadable diff is None (the caller waits), never a crash
        log(f"poll: could not read the diff of {repo_full_name}#{pr_number}: {e}")
        return None
    if diff is None:
        return None
    kept = "\n".join(line for line in diff.splitlines() if not line.startswith("index "))
    return hashlib.sha256(kept.encode()).hexdigest()


def _live_head(repo_full_name: str, pr_number: int) -> str | None:
    """The PR's current head sha, or None when it cannot be read (then nothing is held back)."""
    try:
        return _decide_module.current_head_sha(repo_full_name, pr_number)
    except Exception as e:  # noqa: BLE001
        log(f"poll: could not read the head of {repo_full_name}#{pr_number}: {e}")
        return None


def cached_verdict(repo_full_name: str, pr_number: int, fingerprint: str | None,
                   head_sha: str | None = None) -> dict | None:
    """The last verdict for this PR if its diff fingerprint still matches, else None. An UNVERIFIED verdict says
    the evidence was insufficient (CI still queued, a test the prosecutor could not run), and new evidence can
    arrive without the diff changing: reusing one given while CI was queued would re-park the PR after a base
    merge, though CI had finished. It is reused only at the head it was given for (`head_sha`), and only while the
    PR's last decision waits on a re-check that does not depend on it (keep_verdict_for_recheck())."""
    if fingerprint is None:
        return None
    try:
        record = json.loads(_verdict_path(repo_full_name, pr_number).read_text())
    except (OSError, ValueError):
        return None
    if record.get("diff") != fingerprint or not record.get("token"):
        return None
    if record["token"] == "UNVERIFIED" and not (
            record.get("keep") and str(record.get("head")).lower() == str(head_sha).lower()):
        return None
    return record


def keep_verdict_for_recheck(repo_full_name: str, pr_number: int, head_sha: str, keep: bool) -> None:
    """Records on the stored verdict of `head_sha` whether the next re-check reuses it (Decision.keep_verdict):
    set by a decision that waits for a review and the like, or by one deferred before it was made, cleared by any
    other."""
    record = stored_verdict(repo_full_name, pr_number)
    if not record or str(record.get("head")).lower() != str(head_sha).lower() or bool(record.get("keep")) == keep:
        return
    try:
        _verdict_path(repo_full_name, pr_number).write_text(json.dumps({**record, "keep": keep}))
    except OSError as e:
        log(f"poll: could not record the verdict for {repo_full_name}#{pr_number}: {e}")


def stored_verdict(repo_full_name: str, pr_number: int) -> dict | None:
    """The last stored verdict record of the PR ({diff, head, token, full_text}), or None."""
    try:
        record = json.loads(_verdict_path(repo_full_name, pr_number).read_text())
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) and record.get("token") else None


def carry_verdict(repo_full_name: str, pr_number: int, new_head: str | None) -> bool:
    """After the fleet updates a PR from base: the stored verdict moves to the new head when the PR's diff
    fingerprint is unchanged (a base merge that leaves the PR's own diff alone). A changed diff leaves the
    verdict where it is, so it no longer matches. True if the verdict now sits at `new_head`."""
    stored = stored_verdict(repo_full_name, pr_number)
    if not stored or not new_head:
        return False
    if str(stored.get("head") or "").lower() == str(new_head).lower():
        return True
    fingerprint = pr_diff_fingerprint(repo_full_name, pr_number)
    if fingerprint is None or stored.get("diff") != fingerprint:
        return False
    save_verdict(repo_full_name, pr_number, fingerprint, new_head, stored["token"], stored.get("full_text"))
    return True


def save_verdict(repo_full_name: str, pr_number: int, fingerprint: str | None, head_sha: str,
                 token: str | None, full_text: str | None) -> None:
    if fingerprint is None or token is None:
        return
    try:
        _verdict_path(repo_full_name, pr_number).write_text(json.dumps(
            {"diff": fingerprint, "head": head_sha, "token": token, "full_text": full_text or ""}
        ))
    except OSError as e:
        log(f"poll: could not record the verdict for {repo_full_name}#{pr_number}: {e}")


# The context of the one retry of a prosecutor run that ended without a verdict (decide._no_progress()). The lease
# holder runs that re-check whatever state the PR is in: it is not a duplicate event, and it is already counted.
NO_VERDICT_RETRY = "no-verdict retry"


def forget_verdict(repo_full_name: str, pr_number: int) -> None:
    try:
        _verdict_path(repo_full_name, pr_number).unlink(missing_ok=True)
    except OSError as e:
        log(f"poll: could not drop the verdict for {repo_full_name}#{pr_number}: {e}")


def dispatch_pr(
    repo_full_name: str,
    pr_number: int,
    head_sha: str,
    head_ref: str | None,
    pr_title: str,
    pr_body: str | None,
    base_ref: str | None,
    context: str = "webhook",
    force_prosecute: bool = False,
) -> str | None:
    """Per-PR lease around _dispatch_pr(). A concurrent second call for the same (repo, PR) does not
    run: it records that the PR needs a re-check (the latest delivery wins) and returns None. When the
    holder finishes it re-dispatches the PR once per recorded delivery whose head sha differs from
    the head it just ran at; a duplicate event for the same head is dropped. A NO_VERDICT_RETRY is always run."""
    args = (repo_full_name, pr_number, head_sha, head_ref, pr_title, pr_body, base_ref, context, force_prosecute)
    if not intake.require_pr(repo_full_name, pr_number):
        log(f"poll: {context} -- {repo_full_name}#{pr_number} is not a PR the fleet handles, ignoring")
        return None
    with lease.hold(_pr_lease(repo_full_name, pr_number)) as held:
        if not held:
            log(f"poll: {context} -- {repo_full_name}#{pr_number} is already being processed, "
                "recording a re-check for when it finishes")
            _record_recheck(args)
            return None
        _take_recheck(repo_full_name, pr_number)  # stale record from an earlier holder
        try:
            if _loop_tripped(repo_full_name, pr_number, "pr", head_sha):
                return None
            result = _dispatch_pr(*args)
        except pool.UsageLimited:
            loop_breaker.uncount(repo_full_name, pr_number, "pr")
            raise
        finally:
            current = args
            same_head_reruns = 0
            while True:
                pending = _take_recheck(repo_full_name, pr_number)
                if pending is None:
                    break
                same_head = pending[2] == current[2]
                retry = pending[7] == NO_VERDICT_RETRY
                if same_head and not retry and same_head_reruns >= 1 and not _stateless_open(repo_full_name, pr_number):
                    # The one re-run at this head waited again (its wait met at once, recording another re-dispatch):
                    # leave the PR `waiting` for the check pass instead of looping. Its wait is not taken here.
                    log(f"poll: {pending[7]} -- {repo_full_name}#{pr_number} waited again at the same head "
                        f"{current[2][:8]} after its re-run, leaving it waiting")
                    break
                if same_head and not retry and not _stateless_open(repo_full_name, pr_number) \
                        and not waiting.take_met_pr_wait(Item(repo_full_name, pr_number, "pr")):
                    break  # a duplicate for the head just run, and the PR is in a state (or closed) it can wait in
                try:
                    if _loop_tripped(repo_full_name, pr_number, "pr", pending[2]):
                        break
                except pool.AgentDeferred:  # the message is redelivered; a usage limit also remembers the PR below
                    loop_breaker.uncount(repo_full_name, pr_number, "pr")
                    break
                if retry:
                    why = "the prosecutor ended without a verdict, running it again"
                elif same_head:
                    same_head_reruns += 1
                    why = "its wait was met at once, re-dispatching at the same head"
                else:
                    same_head_reruns = 0
                    why = "head changed while it was being processed, re-dispatching"
                current = pending
                log(f"poll: {pending[7]} -- {repo_full_name}#{pr_number} {why}")
                try:
                    _dispatch_pr(*current)
                except Exception as e:
                    log(f"poll: re-check of {repo_full_name}#{pr_number} failed: {e}")
                    break
            _no_dead_end(repo_full_name, pr_number, current[2], current[7], current)
            if pool.deferred_on_this_thread() and usage_limit.holds():
                usage_limit.remember_pr(repo_full_name, pr_number)  # whatever cut it short, it runs again on resume
        return result


def _loop_tripped(repo_full_name: str, number: int, kind: str, head: str) -> bool:
    """Counts one dispatch of the item at `head`; past the loop breaker's threshold the item goes to needs-human
    (loop_breaker) and True is returned: the caller must not dispatch it again. Never raises, except pool.AgentDeferred
    from that escalation."""
    try:
        n = loop_breaker.tripped(repo_full_name, number, kind, head)
        if n is None:
            return False
        log(f"poll: {repo_full_name}#{number} re-dispatched {n} times at {str(head)[:8]} in an hour, needs-human")
        loop_breaker.escalate(repo_full_name, number, kind, head, n)
        return True
    except pool.AgentDeferred:
        raise
    except Exception as e:  # noqa: BLE001
        log(f"poll: loop breaker check of {repo_full_name}#{number} failed: {e!r}")
        return False


NO_DEAD_END_RUNS = 3


def _no_dead_end(repo_full_name: str, pr_number: int, head_sha: str, context: str, args: tuple) -> None:
    """A PR leaves its lease in a state: merged or closed, `waiting` or `needs-human`. An open PR with none of those
    has nothing that moves it. It is run again at its current head:
    once more at the head just run (a wait met at once then moves it), or at a new head the run pushed, whose own
    event can come while this lease is held and be dropped. Still stateless at a head it was just run at, or after NO_DEAD_END_RUNS runs, it goes to
    waiting on the fleet's fault gap (retry.fault()): the fleet's own fault, never the owner's decision. A re-dispatch one of the guard's own runs asked for (a wait met
    at once releases the PR through redispatch_pr(), which finds this thread's lease and records a re-check) is run
    before the PR is held: escalating over it turned a met wait into NO_STATE. Never raises."""
    try:
        ran_at, runs = None, 0
        while not retry.holds_wait(Item(repo_full_name, pr_number, "pr")) \
                and (live := _stateless_head(repo_full_name, pr_number)) is not None:
            if live.lower() == (ran_at or "").lower() and runs < NO_DEAD_END_RUNS \
                    and (pending := _take_recheck(repo_full_name, pr_number)) is not None:
                log(f"poll: {context} -- {repo_full_name}#{pr_number} asked for a re-check during its own run, "
                    f"running it at {live[:8]}")
                args = pending
                _dispatch_pr(*args[:2], live, *args[3:])
                runs += 1
                continue
            if live.lower() == (ran_at or "").lower() or runs == NO_DEAD_END_RUNS:
                waited = retry.fault(Item(repo_full_name, pr_number, "pr"),
                                     f"the fleet's last step left it with no state at {live[:8]}, run again too")
                log(f"poll: {context} -- {repo_full_name}#{pr_number} still has no state at {live[:8]}: "
                    + ("waiting on the fleet fault gap" if waited else "fault gap wait not recorded, left as it is"))
                return
            again = "once more" if live.lower() == str(head_sha).lower() else "at that head"
            log(f"poll: {context} -- {repo_full_name}#{pr_number} has no state at {live[:8]}, running it {again}")
            _dispatch_pr(*args[:2], live, *args[3:])
            ran_at, runs = live, runs + 1
    except Exception as e:  # noqa: BLE001 -- the guard must never break the dispatch it follows
        log(f"poll: {context} -- no-dead-end check of {repo_full_name}#{pr_number} failed: {e!r}")


def _stateless_head(repo_full_name: str, pr_number: int) -> str | None:
    """The head of an open PR with no state label; None when it is in a state, closed, unreadable, or deferred
    (a deferred message is redelivered)."""
    if pool.deferred_on_this_thread():
        return None
    pr = fetch_pr(repo_full_name, pr_number)
    if pr is None or pr.get("state", "OPEN") != "OPEN":
        return None
    if {l.get("name") for l in pr.get("labels") or []} & PR_STATE_LABELS:
        return None
    return pr.get("headRefOid") or None


def _stateless_open(repo_full_name: str, pr_number: int) -> bool:
    """True when the PR is open and holds no state label: the holder's own outcome cleared its state, so a
    re-check recorded while it ran (e.g. a wait released at the same head) must still run."""
    try:
        pr = fetch_pr(repo_full_name, pr_number)
    except Exception:  # noqa: BLE001
        return False
    if pr is None or pr.get("state", "OPEN") != "OPEN":
        return False
    return not ({l.get("name") for l in pr.get("labels") or []} & PR_STATE_LABELS)


def _recheck_path(repo_full_name: str, pr_number: int) -> Path:
    base = lease.state_dir() / "rechecks"
    base.mkdir(parents=True, exist_ok=True)
    return base / f"{repo_full_name.replace('/', '__')}#{pr_number}.recheck.json"


def _record_recheck(args: tuple) -> None:
    try:
        path = _recheck_path(args[0], args[1])
        tmp = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(list(args)))
        os.replace(tmp, path)
    except OSError as e:
        log(f"poll: could not record the re-check for {args[0]}#{args[1]}: {e}")


def _take_recheck(repo_full_name: str, pr_number: int) -> tuple | None:
    """Reads and clears the recorded re-check for the PR, or None."""
    path = _recheck_path(repo_full_name, pr_number)
    try:
        data = json.loads(path.read_text())
        path.unlink()
        return tuple(data)
    except (OSError, ValueError):
        return None


def rebase_if_conflicting(
    repo_full_name: str, pr_number: int, head_ref: str | None, base_ref: str | None,
    pr_title: str | None, context: str = "webhook", leased: bool = False,
) -> str | None:
    """Re-checks mergeability of one open PR and, if GitHub reports it CONFLICTING/DIRTY,
    dispatches the rebaser whatever state the PR is in (needs-human included -- the fleet owns
    execution). The rebaser runs under the PR's lease (`leased`: the caller holds it) and through
    budget.allow() for the PR. Returns the rebase outcome, or None when there was nothing to do. Raises only a
    deferral (pool.AgentDeferred: a drain, a usage-limit pause, or a PR that could not be read, which is not "no
    conflict"): every caller is a message handler, so the message is left for redelivery.
    """
    try:
        pr = fetch_pr(repo_full_name, pr_number)
        if pr is None:
            pool.defer(f"{repo_full_name}#{pr_number}: the PR could not be read, so its mergeability is unknown",
                       pool.RecordUnread)
        if pr.get("state", "OPEN") != "OPEN":
            return None
        if _is_fork_pr(pr):
            log(f"poll: {context} -- {repo_full_name}#{pr_number} is from a fork, not rebasing")
            return None
        if pr.get("mergeable") != "CONFLICTING" and pr.get("mergeStateStatus") != "DIRTY":
            return None
        if not intake.require_pr(repo_full_name, pr_number, pr.get("author"), pr.get("labels")):
            return None
        head_ref = head_ref or pr.get("headRefName")
        base_ref = base_ref or pr.get("baseRefName")
        title = pr_title or pr.get("title")
        if not (head_ref and base_ref and title):
            return None
        if leased:
            return _rebase_pr(repo_full_name, pr_number, head_ref, base_ref, title, context)
        with lease.hold(_pr_lease(repo_full_name, pr_number)) as held:
            if not held:
                log(f"poll: {context} -- {repo_full_name}#{pr_number} is already being processed, not rebasing")
                return None
            return _rebase_pr(repo_full_name, pr_number, head_ref, base_ref, title, context)
    except pool.AgentDeferred:
        raise
    except Exception as e:  # a failed recheck must never break the main event flow
        log(f"poll: {context} -- conflict recheck of {repo_full_name}#{pr_number} failed: {e}")
        return None


def _pr_lease(repo_full_name: str, pr_number: int) -> str:
    return lease.pr_lease(repo_full_name, pr_number)


def _enter_working(repo_full_name: str, pr_number: int) -> None:
    """The builder or rebaser is about to run: the PR is WORKING, which carries no label."""
    transition(Item(repo_full_name, pr_number, "pr"), None)


@contextlib.contextmanager
def _pr_working(repo_full_name: str, pr_number: int):
    """_enter_working() for the agent run in the block. A usage limit that cuts it short puts back the state the PR
    had, and the PR is run again on resume. A deferral (the event is redelivered: a read that failed, a drain) puts
    back the state too, so the PR does not sit in WORKING with nothing working on it."""
    try:
        prior = set(_decide_module.current_labels(repo_full_name, pr_number) or ()) & PR_STATE_LABELS
    except Exception:  # noqa: BLE001 -- unreadable: nothing to put back
        prior = set()
    _enter_working(repo_full_name, pr_number)
    try:
        yield
    except pool.UsageLimited:
        for state in sorted(prior):
            transition(Item(repo_full_name, pr_number, "pr"), state)
        usage_limit.remember_pr(repo_full_name, pr_number)
        raise
    except pool.AgentDeferred:
        for state in sorted(prior):
            transition(Item(repo_full_name, pr_number, "pr"), state)
        raise


def _rebase_pr(repo_full_name: str, pr_number: int, head_ref: str, base_ref: str, title: str,
               context: str) -> str | None:
    from consumer import merge_order

    held = merge_order.hold_at_rebase_cap(repo_full_name, pr_number)
    if held is not None:
        log(f"poll: {context} -- {repo_full_name}#{pr_number} {held}")
        return held
    _defer_pr_if_held(repo_full_name, pr_number)
    allowed = budget.allow(repo_full_name, pr_number, "rebaser", kind="pr")
    if allowed is budget.COULD_NOT_READ:
        pool.defer(f"rebaser on {repo_full_name}#{pr_number}: its record could not be read", pool.RecordUnread)
    if not allowed:
        log(f"poll: {context} -- {repo_full_name}#{pr_number} rebaser budget spent, needs-human")
        return None
    log(f"poll: {context} -- {repo_full_name}#{pr_number} is CONFLICTING, dispatching rebaser")
    with _pr_working(repo_full_name, pr_number):
        outcome = resolve_conflict(repo_full_name, pr_number, head_ref, base_ref, title)
    budget.returned(repo_full_name, pr_number, "rebaser", kind="pr")
    log(f"poll: {context} -- auto-rebase: {outcome}")
    return outcome


def _defer_pr_if_held(repo_full_name: str, pr_number: int) -> None:
    """While a usage-limit pause holds, a PR that needs an agent is deferred before anything is changed or checked
    out for it, and is run again on resume."""
    if usage_limit.holds():
        usage_limit.remember_pr(repo_full_name, pr_number)
        usage_limit.defer_if_held()


def redispatch_pr(repo_full_name: str, pr_number: int, context: str, force_prosecute: bool = False) -> str | None:
    """Re-dispatches one open PR through dispatch_pr() with its current head (a met wait, the
    startup backstop, the hold-label migration). None when the PR is not open; COULD_NOT_READ when it cannot be read
    (not "nothing to dispatch": a met wait would be dropped)."""
    pr = fetch_pr(repo_full_name, pr_number)
    if pr is None:
        log(f"poll: {context} -- {repo_full_name}#{pr_number} could not be read, not dispatching")
        return reads.COULD_NOT_READ
    if pr.get("state", "OPEN") != "OPEN":
        return None
    if _is_fork_pr(pr):
        log(f"poll: {context} -- {repo_full_name}#{pr_number} is from a fork, not dispatching")
        return None
    return dispatch_pr(
        repo_full_name, pr_number, pr["headRefOid"], pr.get("headRefName"),
        pr["title"], pr.get("body"), pr.get("baseRefName"), context=context,
        force_prosecute=force_prosecute,
    )


def _dispatch_pr(
    repo_full_name: str,
    pr_number: int,
    head_sha: str,
    head_ref: str | None,
    pr_title: str,
    pr_body: str | None,
    base_ref: str | None,
    context: str = "webhook",
    force_prosecute: bool = False,
) -> str | None:
    """The whole prosecute-then-decide-then-act pipeline for one PR, independent of where
    the call came from -- a real webhook event (handle_message()), a met wait (waiting.py: a
    completed check suite, a closed target, the startup re-check). Each calls this function
    directly so a re-dispatched PR gets EXACTLY the same treatment a fresh synchronize event
    would, not a separate, divergent code path. `context` is only for the log lines (e.g.
    "webhook" vs "startup re-check"), never changes behaviour.

    Returns the verdict token if a prosecution ran, else None (covers: unverified, wrong
    event type, wrong action, malformed payload, AND a prosecution that produced no verdict --
    the caller's log line distinguishes these by reading what was logged, not by this
    return value alone).
    """
    # A re-check of an unchanged diff reuses the last verdict instead of a new prosecutor
    # session: same-head repeats were 45% of all runs, and every base-branch merge under
    # strict protection re-ran an unchanged PR (28 runs in 2 hours
    # on one busy repo). An owner comment forces a fresh run, since it can change the claim.
    # Judge only the current head: an event for a head the PR has moved past is not judged (the
    # newer head's own event dispatches it), and a verdict whose head moved while the prosecutor
    # ran is discarded, never saved or acted on (a replayed event for the
    # pre-fix head was prosecuted and its BROKEN sent the builder at the fixed branch).
    live = _live_head(repo_full_name, pr_number)
    if live is not None and live.lower() != str(head_sha).lower():
        log(f"poll: {context} -- {repo_full_name}#{pr_number} event head {head_sha} is not the current head "
            f"{live}, not judging it")
        return None
    fingerprint = pr_diff_fingerprint(repo_full_name, pr_number)
    if fingerprint is None:
        # No prosecutor session for a diff that cannot be read: decide() could not act on its verdict, and the
        # verdict could not be stored, so every re-check would pay for another.
        if force_prosecute:
            forget_verdict(repo_full_name, pr_number)  # the verdict a forced run was to re-examine is never reused
        decision = _decide_module.unreadable_diff(
            repo_full_name, pr_number, "could not read the PR diff, not prosecuting (fail closed)")
        log(f"poll: {context} -- decision: {decision.reason}")
        loop_breaker.note_decision(repo_full_name, pr_number, "pr", f"decision: {decision.reason}")
        if head_ref and base_ref:  # a CONFLICTING PR is still the rebaser's job, as after any other decision
            rebase_if_conflicting(repo_full_name, pr_number, head_ref, base_ref, pr_title, context, leased=True)
        return None
    cached = None if force_prosecute else cached_verdict(repo_full_name, pr_number, fingerprint, head_sha)
    prosecution: dict = {}
    if cached is not None:
        token = cached["token"]
        prosecution["full_text"] = cached.get("full_text")
        if str(cached.get("head")).lower() != str(head_sha).lower():  # the same diff at a new head (a base merge)
            save_verdict(repo_full_name, pr_number, fingerprint, head_sha, token, cached.get("full_text"))
        log(f"poll: {context} -- {repo_full_name}#{pr_number} at {head_sha}: diff unchanged since "
            f"{str(cached.get('head'))[:8]}, reusing verdict {token}")
    else:
        _defer_pr_if_held(repo_full_name, pr_number)
        log(f"poll: {context} -- prosecuting {repo_full_name}#{pr_number} at {head_sha}")
        token = prosecute_pr(repo_full_name, pr_number, head_sha, pr_title, pr_body, result=prosecution)
        if token is None and force_prosecute:
            forget_verdict(repo_full_name, pr_number)  # the verdict a forced run was to re-examine is never reused
        log(f"poll: {context} -- verdict: {token if token is not None else 'NONE (no progress)'}")
        if prosecution.get("waiting"):  # the PR already waits (consumer/no_verdict.py): nothing to decide
            forget_verdict(repo_full_name, pr_number)
            log(f"poll: {context} -- {repo_full_name}#{pr_number} {prosecution['waiting']}")
            return None
        after = _live_head(repo_full_name, pr_number)
        if after is not None and after.lower() != str(head_sha).lower():
            log(f"poll: {context} -- {repo_full_name}#{pr_number} moved to {after} while {head_sha} was "
                "being prosecuted, discarding the verdict")
            return None
        save_verdict(repo_full_name, pr_number, fingerprint, head_sha, token, prosecution.get("full_text"))
    parsed = parse_confidence_block(prosecution.get("full_text")) if token == "UNVERIFIED" else None
    text = {"prosecutor_text": prosecution["full_text"]} if token == "UNVERIFIED" and prosecution.get("full_text") else {}
    if parsed:
        text["confidence"] = parsed[0]
    if token is None and prosecution.get("cause"):
        text["no_verdict_cause"] = prosecution["cause"]
    try:
        decision = decide(repo_full_name, pr_number, token, head_sha, pr_title=pr_title, pr_body=pr_body, **text)
    except pool.AgentDeferred:  # the verdict is not acted on yet: the redelivery reuses it
        keep_verdict_for_recheck(repo_full_name, pr_number, head_sha, True)
        raise
    keep_verdict_for_recheck(repo_full_name, pr_number, head_sha, decision.keep_verdict is True)
    log(f"poll: {context} -- decision: {decision.reason}")
    loop_breaker.note_decision(repo_full_name, pr_number, "pr", f"decision: {decision.reason}")

    # Intrinsic, not manual: any PR decide() sends to the builder -- a prosecutor's own
    # BROKEN/INERT verdict, red required checks, a CodeQL alert, or whatever future check reuses
    # that path -- auto-dispatches the builder with zero changes needed here for a new check
    # type; a real conflict auto-dispatches the rebaser instead, since that needs a different
    # fixer, not just a different reason. Both read decide()'s actual `.action` field, never
    # decision text. The PR is WORKING while the agent runs under the PR's lease (held by
    # dispatch_pr()), with no label, and every such re-dispatch goes through budget.allow() for
    # the PR: a spent budget puts the PR at `needs-human` instead. Either agent
    # pushing a fix produces its own ordinary `synchronize` event, so the normal
    # prosecute-then-decide loop re-checks it automatically; nothing here merges anything itself.
    fix_result = {}
    if decision.action in (ACTION_FIX, ACTION_ADDRESS_REVIEW) and head_ref:
        _defer_pr_if_held(repo_full_name, pr_number)
        review = {}
        spent = {}
        if decision.action == ACTION_ADDRESS_REVIEW:
            review = {"review": True}
            spent = {"on_spent": lambda cause, detail: _decide_module.review_unresolved(
                repo_full_name, pr_number, cause, f"{detail}\n\n{decision.text}")}
        allowed = budget.allow(repo_full_name, pr_number, "builder", kind="pr", **spent)
        if allowed is budget.COULD_NOT_READ:
            pool.defer(f"builder on {repo_full_name}#{pr_number}: its record could not be read", pool.RecordUnread)
        if allowed:
            with _pr_working(repo_full_name, pr_number):
                findings = ((decision.text or prosecution.get("full_text") or decision.reason)
                            + _decide_module.ci_failure_brief(repo_full_name, pr_number))
                fix_outcome = fix_broken_pr(repo_full_name, pr_number, head_ref, pr_title, findings, result=fix_result,
                                            **review)
                # No verdict (waiting) is not a run that had the review: it is sent again.
                if decision.review_ids and not fix_result.get("waiting"):
                    _decide_module.record_review_sent(repo_full_name, pr_number, decision.review_ids)
            budget.returned(repo_full_name, pr_number, "builder", kind="pr")
            if decision.review_ids and not fix_result.get("waiting"):  # no verdict: it is given the review again
                budget.mark_reviews(repo_full_name, pr_number, budget.REVIEW_GIVEN, decision.review_ids)
            log(f"poll: {context} -- auto-fix: {fix_outcome}")
        else:
            log(f"poll: {context} -- {repo_full_name}#{pr_number} builder budget spent, needs-human")
    elif decision.action == ACTION_REBASE and head_ref and base_ref:
        rebase_outcome = _rebase_pr(repo_full_name, pr_number, head_ref, base_ref, pr_title, context)
        log(f"poll: {context} -- auto-rebase: {rebase_outcome}")

    # Any other outcome (waiting, needs-human, ...) or none: a PR that is CONFLICTING is still the
    # rebaser's job. A conflict decide() named itself was handled just above.
    if (
        head_ref and base_ref and not decision.merged
        and decision.action != ACTION_REBASE
        and not fix_result.get("fixed")
        and not fix_result.get("waiting")  # the builder got no verdict twice: the rebaser would clear the wait
    ):
        rebase_if_conflicting(repo_full_name, pr_number, head_ref, base_ref, pr_title, context, leased=True)

    return token


def after_merge(repo_full_name: str, pr: dict, context: str = "webhook", wait: bool = True) -> bool:
    """The post-merge step (ADR-0020 path 5) of a merged PR whose issue does not wait on it: the `pull_request`
    `closed` webhook for a merged PR, whoever merged it. An issue waiting on its own PR gets the step from the
    waiting re-check instead (waiting.awaits_merge()).

    A draining poller runs none of it: the message is left for the restarted poller, which runs it
    on the new code. A fleet merge whose restart is still pending waits on its delivery when it has live
    items (deploy_gate.wait_for_deploy()). The issue's closure lease is held throughout; with wait=False a held lease returns False (another run has it)."""
    issue = find_referenced_issue(pr.get("body"), (pr.get("head") or {}).get("ref"))
    with (lease.hold(lease.closure_lease(repo_full_name, issue), wait=wait) if issue
          else contextlib.nullcontext(True)) as held:
        if not held:
            log(f"poll: {context} -- issue #{issue}'s post-merge step is already running, skipped")
            return False
        run_post_merge(repo_full_name, pr, context)
    return True


def run_post_merge(repo_full_name: str, pr: dict, context: str, issue: int | None = None) -> str:
    """Live verification, otherwise the closure check, for a merged PR. The caller holds the issue's closure
    lease. A PR merged on an UNVERIFIED verdict carries what the prosecutor could not check into the brief
    (closure.unverified_at_merge()). `issue` is the item whose wait this step is (it need not be the one the PR
    names); without it, the issue the PR names."""
    from consumer.closure import fetch_issue, unverified_at_merge

    if self_deploy.restart_requested():
        pool.defer("self-deploy draining")
    pr_number = pr.get("number")
    pr_body = pr.get("body")
    base_ref = (pr.get("base") or {}).get("ref")
    head_ref = (pr.get("head") or {}).get("ref")
    judged = issue or find_referenced_issue(pr_body, head_ref)
    if judged and not intake.require(repo_full_name, judged):
        return f"post-merge step not run: issue #{judged} does not carry the intake label"
    if not intake.require_pr(repo_full_name, pr_number, pr.get("user"), pr.get("labels")):
        return "post-merge step not run: the fleet does not handle this pull request"
    if judged and repo_full_name == capability_gap.FLEET_REPO:  # a fleet fault is held for the owner: no agent
        row = fetch_issue(repo_full_name, judged, strict=True)
        if row is reads.COULD_NOT_READ:  # cannot tell whether it is held
            pool.defer(f"{repo_full_name}#{judged}: the issue could not be read", pool.RecordUnread)
        if row is not None:
            held = held_for_owner(repo_full_name, judged, row.get("title"), row.get("body"), context)
            if held:
                return f"post-merge step not run: issue #{judged}: {held}"
    if judged:  # a condition code can read (a core-staleness issue) needs no deploy wait, verifier or closer
        from consumer import close_by_code  # lazy: it imports the closure pipeline

        settled = close_by_code.close_if_met(repo_full_name, judged)
        if settled is not None:
            log(f"poll: {context} -- issue #{judged}: {settled}")
            return f"issue #{judged}: {settled}"
    if base_ref:
        # Live items are judged only once the merge is deployed: with a deploy workflow the issue
        # waits on it (consumer/deploy_gate.py) and the verifier runs when that condition is met.
        from consumer.deploy_gate import wait_for_deploy

        deploy_outcome = wait_for_deploy(repo_full_name, pr, issue)
        if deploy_outcome is not None:
            log(f"poll: {context} -- live verification deferred: {deploy_outcome}")
            return deploy_outcome
        # Live done-when items: the verifier posts evidence then hands off to the closer
        # itself, so the ordinary closure check runs only when it did not take over.
        unverified = unverified_at_merge(repo_full_name, pr_number)
        if unverified is reads.COULD_NOT_READ:  # not "nothing unchecked": the closer would run without it
            pool.defer(f"{repo_full_name}#{pr_number}: the prosecutor's verdict could not be read", pool.RecordUnread)
        outcome = verify_from_merged_pr(repo_full_name, pr_number, pr_body, base_ref, head_ref, unverified, issue)
        if outcome is None:
            outcome = check_closure_from_merged_pr(repo_full_name, pr_body, base_ref, head_ref, unverified, issue)
        log(f"poll: {context} -- post-merge step: {outcome}")
        return outcome
    return "no base branch: post-merge step not run"


def release_issue(repo_full_name: str, issue_number: int, context: str, pr_number: int) -> None:
    """Release an issue whose PR is terminally stuck: the issue waits on its PR (the one decider
    ask was already made on the PR, so none is made here), then hands its slot on. An issue already
    waiting on that PR for its post-merge step keeps that wait."""
    from consumer.open_pr_dependency import depend_on_open_pr

    if not intake.require(repo_full_name, issue_number):
        return
    awaits = waiting.awaits_merge(repo_full_name, issue_number, pr_number)
    if awaits is reads.COULD_NOT_READ:
        # Not "does not wait": a new wait would replace the post-merge one. No state is written; the issue keeps its
        # labels, and the startup sweep (recover_leaked_claims) frees a claim that is still held.
        log(f"poll: {context} -- issue #{issue_number}: whether it waits on PR #{pr_number} could not be read, "
            "its release is not recorded")
    elif awaits:
        log(f"poll: {context} -- issue #{issue_number} already waits on PR #{pr_number} for its post-merge step")
    else:
        recorded = depend_on_open_pr(repo_full_name, issue_number, pr_number, references_issue=True)
        log(f"poll: {context} -- released issue #{issue_number}, waiting on PR #{pr_number}: "
            f"{'wait recorded' if recorded else 'wait NOT recorded'}")
    submit_background(claim_next_ready, repo_full_name, context=f"{context} release-handoff")


def dispatch_ready(repo_full_name: str, issue_number: int) -> None:
    """transition() wrote `ready` for this issue: dispatch that very issue as a pool task, not a
    fresh label search (which lags the write). Only the poller has a worker pool; the cron sweep
    dispatches for itself. At the per-repo cap the issue stays `ready` for the next freed slot's
    hand-off."""
    if get_dispatcher() is None:
        log(f"poll: transition -- dispatch_ready {repo_full_name}#{issue_number}: no worker pool in this "
            "process, left ready for the sweep")
        return
    submit_background(claim_next_ready, repo_full_name, context="transition", only=issue_number)


def _dispatch_one_ready(repo_full_name: str, issue_number: int, context: str) -> str | None:
    """Read one issue by number and dispatch it. dispatch_issue()'s claim guard (still `ready`,
    per-repo cap) decides whether it actually runs."""
    from consumer.escalate import _view

    data = _view(Item(repo_full_name, issue_number), "title,body")
    default_branch = _default_branch(repo_full_name)
    if not data or default_branch is None:
        log(f"poll: {context} -- claim_next_ready {repo_full_name}#{issue_number}: could not read the issue "
            "or default branch, left ready for the next hand-off")
        return None
    outcome = dispatch_issue(
        repo_full_name, issue_number, data.get("title") or "", data.get("body") or "", default_branch,
        context=f"{context} {repo_full_name}#{issue_number}",
    )
    if outcome == "not claimed":
        log(f"poll: {context} -- claim_next_ready {repo_full_name}#{issue_number}: not claimed "
            "(repo at its in-progress cap or no longer ready), left for the next hand-off")
    return outcome


def _recheck_waiters_of_closed_pr(payload: dict, pr: dict, delivery_id: str) -> None:
    """`pull_request.closed`: the PR is a target that changed, and a merged PR also releases
    items waiting on the issue it references (that issue still `waiting` for its post-merge step)."""
    repo = (payload.get("repository") or {}).get("full_name")
    if not repo or not pr.get("number") or repo not in load_enabled_repos():
        return
    outcomes = waiting.recheck_waiters(repo, pr["number"])
    if pr.get("merged"):
        referenced = find_referenced_issue(pr.get("body"), (pr.get("head") or {}).get("ref"))
        if referenced:
            outcomes += waiting.recheck_waiters(repo, referenced)
    log(f"poll: delivery {delivery_id} -- {repo}#{pr['number']} closed, re-checked waiters: {outcomes or 'none'}")
    if not pr.get("merged"):  # a PR leaving the queue unmerged is no push: hand the turn on
        from consumer import merge_order

        merge_order.advance(repo, context=f"delivery {delivery_id}", defer_unread=True)


def handle_message(secret: str, body: str, attributes: dict) -> str | None:
    """Verifies and filters one webhook delivery, then hands off to dispatch_pr() for the
    actual work. Returns dispatch_pr()'s own return value, or None for anything filtered
    out before reaching it (see dispatch_pr()'s own docstring for what None can mean).
    """
    event_type = attributes.get("x-github-event", {}).get("StringValue")
    signature = attributes.get("x-hub-signature-256", {}).get("StringValue")
    delivery_id = attributes.get("x-github-delivery", {}).get("StringValue", "unknown")

    if not verify(secret, body.encode(), signature):
        log(f"poll: delivery {delivery_id} -- signature verification FAILED, discarding")
        return None

    if event_type != "pull_request":
        log(f"poll: delivery {delivery_id} -- event type '{event_type}' not handled, ignoring")
        return None

    try:
        payload = json.loads(body)
    except json.JSONDecodeError as e:
        log(f"poll: delivery {delivery_id} -- body is not valid JSON: {e}")
        return None

    action = payload.get("action")
    if _is_fork_pr(payload.get("pull_request") or {}):
        log(f"poll: delivery {delivery_id} -- {(payload.get('repository') or {}).get('full_name')}"
            f"#{(payload.get('pull_request') or {}).get('number')} is from a fork, ignoring")
        return None
    if action not in HANDLED_ACTIONS:
        # Any other PR event still re-checks mergeability (no re-prosecution).
        repo = (payload.get("repository") or {}).get("full_name")
        number = (payload.get("pull_request") or {}).get("number")
        if repo and number and repo in load_enabled_repos():
            rebase_if_conflicting(repo, number, None, None, None, context=f"delivery {delivery_id}")
            return None
        log(f"poll: delivery {delivery_id} -- action '{action}' not handled, ignoring")
        return None

    pr = payload.get("pull_request", {})
    stepped_by_wait = False
    if action == "closed":
        # Read before the waiters are re-checked: an issue waiting on this PR gets its post-merge step from that
        # re-check, so it must not also get one below.
        issue = find_referenced_issue(pr.get("body"), (pr.get("head") or {}).get("ref")) if pr.get("merged") else None
        repo = (payload.get("repository") or {}).get("full_name")
        awaits = waiting.awaits_merge(repo, issue, pr.get("number")) if issue and repo else False
        if awaits is reads.COULD_NOT_READ:  # not "does not wait": the post-merge step would run beside the re-check
            pool.defer(f"{repo}#{issue}: whether it waits on PR #{pr.get('number')} could not be read",
                       pool.RecordUnread)
        stepped_by_wait = bool(awaits)
        _recheck_waiters_of_closed_pr(payload, pr, delivery_id)
    if action == "closed" and not pr.get("merged"):
        log(f"poll: delivery {delivery_id} -- PR closed without merging, ignoring")
        return None

    if self_deploy.is_fleet_merge(payload):
        deploy_outcome = self_deploy.deploy(payload)
        log(f"poll: delivery {delivery_id} -- fleet merge, self-deploy: {deploy_outcome}")

    repo_full_name = payload.get("repository", {}).get("full_name")
    pr_number = pr.get("number")
    head_sha = pr.get("head", {}).get("sha")
    head_ref = pr.get("head", {}).get("ref")
    pr_title = pr.get("title")
    pr_body = pr.get("body")
    base_ref = pr.get("base", {}).get("ref")

    if not all([repo_full_name, pr_number, head_sha, pr_title]):
        log(f"poll: delivery {delivery_id} -- payload missing repo/PR number/head sha/title, cannot act")
        return None

    if repo_full_name not in load_enabled_repos():
        log(f"poll: delivery {delivery_id} -- repo '{repo_full_name}' is not in enabled-repos.txt, refusing")
        return None

    if action == "closed":
        # Merged PR: inspect the FULL check rollup, not just the required subset.
        outcome = check_merged_pr(repo_full_name, pr_number, head_sha, base_ref, context=f"delivery {delivery_id}")
        log(f"poll: delivery {delivery_id} -- merged-pr check: {outcome}")
        if not stepped_by_wait:
            after_merge(repo_full_name, pr, context=f"delivery {delivery_id}")
        return None

    return dispatch_pr(
        repo_full_name, pr_number, head_sha, head_ref, pr_title, pr_body, base_ref,
        context=f"delivery {delivery_id}",
    )


def _wake_spent_waits(repo_full_name: str, issue_number: int) -> None:
    """A dispatch ran in the repo: items holding a spent timed wait run their closer again (waiting.wake_spent_waits)."""
    try:
        for line in waiting.wake_spent_waits(repo_full_name, exclude=issue_number):
            log(f"poll: woke a spent timed wait: {line}")
    except Exception as e:  # noqa: BLE001 -- a wake-up must never fail the dispatch
        log(f"poll: could not wake spent timed waits in {repo_full_name}: {e!r}")


def dispatch_issue(
    repo_full_name: str, issue_number: int, issue_title: str, issue_body: str, default_branch: str,
    context: str = "webhook", handoff: bool = True,
) -> str:
    """The whole claim-then-implement pipeline for one `ready`-labelled issue, independent
    of where the call came from -- a real webhook event (handle_issue_message()) or the
    startup backstop (claim_next_ready()) for an issue whose hand-off was lost. Both reach
    this, so a backstopped issue gets EXACTLY the same treatment a fresh `labeled` event
    would -- the same discipline dispatch_pr() already follows for PRs.

    claim_ready_issue()'s per-issue lock + live still-`ready` check is the real guard here, so
    two near-simultaneous triggers (a webhook delivery and the startup backstop) can double-fire this
    call, but only one of them will ever actually claim and dispatch. It also enforces the
    per-repo cap (FLEET_MAX_IN_PROGRESS_PER_REPO).
    """
    if not intake.require(repo_full_name, issue_number):
        log(f"poll: {context} -- issue #{issue_number} does not carry the intake label, not dispatched")
        return "not claimed"
    held = held_for_owner(repo_full_name, issue_number, issue_title, issue_body, f"poll: {context}")
    if held:  # every `ready` path ends here: claim_next_ready(), a `labeled` event, a hand-off
        return held
    # A live-only issue (every Done-when item needs a live run, no code change) can never be
    # acted on by the implementer: route it to the verifier lane, never claim/implement it.
    from consumer import held_list
    if held_list.is_report(repo_full_name, issue_title):
        outcome = "SKIPPED: the fleet's liveness report and held list are reports, never claimed or implemented"
        log(f"poll: {context} -- issue #{issue_number} -- {outcome}")
        return outcome
    if usage_limit.is_login_issue(repo_full_name, issue_title) \
            or usage_limit.is_decision_issue(repo_full_name, issue_title):
        outcome = "SKIPPED: an install-wide notice is the owner's, never claimed or implemented"
        log(f"poll: {context} -- issue #{issue_number} -- {outcome}")
        return outcome
    # An owner-only item (nothing to build, by its own body) is never claimed or implemented: it is the owner's.
    from consumer.owner_only import hold, is_owner_only
    if is_owner_only(issue_body):
        with _claimed_work(repo_full_name, issue_number) as held:
            labels = current_issue_labels(repo_full_name, issue_number) if held else None
            if held and labels is None:  # not "no longer ready": the labels could not be read; redelivered
                pool.defer(f"{repo_full_name}#{issue_number}: its labels could not be read", pool.RecordUnread)
            if labels is None or STATE_READY not in labels:
                log(f"poll: {context} -- issue #{issue_number} is no longer ready, not held for the owner")
                return "not claimed"
            outcome = hold(repo_full_name, issue_number, issue_title, issue_body, default_branch)
        log(f"poll: {context} -- issue #{issue_number} is owner-only: {outcome}")
        return outcome
    from consumer.closure_gaps import fetch_requeued_gaps
    from consumer.live_done_when import is_live_only
    # The closer's last verdict re-queued this issue with code gaps: it goes to the implementer with them, whatever
    # the body reads as. Otherwise a misread body loops verifier -> closer -> ready forever.
    requeued = fetch_requeued_gaps(repo_full_name, issue_number)
    if requeued is reads.COULD_NOT_READ:  # not "no gaps": the issue would be routed without them
        pool.defer(f"{repo_full_name}#{issue_number}: its closer verdict could not be read", pool.RecordUnread)
    requeued_with_gaps = bool(requeued)
    if retry.holds_wait(Item(repo_full_name, issue_number)):  # its labels do not say yet that it waits
        log(f"poll: {context} -- issue #{issue_number} has a wait still to be written, not dispatched")
        return "not claimed"
    if not requeued_with_gaps and is_live_only(issue_body):
        from consumer.verify import route_none, verify_live_issue
        ran: dict = {}
        outcome = verify_live_issue(repo_full_name, issue_number, issue_title, issue_body, default_branch,
                                    extra_evidence="Dispatch (deterministic): every open Done-when item is live; no code change remains.",
                                    fallback_items=(issue_title,), result=ran)
        if outcome.startswith("NONE"):
            outcome = f"VERIFY: live-only, verifier could not complete ({outcome}); {route_none(repo_full_name, issue_number, outcome, ran, issue_title)}"
        log(f"poll: {context} -- issue #{issue_number} is live-only, routed to verifier: {outcome}")
        return outcome

    # A prose-only issue (no parseable Done-when list) can be live-only without the deterministic
    # check seeing it (e.g. a prose-only body). An already-`ready` issue never passes triage again,
    # so triage's VERIFY would never fire: run triage here and let it route VERIFY (or any other
    # non-READY verdict) before the implementer is ever claimed.
    # The same applies to a mixed-wording body (a Done-when list where is_live_only sees a
    # "code" item, e.g. "another issue closed" next to "A live E2E run passes"): re-triage any issue with
    # a live-flavoured Done-when item or an E2E / live-acceptance mention too.
    # The closer's own verdict re-queued this issue with a confirmed gap list (closure_gaps): it goes to the
    # implementer with that list. Re-triaging it would ask "is it done?" again, and triage's LOOKS_DONE sends it
    # straight back to the closer, a round trip that spends the budget while the implementer never runs
    # (four rounds, then budget-spent parks).
    from consumer.live_done_when import needs_live_retriage
    if needs_live_retriage(issue_title, issue_body) and requeued_with_gaps:
        log(f"poll: {context} -- issue #{issue_number} was re-queued by the closer with its gap list, "
            "to the implementer without re-triage")
    elif needs_live_retriage(issue_title, issue_body):
        # Only a live `ready` issue is re-triaged (the claim is the next step and re-checks it too).
        labels = current_issue_labels(repo_full_name, issue_number)
        if labels is None:  # not "no longer ready": the labels could not be read; redelivered
            pool.defer(f"{repo_full_name}#{issue_number}: its labels could not be read", pool.RecordUnread)
        if STATE_READY not in labels:
            log(f"poll: {context} -- issue #{issue_number} is no longer ready, not re-triaged or dispatched")
            return "not claimed"
        if STATE_EPIC in labels and (repo_full_name, issue_number) in usage_limit.remembered_epics():
            # A redelivery of the message the usage limit cut off: re-triaging here could run a second planner.
            outcome = "EPIC: a usage limit cut off its planner, which runs from the pause record"
            log(f"poll: {context} -- issue #{issue_number} -- {outcome}")
            return outcome
        triaged = budget.triaged_ready(repo_full_name, issue_number, issue_body)
        if triaged is reads.COULD_NOT_READ:  # not "not triaged": a paid triage run over a record that could not be read
            pool.defer(f"{repo_full_name}#{issue_number}: whether it was triaged could not be read", pool.RecordUnread)
        if triaged:
            # Already triaged READY with this body and still `ready`: a failed claim (cap, unreadable labels, rate
            # limit) leaves it for the next claim pass; it is not triaged again.
            log(f"poll: {context} -- issue #{issue_number} already triaged READY, body unchanged, not re-triaged")
        else:
            from consumer.triage import check_ready_for_triage
            try:
                triage_outcome = check_ready_for_triage(repo_full_name, issue_number, issue_title, issue_body,
                                                        default_branch, keep_ready=True)
            except pool.UsageLimited:
                waiting.remember_if_epic((repo_full_name, issue_number))  # no hand-off claims a `ready` epic
                raise
            if not triage_outcome.startswith("READY"):  # only READY allows the claim
                log(f"poll: {context} -- issue #{issue_number} re-triaged before implementing: {triage_outcome}")
                return triage_outcome

    usage_limit.defer_if_held()  # no claim while paused: the issue stays `ready`
    with _claimed_work(repo_full_name, issue_number) as held:
        if not held or not claim_ready_issue(repo_full_name, issue_number):
            log(f"poll: {context} -- issue #{issue_number} not claimed (no longer ready, repo at cap, or claim failed)")
            return "not claimed"

        if not requeued_with_gaps and is_live_only_body(issue_body):
            # Closer re-queues and manual `ready` labels bypass triage: an issue whose only
            # remaining work is a live run belongs to the verifier lane, never the implementer.
            log(f"poll: {context} -- issue #{issue_number} is live-only, dispatching verifier")
            try:
                from consumer.verify import route_none, verify_live_issue
                ran: dict = {}
                outcome = verify_live_issue(repo_full_name, issue_number, issue_title, issue_body, default_branch,
                                            fallback_items=(issue_title,), result=ran)
                budget.returned(repo_full_name, issue_number, "implementer")
                if outcome.startswith("NONE"):
                            outcome = f"VERIFY: live-only, verifier could not complete ({outcome}); {route_none(repo_full_name, issue_number, outcome, ran, issue_title)}"
                log(f"poll: {context} -- verify: {outcome}")
            finally:
                if handoff:
                    submit_background(claim_next_ready, repo_full_name, exclude={issue_number})
            return outcome

        looped = _loop_tripped(repo_full_name, issue_number, "issue",
                               hashlib.sha256((issue_body or "").encode()).hexdigest()[:12])
        if looped:
            return "LOOP: re-dispatched too many times without progress, needs-human"
        log(f"poll: {context} -- claimed issue #{issue_number}, dispatching implementer")
        # a dispatch is the event a spent timed wait waits on; its own thread keeps this off the dispatch path
        threading.Thread(target=_wake_spent_waits, args=(repo_full_name, issue_number), daemon=True).start()
        try:
            outcome = implement_issue(repo_full_name, issue_number, issue_title, issue_body, default_branch)
            budget.returned(repo_full_name, issue_number, "implementer")
            log(f"poll: {context} -- implement: {outcome}")
        finally:
            # The slot just freed (whatever the outcome) -- hand it to the next ready issue now
            # rather than waiting for the startup backstop. claim_next_ready() never raises.
            # In the poller it is submitted as its own pool task (a free slot, like any message)
            # so this handler returns and its message is deleted instead of chaining builds.
            if handoff:
                submit_background(claim_next_ready, repo_full_name, exclude={issue_number})
        return outcome


@contextlib.contextmanager
def _claimed_work(repo_full_name: str, issue_number: int):
    """The issue's lease for the whole piece of work (claim to outcome). Yields whether it was
    taken. If the work raises and the issue still carries fleet-in-progress, routes it to
    ERROR (`needs-human` with the exception as its cause, never back to ready: a recurring exception would loop)
    before re-raising."""
    with lease.hold(lease.issue_lease(repo_full_name, issue_number)) as held:
        try:
            yield held
        except pool.UsageLimited:
            # No restart follows to recover the claim: it goes back to `ready`, where it was claimed from.
            loop_breaker.uncount(repo_full_name, issue_number, "issue")
            if held and _holds_claim(repo_full_name, issue_number):
                transition(Item(repo_full_name, issue_number), STATE_READY)
            raise
        except pool.AgentDeferred:
            # Transient: no ERROR route, no gap. No agent works it, so the claim goes back to `ready`: the
            # redelivery (or retry_deferred_handoffs()) finds nothing to claim on an in-progress issue.
            _release_deferred_claim(repo_full_name, issue_number, held)
            raise
        except Exception as e:
            if held and _holds_claim(repo_full_name, issue_number):
                from consumer.escalate import exception_fault

                try:
                    apply_route("implementer", "ERROR", repo_full_name, issue_number, fault=exception_fault(e))
                except pool.RecordUnread:
                    _release_deferred_claim(repo_full_name, issue_number, held)
                    raise
            raise


def _release_deferred_claim(repo_full_name: str, issue_number: int, held: bool) -> None:
    """The work was deferred (no agent may start, or its failure could not be recorded): no restart need follow to
    recover the claim, so it goes back to `ready` for the redelivery or the retried hand-off. No hand-off now: it
    would run the same work at once, and again for as long as the cause of the deferral lasts. Never raises: the
    deferral being re-raised must stay the one that propagates, or its hand-off is not recorded for retry."""
    loop_breaker.uncount(repo_full_name, issue_number, "issue")
    if held and _holds_claim(repo_full_name, issue_number):
        try:
            transition(Item(repo_full_name, issue_number), STATE_READY, handoff=False)
        except Exception as e:  # noqa: BLE001
            log(f"poll: claim on {repo_full_name}#{issue_number} could not be released ({e!r}); "
                "recover_leaked_claims frees it")


def _claim_labels(repo_full_name: str, issue_number: int):
    """The issue's labels, read with reads.read()'s tries; COULD_NOT_READ when they cannot be (gh failed, bad output, or
    no token for the repo: the RuntimeError of env_for). An empty set is a real answer."""
    def run():
        try:
            labels = current_issue_labels(repo_full_name, issue_number)
        except RuntimeError as e:  # no token for the repo: gh cannot be run
            run.why = f"{type(e).__name__}: {e}"
            return None
        return subprocess.CompletedProcess([], 0 if labels is not None else 1, stdout=labels, stderr="labels unreadable")

    run.why = ""
    return reads.read("poll._claim_labels", f"{repo_full_name}#{issue_number}", run,
                      lambda r: r.stdout if r.returncode == 0 else reads.COULD_NOT_READ, lambda: run.why)


def _holds_claim(repo_full_name: str, issue_number: int, release: str = "released") -> bool:
    """_claim_state() is True."""
    return _claim_state(repo_full_name, issue_number, release) is True


def _claim_state(repo_full_name: str, issue_number: int, release: str = "released") -> bool | None:
    """True only when the issue's labels were read and carry in-progress. False when they were read and do not, and
    None when they could not be read (logged loudly): the caller then writes NO state, so a claim is never put
    back to `ready` (or routed) blind; recover_leaked_claims frees it. Never raises: it runs inside handlers that are
    re-raising the exception that matters."""
    try:
        labels = _claim_labels(repo_full_name, issue_number)
    except Exception as e:  # noqa: BLE001 -- the exception being re-raised stays the one that propagates
        log(f"poll: claim on {repo_full_name}#{issue_number} could not be {release}: labels unreadable ({e!r}); "
            "recover_leaked_claims frees it")
        return None
    if labels is reads.COULD_NOT_READ:
        log(f"poll: claim on {repo_full_name}#{issue_number} could not be {release}: labels unreadable; "
            "recover_leaked_claims frees it")
        return None
    return is_in_progress(labels)


def release_unheld_claim(repo: str, number: int, context: str, announce: str, comment: str,
                         claimed_at: float | None = None) -> bool | None:
    """The one "claimed, no holder" release, for startup and the liveness scan. Takes the issue's lease (a held one is
    live work), re-reads the labels under it and releases an in-progress issue to `ready`, unless its wait is still to
    be written (retry.holds_wait()). True: released. False: nothing to release. None: it could not be told or written.

    Taking the lease rewrites the claim time the liveness scan ages the claim from, so anything short of a release puts
    it back: `claimed_at`, else the lease's own, else (never taken) a time already past the grace period."""
    from consumer.transition import Item, transition

    name = lease.issue_lease(repo, number)
    if claimed_at is None:
        claimed_at = lease.taken_at(name)
    if claimed_at is None:
        claimed_at = time.time() - config.get().claim_grace_minutes * 60
    with lease.hold(name) as held:
        if not held:
            return False
        released = False
        try:
            if retry.holds_wait(Item(repo, number)):
                log(f"poll: {context} -- {repo}#{number} keeps its claim: its wait is still to be written")
                return False
            claimed = _claim_state(repo, number, release="recovered")
            if claimed is not True:
                return claimed
            log(announce)
            released = transition(Item(repo, number), STATE_READY, handoff=False)
            if not released:
                return None
            # Said only once written: a failing write is retried every scan, and must not add a comment each time.
            try:  # the comment must never undo or fail the release
                from consumer.implement import post_comment_on_issue

                post_comment_on_issue(repo, number, f"{comment}\n\n(via {PRODUCT_NAME})")
            except Exception as e:  # noqa: BLE001
                log(f"poll: {context} -- could not comment on {repo}#{number}: {e!r}")
        finally:
            if not released:
                lease.restamp(name, claimed_at)
    dispatch_ready(repo, number)  # after the lease is free: the dispatched task takes it
    return True


def recover_leaked_claims() -> None:
    """Poller startup: an open fleet-in-progress issue whose lease can be taken has lost its
    holder and is released to ready (release_unheld_claim()). No grace period: nothing was running."""
    for repo in sorted(load_enabled_repos()):
        # Both label names: an issue still carrying the pre-rename label has lost its holder too.
        try:
            numbers = in_progress_issue_numbers(repo)
        except Exception as e:  # noqa: BLE001 -- one repo that cannot be read (no token) does not stop the others
            log(f"poll: startup -- {repo}: its in-progress issues could not be read ({e!r}); its claims are not recovered")
            continue
        if numbers is None:
            log(f"poll: startup -- {repo}: its in-progress issues could not be read; its claims are not recovered")
            continue
        for number in sorted(numbers):
            if intake.may_work_issue(repo, number) is not True:  # unlabelled or unreadable: its labels are left
                continue
            release_unheld_claim(
                repo, number, "startup", f"poll: startup -- {repo}#{number} has no holder, releasing to ready",
                "The poller restarted while this issue was being worked on and the work was "
                "interrupted. Re-queued as `ready`; it will be claimed again.")


def _ready_issues_oldest_first(repo_full_name: str) -> list[dict] | None:
    result = subprocess.run(
        ["gh", "issue", "list", "--repo", repo_full_name, "--state", "open", "--label", STATE_READY,
         "--limit", "100", "--json", "number,title,body,createdAt,labels"],
        env=env_for(repo_full_name), capture_output=True, text=True,
    )
    if result.returncode != 0:
        return None
    try:
        issues = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    return sorted(issues, key=lambda i: (i.get("createdAt") or "", i["number"]))


def _capacity_reason(repo_full_name: str) -> str:
    """Why a hand-off stopped at the cap: a real cap, or a count that could not be read."""
    from consumer.issue_state import in_progress_count
    return "in-progress count unreadable (treated as at cap)" if in_progress_count(repo_full_name) is None \
        else "repo at its in-progress cap"


def _default_branch(repo_full_name: str) -> str | None:
    result = subprocess.run(
        ["gh", "repo", "view", repo_full_name, "--json", "defaultBranchRef", "--jq", ".defaultBranchRef.name"],
        env=env_for(repo_full_name), capture_output=True, text=True,
    )
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def claim_next_ready(repo_full_name: str, context: str = "handoff", exclude: set[int] | None = None,
                     only: int | None = None) -> str | None:
    """Event-driven hand-off of a freed in-progress slot: lists the repo's open `ready`
    issues oldest first and dispatches the first one
    through dispatch_issue() -- the same path as a fresh `labeled` event. Continues down the
    queue as each dispatched issue finishes (each issue is tried at most once per call). An issue
    that defers on its own unreadable record (pool.RecordUnread) is skipped; any other deferral ends the call.
    Returns the last dispatched outcome, or None if nothing was dispatched. Never raises.
    claim_ready_issue() remains the guard, so two workers finishing at once cannot double-claim.
    `exclude` lists issue numbers never to dispatch in this call (e.g. the issue that just
    finished and may have been requeued as `ready`, such as after an ALREADY_DONE decline).
    `only` dispatches that one issue, read by number, with no label search (transition() just
    wrote `ready` for it and a label search can lag the write).
    No message is behind this call, so nothing would redeliver a deferred dispatch: it is recorded
    (pool.remember_handoff()) and the check pass runs it again (retry_deferred_handoffs()). An unreadable record
    (pool.RecordUnread) is not: that issue stays `ready` for a later hand-off.
    """
    if only is not None:
        try:
            return _dispatch_one_ready(repo_full_name, only, context)
        except pool.RecordUnread as exc:  # no timed retry: it can follow a paid run, and the record may stay unread
            log(f"poll: {context} -- claim_next_ready {repo_full_name}#{only}: deferred, left ready for the next "
                f"hand-off ({exc!r})")
            return None
        except pool.AgentDeferred as exc:
            pool.remember_handoff(repo_full_name, only)
            log(f"poll: {context} -- claim_next_ready {repo_full_name}#{only}: deferred, retried by the "
                f"check pass ({exc!r})")
            return None
        except Exception as exc:  # never fail the worker
            log(f"poll: {context} -- claim_next_ready error for {repo_full_name}#{only}: {exc!r}")
            return None
    last_outcome: str | None = None
    tried: set[int] = set(exclude or ())
    number = None
    try:
        while True:
            issues = _ready_issues_oldest_first(repo_full_name)
            if issues is None:  # not "no ready issues": the listing could not be read; the next hand-off lists again
                log(f"poll: {context} -- claim_next_ready {repo_full_name}: could not read the ready issues")
                return last_outcome
            if not issues:
                log(f"poll: {context} -- claim_next_ready {repo_full_name}: no ready issues")
                return last_outcome
            default_branch = None
            dispatched = False
            for issue in issues:
                number = issue["number"]
                if number in tried:
                    continue
                if any((l.get("name") if isinstance(l, dict) else l) == "epic" for l in issue.get("labels") or ()):
                    # An epic is never built as one item: the planner and the owner's approval own it.
                    tried.add(number)
                    log(f"poll: {context} -- claim_next_ready {repo_full_name}#{number}: carries `epic`, skipped")
                    continue
                if intake.may_work_issue(repo_full_name, number, issue.get("labels")) is not True:
                    tried.add(number)  # unlabelled, or unreadable: the next hand-off lists again
                    continue
                if repo_at_capacity(repo_full_name):
                    log(f"poll: {context} -- claim_next_ready {repo_full_name}: {_capacity_reason(repo_full_name)}")
                    return last_outcome
                default_branch = _default_branch(repo_full_name)
                if default_branch is None:
                    log(f"poll: {context} -- claim_next_ready {repo_full_name}: could not read default branch, not handing off")
                    return last_outcome
                tried.add(number)
                outcome, unread = pool.skip_unread(functools.partial(
                    dispatch_issue, repo_full_name, number, issue["title"], issue.get("body") or "", default_branch,
                    context=f"{context} {repo_full_name}#{number}", handoff=False,
                ))
                if unread is not None:
                    log(f"poll: {context} -- claim_next_ready {repo_full_name}#{number}: deferred, skipped ({unread!r})")
                    continue
                if outcome == "not claimed":
                    # Lost this issue to another claimer, or the repo hit its cap. At the cap
                    # stop (others own the hand-off); otherwise try the next ready issue.
                    if repo_at_capacity(repo_full_name):
                        log(f"poll: {context} -- claim_next_ready {repo_full_name}: {_capacity_reason(repo_full_name)}")
                        return last_outcome
                    continue
                last_outcome = outcome
                dispatched = True
                break
            if not dispatched:
                log(f"poll: {context} -- claim_next_ready {repo_full_name}: all ready issues already tried")
                return last_outcome
    except pool.AgentDeferred as exc:  # holds for the whole queue: the same hand-off runs again, this issue included
        pool.remember_handoff(repo_full_name, exclude=tried - {number})
        log(f"poll: {context} -- claim_next_ready {repo_full_name}: deferred, retried by the check pass ({exc!r})")
        return last_outcome
    except Exception as exc:  # the hand-off must never fail the worker that just finished
        log(f"poll: {context} -- claim_next_ready error for {repo_full_name}: {exc!r}")
        return last_outcome


def retry_deferred_handoffs() -> list[str]:
    """Runs the hand-offs claim_next_ready() recorded as deferred, once an agent may start again (no usage-limit
    pause, no drain, disk headroom); until then they stay recorded. The record lives in memory: after a restart
    the startup backstop hands off every `ready` issue. Returns what was submitted."""
    if (not pool.handoffs_pending() or usage_limit.holds() or self_deploy.restart_requested()
            or not tmp_hygiene.guard_dispatch()):
        return []
    out: list[str] = []
    for (repo, only), exclude in pool.take_handoffs().items():
        if only is not None:  # the redelivery or another hand-off may have taken it: only a `ready` issue runs
            labels = _claim_labels(repo, only)
            if labels is not reads.COULD_NOT_READ and STATE_READY not in labels:
                continue
        submit_background(claim_next_ready, repo, context="check pass", exclude=set(exclude), only=only)
        out.append(repo if only is None else f"{repo}#{only}")
    return out


def _is_waiting(repo_full_name: str, issue_number: int):
    """True when the issue is `waiting`; COULD_NOT_READ when its labels could not be read (never "not waiting", which
    would triage an issue that may be held)."""
    try:
        labels = current_issue_labels(repo_full_name, issue_number)
    except Exception:  # noqa: BLE001
        return reads.COULD_NOT_READ
    return reads.COULD_NOT_READ if labels is None else STATE_WAITING in labels


def dispatch_issue_triage(
    repo_full_name: str, issue_number: int, issue_title: str, issue_body: str, default_branch: str,
    context: str = "webhook", labels: list[str] | None = None,
) -> str:
    """The pipeline's actual entry point: a genuinely new issue -> triage. Fires only on a
    real `opened` webhook delivery -- deliberately no sweep equivalent, so an issue
    already open before this shipped is never retroactively triaged (same "new work only"
    scoping the epic driver already applied to its own four pre-existing epics). Every
    triage dispatch before this existed was a manual, by-hand call; this is what makes the
    pipeline self-starting instead of needing an operator to kick off every single issue.

    No closer runs first: triage itself asks whether the checkout shows the issue resolved, and its LOOKS_DONE hands
    that evidence to the closer, which closes only on its own verification. An owner-only item's closure check is
    owner_only.hold()'s, reached through triage.
    """
    if not intake.require(repo_full_name, issue_number):
        outcome = "SKIPPED: the issue does not carry the intake label"
        log(f"poll: {context} -- issue #{issue_number} -- {outcome}")
        return outcome
    # An issue created already blocked (e.g. a milestone sibling) must NOT be triaged now:
    # NOT_READY would park it at needs-human, which nothing ever re-triggers. A wait is released
    # to ready when its target changes. Legacy dependency labels on a new issue are converted
    # to a recorded wait (wait_on) here; an issue already at `waiting` is left to its record.
    if waiting.migrate_issue(repo_full_name, issue_number, labels or []):
        held = True
    else:
        held = _is_waiting(repo_full_name, issue_number)
        if held is reads.COULD_NOT_READ:  # not "not waiting": triage would run over a held issue
            pool.defer(f"{repo_full_name}#{issue_number}: its labels could not be read, so triage is not run",
                       pool.RecordUnread)
    if held:
        outcome = "DEFERRED: waiting on its recorded dependencies; released once they resolve"
        log(f"poll: {context} -- issue #{issue_number} opened -- {outcome}")
        return outcome

    from consumer import held_list
    if held_list.is_report(repo_full_name, issue_title):
        outcome = "SKIPPED: the fleet's liveness report and held list are reports, never triaged or dispatched"
        log(f"poll: {context} -- issue #{issue_number} opened -- {outcome}")
        return outcome

    if usage_limit.is_login_issue(repo_full_name, issue_title):
        outcome = "SKIPPED: the lost-login notice is the owner's, never triaged"
        log(f"poll: {context} -- issue #{issue_number} opened -- {outcome}")
        return outcome

    if usage_limit.is_decision_issue(repo_full_name, issue_title):
        outcome = "SKIPPED: the usage-limit decision is the owner's, never triaged"
        log(f"poll: {context} -- issue #{issue_number} opened -- {outcome}")
        return outcome

    if is_fleet_capability_issue(repo_full_name, issue_title, issue_body):
        outcome = "SKIPPED: fleet fault issue is already specified; routed to the gap flow, not triage"
        log(f"poll: {context} -- issue #{issue_number} opened -- {outcome}")
        return outcome

    log(f"poll: {context} -- issue #{issue_number} opened, dispatching triage")
    outcome = check_ready_for_triage(repo_full_name, issue_number, issue_title, issue_body, default_branch)
    log(f"poll: {context} -- triage: {outcome}")
    return outcome


def handle_issue_closed(payload: dict, delivery_id: str) -> str | None:
    """`issues.closed` (a human closed it; the fleet's own closes re-check from transition()):
    the issue is a target that changed, so re-check every item waiting on it."""
    repo = (payload.get("repository") or {}).get("full_name")
    number = (payload.get("issue") or {}).get("number")
    if not repo or not number:
        log(f"poll: delivery {delivery_id} -- closed issue payload missing repo/number, cannot act")
        return None
    if repo not in load_enabled_repos():
        log(f"poll: delivery {delivery_id} -- repo '{repo}' is not in enabled-repos.txt, refusing")
        return None
    outcomes = waiting.recheck_waiters(repo, number)
    log(f"poll: delivery {delivery_id} -- {repo}#{number} closed, re-checked waiters: {outcomes or 'none'}")
    sender = payload.get("sender") or {}
    if sender.get("login") and _is_bot_actor(repo, sender["login"], sender.get("type")):
        return "; ".join(outcomes) or None  # a fleet close: transition() already completed it
    issue = payload.get("issue") or {}
    names = {(l or {}).get("name") for l in issue.get("labels") or []}
    from consumer.issue_state import RECOGNISED_STATE_LABELS
    from consumer.routes import CLOSED
    from consumer.transition import Item, transition

    # an epic's state labels clear the same way
    if names & RECOGNISED_STATE_LABELS and intake.require(repo, number, issue.get("labels") or []):
        transition(Item(repo, number), CLOSED)
    # A milestone closing advanced its epic above: recheck_waiters() found the epic's record naming it.
    return "; ".join(outcomes) or None


def handle_issue_message(secret: str, body: str, attributes: dict) -> str | None:
    """Verifies and filters one `issues` webhook delivery, then hands off to
    dispatch_issue_triage() on a genuine `opened` action, dispatch_issue() when `ready`
    was just applied. Mirrors
    handle_message()'s shape exactly -- same verification, same allowlist gate -- for the
    issue side of the pipeline PRs already had.
    """
    event_type = attributes.get("x-github-event", {}).get("StringValue")
    signature = attributes.get("x-hub-signature-256", {}).get("StringValue")
    delivery_id = attributes.get("x-github-delivery", {}).get("StringValue", "unknown")

    if not verify(secret, body.encode(), signature):
        log(f"poll: delivery {delivery_id} -- signature verification FAILED, discarding")
        return None

    if event_type != "issues":
        log(f"poll: delivery {delivery_id} -- event type '{event_type}' not handled, ignoring")
        return None

    try:
        payload = json.loads(body)
    except json.JSONDecodeError as e:
        log(f"poll: delivery {delivery_id} -- body is not valid JSON: {e}")
        return None

    action = payload.get("action")
    if action not in ISSUE_HANDLED_ACTIONS:
        log(f"poll: delivery {delivery_id} -- issue action '{action}' not handled, ignoring")
        return None

    # "labeled" only matters here for LABELED_TRIGGERS (`ready`) -- any
    # other label (anything) is somebody/something else's concern, not
    # this trigger's. "opened" has no label field to check at all.
    label_name = None
    if action == "closed":
        return handle_issue_closed(payload, delivery_id)
    if action == "labeled":
        # A label the fleet wrote itself is not a trigger: transition() dispatches directly.
        sender = payload.get("sender") or {}
        if sender.get("login") and _is_bot_actor(payload.get("repository", {}).get("full_name"), sender["login"], sender.get("type")):
            log(f"poll: delivery {delivery_id} -- label applied by the fleet bot/non-human, ignoring")
            return None
        label_name = (payload.get("label") or {}).get("name")
        if label_name not in LABELED_TRIGGERS and not intake.is_intake_label(label_name):
            log(f"poll: delivery {delivery_id} -- label '{label_name}' triggers nothing here, ignoring")
            return None

    issue = payload.get("issue", {})
    repository = payload.get("repository", {})
    repo_full_name = repository.get("full_name")
    default_branch = repository.get("default_branch")
    issue_number = issue.get("number")
    issue_title = issue.get("title")
    issue_body = issue.get("body") or ""

    if action == "edited":
        # Only a real body change re-triggers: by a human maintainer on a needs-human issue, or on an issue or epic
        # waiting on a gap after runs without a verdict, whose inputs it changes.
        if "body" not in (payload.get("changes") or {}):
            log(f"poll: delivery {delivery_id} -- issue edit did not change the body, ignoring")
            return None
        if issue.get("pull_request"):
            log(f"poll: delivery {delivery_id} -- edit on a PR, ignoring")
            return None
        if repo_full_name not in load_enabled_repos():
            log(f"poll: delivery {delivery_id} -- repo '{repo_full_name}' is not in enabled-repos.txt, refusing")
            return None
        sender = payload.get("sender") or {}
        if _is_bot_actor(repo_full_name, sender.get("login"), sender.get("type")):
            log(f"poll: delivery {delivery_id} -- edit by the fleet bot/non-human, ignoring")
            return None
        if not intake.require(repo_full_name, issue_number):
            log(f"poll: delivery {delivery_id} -- {repo_full_name}#{issue_number} edited: no intake label, ignoring")
            return None
        labels = {l.get("name") for l in issue.get("labels") or []}
        on_a_gap = no_verdict.waits_on_a_gap(Item(repo_full_name, issue_number)) if STATE_WAITING in labels else False
        if on_a_gap is reads.COULD_NOT_READ:  # not "does not wait on a gap"
            pool.defer(f"{repo_full_name}#{issue_number}: its record could not be read, so whether it waits on a gap "
                       "is unknown", pool.RecordUnread)
        if on_a_gap:
            outcome = _recheck_waiting(Item(repo_full_name, issue_number))
            log(f"poll: delivery {delivery_id} -- {repo_full_name}#{issue_number} edited while waiting after runs "
                f"without a verdict: {outcome}")
            return outcome
        if STATE_NEEDS_HUMAN not in labels:
            log(f"poll: delivery {delivery_id} -- edited issue is not parked, ignoring")
            return None
        item = Item(repo_full_name, issue_number)
        pending = {"event": retry.EDITED, "editors": [sender["login"]]}
        with _retried_intake(item, pending, f"delivery {delivery_id}"):
            maintainer = is_repo_maintainer(repo_full_name, sender["login"])
            if maintainer is reads.COULD_NOT_READ:
                retry.failed(item, f"the write access of editor {sender['login']} could not be read", intake=pending)
                return None
            if not maintainer:
                log(f"poll: delivery {delivery_id} -- {repo_full_name}#{issue_number} edited: not re-triaged, "
                    f"editor {sender['login']} has no write access")
                return None
            outcome = retriage_parked_issue(
                repo_full_name, issue_number, issue_title, issue_body, default_branch, f"delivery {delivery_id}"
            )
            _drop_pending_intake(item)  # this edit re-triaged it: an earlier one still waiting has nothing left to do
            return outcome
        return None

    if not all([repo_full_name, issue_number, issue_title, default_branch]):
        log(f"poll: delivery {delivery_id} -- payload missing repo/issue number/title/default branch, cannot act")
        return None

    if repo_full_name not in load_enabled_repos():
        log(f"poll: delivery {delivery_id} -- repo '{repo_full_name}' is not in enabled-repos.txt, refusing")
        return None

    if action == "labeled" and intake.is_intake_label(label_name):
        login = (payload.get("sender") or {}).get("login")
        item = Item(repo_full_name, issue_number)
        pending = {"event": retry.OPENED, "editors": [login]} if login else {"event": retry.OPENED}
        with _retried_intake(item, pending, f"delivery {delivery_id}"):
            maintainer = is_repo_maintainer(repo_full_name, login) if login else False
            if maintainer is reads.COULD_NOT_READ:
                retry.failed(item, f"the write access of {login} could not be read", stateless=True, intake=pending)
                return None
            if not maintainer:
                log(f"poll: delivery {delivery_id} -- {repo_full_name}#{issue_number} labelled by {login}, who has no "
                    "write access: not triaged")
                return None
            return _intake_triage(repo_full_name, issue_number, issue_title, issue_body, default_branch,
                                  f"delivery {delivery_id}")
        return None

    if action == "opened":
        item = Item(repo_full_name, issue_number)
        with _retried_intake(item, {"event": retry.OPENED}, f"delivery {delivery_id}"):
            if not intake.require(repo_full_name, issue_number):
                log(f"poll: delivery {delivery_id} -- {repo_full_name}#{issue_number} opened without the intake label")
                return None
            trusted, reason = issue_author_trusted(repo_full_name, issue)
            if trusted is reads.COULD_NOT_READ:
                retry.failed(item, reason, stateless=True, intake={"event": retry.OPENED})
                return None
            if not trusted:
                log(f"poll: delivery {delivery_id} -- {repo_full_name}#{issue_number} opened: not triaged, {reason}; "
                    "a maintainer adopts it with the `ready` label")
                return None
            return _intake_triage(
                repo_full_name, issue_number, issue_title, issue_body, default_branch, f"delivery {delivery_id}",
                [l.get("name") for l in issue.get("labels") or [] if l.get("name")],
            )
        return None

    return dispatch_issue(
        repo_full_name, issue_number, issue_title, issue_body, default_branch,
        context=f"delivery {delivery_id}",
    )


@contextlib.contextmanager
def _retried_intake(item: Item, pending: dict, context: str):
    """An intake that raises (a failed clone, say) is recorded for the check pass to run again (retry.Retry.intake,
    saved, counted against the item's retries): its message is deleted and nothing else would triage the issue. A
    deferral is redelivered instead."""
    try:
        yield
    except pool.AgentDeferred:
        raise
    except Exception as e:  # noqa: BLE001
        log(f"poll: {context} -- intake of {item.repo}#{item.number} failed, recorded for the check pass: {e!r}")
        retry.failed(item, f"its intake raised {type(e).__name__}", stateless=pending["event"] == retry.OPENED,
                     intake=pending)


def _intake_triage(repo: str, number: int, title: str, body: str, branch: str, context: str,
                   labels: list[str] | None = None) -> str | None:
    """Triage for a new or newly labelled issue. With the intake label set, `opened` and `labeled` can both arrive
    for one issue, so it is triaged once: nothing is done while another event triages it, or once it is closed or
    has a fleet state. `labels` are the delivery's (None: the live ones)."""
    if not intake.label():
        return dispatch_issue_triage(repo, number, title, body, branch, context=context, labels=labels)
    with lease.hold(f"intake-{lease.issue_lease(repo, number)}") as held:
        if not held:
            log(f"poll: {context} -- {repo}#{number} is already being triaged, nothing to do")
            return None
        try:
            view = current_issue_view(repo, number)
        except Exception:  # noqa: BLE001
            view = None
        if view is None:
            pool.defer(f"{repo}#{number}: its labels could not be read, so triage is not run", pool.RecordUnread)
        closed, live = view
        if closed or live & RECOGNISED_STATE_LABELS:
            log(f"poll: {context} -- {repo}#{number} is closed or has a fleet state, nothing to do")
            return None
        return dispatch_issue_triage(repo, number, title, body, branch, context=context, labels=sorted(live))


def _drop_pending_intake(item: Item) -> None:
    entry = retry.get(item)
    if entry is not None and entry.intake:
        retry.done(item)


def run_pending_intake(item: Item) -> str:
    """The retry path's turn for a triage an author check held up (retry.Retry.intake): the issue is read again,
    the check repeated, and a trusted author's opened issue triaged, or a maintainer's body edit re-triaged. The
    entry goes once that has an answer; a failed read counts against its cap. A deferred agent propagates, and the
    entry stays."""
    pending = retry.get(item).intake
    repo, number = item.repo, item.number
    data = waiting._gh_json(repo, ["api", f"repos/{repo}/issues/{number}"])
    info = waiting._gh_json(repo, ["api", f"repos/{repo}"])
    if not isinstance(data, dict) or not isinstance(info, dict):
        retry.failed(item, "its pending author check could not read the issue")
        return "pending author check: the issue could not be read"
    labels = [l.get("name") for l in data.get("labels") or [] if l.get("name")]
    opened = pending["event"] == retry.OPENED
    stale = set(labels) & RECOGNISED_STATE_LABELS if opened else STATE_NEEDS_HUMAN not in labels
    if str(data.get("state") or "").lower() != "open" or stale:
        retry.done(item)
        return "pending author check dropped: the issue has moved on"
    if not intake.require(repo, number, labels):
        retry.done(item)
        return "pending author check dropped: no intake label"
    by_author = opened and (pending.get("author") or not pending.get("editors"))
    trusted, reason = issue_author_trusted(repo, data) if by_author else (False, "")
    # "editors" on an opened entry: who added the intake label
    if trusted is not True and pending.get("editors"):
        unread_author = trusted is reads.COULD_NOT_READ
        answers = []
        for editor in pending["editors"]:
            answers.append(is_repo_maintainer(repo, editor))
            if answers[-1] is True:
                break
        unread = any(a is reads.COULD_NOT_READ for a in answers)
        trusted = True if answers[-1] is True else reads.COULD_NOT_READ if unread or unread_author else False
        reason = f"write access of editor {', '.join(pending['editors'])}"
    if trusted is reads.COULD_NOT_READ:
        retry.failed(item, f"the {reason} could not be read" if not opened else reason)
        return "pending author check: it could not be read"
    if trusted is False:
        retry.done(item)
        outcome = f"not {'triaged' if opened else 're-triaged'}, " + (reason if opened else f"no {reason}")
        log(f"poll: pending author check -- {repo}#{number} {outcome}")
        return outcome
    title, body, branch = data.get("title") or "", data.get("body") or "", info.get("default_branch") or ""
    try:
        if opened:
            outcome = _intake_triage(repo, number, title, body, branch, "pending author check", labels)
        else:
            outcome = retriage_parked_issue(repo, number, title, body, branch, "pending author check")
    except pool.AgentDeferred:
        raise
    except Exception as e:  # noqa: BLE001 -- counted, so it cannot run for ever
        retry.failed(item, f"its triage after the author check raised {type(e).__name__}")
        log(f"poll: pending author check -- {repo}#{number} triage failed: {e!r}")
        return "pending author check: triage failed"
    retry.done(item)
    return f"author checked; triage: {outcome}"


def retriage_parked_issue(
    repo_full_name: str, issue_number: int, issue_title: str, issue_body: str, default_branch: str,
    context: str,
) -> str | None:
    if not intake.require(repo_full_name, issue_number):
        log(f"poll: {context} -- issue #{issue_number} does not carry the intake label, not re-triaged")
        return None
    if usage_limit.is_decision_issue(repo_full_name, issue_title):
        resolved = _resolved_choice(Item(repo_full_name, issue_number))
        if resolved is reads.COULD_NOT_READ:  # not "no option chosen": the owner's answer may be there
            pool.defer(f"{repo_full_name}#{issue_number}: the owner's reply could not be read", pool.RecordUnread)
        if resolved is None:
            outcome = "the usage-limit decision is the owner's: no option chosen yet, not triaged"
        else:
            ok = usage_limit.close_answered(issue_number, resolved[0].name)
            outcome = f"usage-limit decision answered '{resolved[0].name}': {'closed' if ok else 'close FAILED'}"
        log(f"poll: {context} -- #{issue_number}: {outcome}")
        return outcome
    try:
        blockers = waiting.open_waits(Item(repo_full_name, issue_number))
    except Exception:  # noqa: BLE001
        blockers = reads.COULD_NOT_READ
    if blockers is reads.COULD_NOT_READ:  # not "nothing open": triage would re-run over a held item
        pool.defer(f"{repo_full_name}#{issue_number}: its record could not be read, so its waits are unknown",
                   pool.RecordUnread)
    if blockers:
        log(f"poll: {context} -- #{issue_number} waiting on {', '.join(blockers)}, not dispatching triage")
        return None
    log(f"poll: {context} -- owner activity on needs-human issue #{issue_number}, re-dispatching triage")
    outcome = check_ready_for_triage(repo_full_name, issue_number, issue_title, issue_body, default_branch)
    log(f"poll: {context} -- triage: {outcome}")
    return outcome


def handle_issue_comment_message(secret: str, body: str, attributes: dict) -> str | None:
    """`issue_comment.created` from a human owner/maintainer: verified and filtered here, then handed
    to owner_reply(), the one handler, which routes by the item's state. Anything authored by the
    fleet bot is ignored (no self-trigger loops).
    """
    event_type = attributes.get("x-github-event", {}).get("StringValue")
    signature = attributes.get("x-hub-signature-256", {}).get("StringValue")
    delivery_id = attributes.get("x-github-delivery", {}).get("StringValue", "unknown")
    context = f"delivery {delivery_id}"

    if not verify(secret, body.encode(), signature):
        log(f"poll: {context} -- signature verification FAILED, discarding")
        return None
    if event_type != "issue_comment":
        log(f"poll: {context} -- event type '{event_type}' not handled, ignoring")
        return None
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as e:
        log(f"poll: {context} -- body is not valid JSON: {e}")
        return None
    if payload.get("action") != "created":
        log(f"poll: {context} -- issue_comment action '{payload.get('action')}' not handled, ignoring")
        return None

    issue = payload.get("issue") or {}
    repository = payload.get("repository") or {}
    comment = payload.get("comment") or {}
    repo_full_name = repository.get("full_name")
    default_branch = repository.get("default_branch")
    number = issue.get("number")
    if not all([repo_full_name, number]):
        log(f"poll: {context} -- payload missing repo/issue number, cannot act")
        return None
    if repo_full_name not in load_enabled_repos():
        log(f"poll: {context} -- repo '{repo_full_name}' is not in enabled-repos.txt, refusing")
        return None

    user = comment.get("user") or {}
    if _is_bot_actor(repo_full_name, user.get("login"), user.get("type")):
        log(f"poll: {context} -- comment by the fleet bot/non-human, ignoring")
        return None
    if comment.get("author_association") not in OWNER_ASSOCIATIONS:
        log(f"poll: {context} -- commenter is not an owner/maintainer, ignoring")
        return None

    kind = "pr" if "pull_request" in issue else "issue"
    return owner_reply(
        Item(repo_full_name, number, kind), comment,
        issue={"title": issue.get("title"), "body": issue.get("body"), "default_branch": default_branch,
               "state": issue.get("state"),  # _issue_closed()'s fallback when its live read fails
               "labels": {l.get("name") for l in issue.get("labels") or []}},
        context=context,
    )


def _recheck_waiting(item: Item) -> str:
    try:
        return waiting.recheck(item)
    except Exception as e:  # noqa: BLE001 -- an unreadable item must not fail the handler
        return f"re-check failed: {e!r}"


def _owner_reply_labels(item: Item, payload_labels) -> set[str]:
    """The item's current labels, read live; the delivery's labels when the read fails. With no delivery labels to
    fall back on (payload_labels is None) a failed live read defers: an empty set would read as "no state"."""
    try:
        if item.kind == "pr":
            from consumer.decide import current_labels
            live = current_labels(item.repo, item.number)
        else:
            live = current_issue_labels(item.repo, item.number)
    except Exception:  # noqa: BLE001
        live = None
    if live is None and payload_labels is None:
        pool.defer(f"{item.repo}#{item.number}: its labels could not be read, and the delivery carries none",
                   pool.RecordUnread)
    return set(live) if live is not None else set(payload_labels or ())


def _issue_closed(item: Item, issue: dict) -> bool:
    """True if the issue is closed: read live, else the delivery's own state. A failed live read with no delivery
    state defers: an empty state would read as "open"."""
    try:
        view = current_issue_view(item.repo, item.number)
    except Exception:  # noqa: BLE001
        view = None
    if view is not None:
        return view[0]
    if not issue.get("state"):
        pool.defer(f"{item.repo}#{item.number}: whether it is closed could not be read", pool.RecordUnread)
    return str(issue.get("state") or "").lower() == "closed"


def owner_reply(item: Item, comment: dict, issue: dict | None = None, context: str = "owner reply") -> str | None:
    """The one handler for an owner/maintainer comment (the author and association are already checked),
    routed by the item's current state:

    * `needs-human` issue (a DECISION): an epic's validation or plan decision goes to its epic step (a bare
      affirmation approves the plan); any other decision proposal is resolved by a chosen option (or a bare
      affirmation, through the epic matcher, taking the recommended option), and a reply that resolves
      nothing re-dispatches the step that parked it (triage), which reads owner_input();
    * a `needs-human` PR, or one with no state: re-prosecuted;
    * a `waiting` issue whose closer waits on its pending items: the closure check re-runs (it reads owner_input());
    * any other `waiting` item: its conditions are re-checked;
    * a closed issue: nothing is done beyond the progress record below;
    * any other state: nothing is done -- the comment is itself the progress the loop budget counts
      (budget.latest_progress() reads owner comments), so it is recorded by existing.

    No debounce: path 2's lease and the loop budget already stop duplicate runs."""
    number = item.number
    if item.kind == "issue" and not intake.require(item.repo, number):
        log(f"poll: {context} -- owner comment on #{number}: no intake label, ignoring")
        return None
    if item.kind == "pr" and not intake.require_pr(item.repo, number):
        log(f"poll: {context} -- owner comment on PR #{number}: not a PR the fleet handles, ignoring")
        return None
    issue = issue or {}
    from consumer import held_list  # lazy: held_list reaches back into this module

    if item.kind == "issue" and held_list.is_held_list(item.repo, issue.get("title")):
        return held_list.reply(item.repo, number, comment, context)
    comment_body = comment.get("body") or ""
    labels = _owner_reply_labels(item, issue.get("labels"))

    if item.kind == "pr":
        if STATE_WAITING in labels:
            outcome = _recheck_waiting(item)
            log(f"poll: {context} -- owner comment on waiting PR #{number}: {outcome}")
            return outcome
        try:
            pr = fetch_pr(item.repo, number)
        except RuntimeError:  # no token for the repo
            pr = None
        if pr is None:  # not "nothing to do": the owner's comment would never be answered
            pool.defer(f"{item.repo}#{number}: the PR could not be read, so the owner's comment is not acted on",
                       pool.RecordUnread)
        if pr.get("state", "OPEN") != "OPEN":
            log(f"poll: {context} -- PR #{number} is not open, owner comment recorded as progress")
            return None
        if _is_fork_pr(pr):
            log(f"poll: {context} -- owner comment on {item.repo}#{number}: not re-prosecuting, "
                "the PR is from a fork and the fleet ignores fork PRs")
            return None
        # At needs-human, or with no state at all (nothing else would move it): the owner's reply re-prosecutes it.
        log(f"poll: {context} -- owner comment on {'needs-human' if STATE_NEEDS_HUMAN in labels else 'stateless'} PR "
            f"#{number}, re-prosecuting")
        return dispatch_pr(
            item.repo, number, pr["headRefOid"], pr.get("headRefName"),
            pr["title"], pr.get("body"), pr.get("baseRefName"), context=context,
            force_prosecute=True,
        )

    if _issue_closed(item, issue):
        log(f"poll: {context} -- issue #{number} is closed, owner comment recorded as progress")
        return None

    # Before the state labels: a held finding may have none. A fleet fault (handled below) is never a finding.
    if (item.repo == capability_gap.FLEET_REPO or capability_gap.is_held_finding(item.repo, issue.get("body"))) \
            and not is_fleet_capability_issue(item.repo, issue.get("title"), issue.get("body")):
        from consumer.escalate import _view

        live = _view(item, "title,body")  # live: the delivery's body may predate an approval or an appended finding
        if not live.get("title"):  # cannot tell whether it is held
            pool.defer(f"{item.repo}#{number}: the issue could not be read", pool.RecordUnread)
        if capability_gap.is_held_finding(item.repo, live.get("body")):
            return _approve_finding(item, comment, live, issue, context)
        # A redelivery after an approval carries the held body: the live one is what triage must read.
        issue = {**issue, "title": live["title"], "body": live.get("body") or ""}

    if STATE_EPIC in labels and labels & {STATE_NEEDS_HUMAN, STATE_WAITING}:
        # A stalled-decision answer is carried out before anything epic-specific.
        stalled = _stalled_choice(item, context)
        if stalled is not None:
            return stalled

    if STATE_WAITING in labels \
            and (waiting.as_unknown(waiting.find_record(item)[1]) or {}).get("reason") == waiting.CLOSER_PENDING_REASON:
        row = _issue_row(item, issue)
        if row is None:  # the delivery had no title/default branch and the live read failed: not "nothing to run"
            pool.defer(f"{item.repo}#{number}: its title or default branch could not be read, so the closure check "
                       "is not re-run", pool.RecordUnread)
        # The closure check reads owner_input(), so this reply is part of its brief.
        if STATE_EPIC in labels and has_milestones(item.repo, number):
            return _owner_comment_epic_closure(item, context)
        outcome = check_issue_closure(item.repo, number, row["title"], row["body"], row["default_branch"],
                                      trigger=run_item.OWNER_COMMENT)
        log(f"poll: {context} -- owner comment on issue #{number} waiting for its closer: closure check: {outcome}")
        return outcome

    unacted = waiting.unacted_answer(item) if STATE_WAITING in labels else None
    if unacted is reads.COULD_NOT_READ:  # not "no answer": the item would be re-checked over it
        pool.defer(f"{item.repo}#{number}: its owner answers could not be read", pool.RecordUnread)
    if STATE_WAITING in labels and unacted is None:
        outcome = _recheck_waiting(item)
        log(f"poll: {context} -- owner comment on waiting issue #{number}: {outcome}")
        return outcome

    if not labels & {STATE_NEEDS_HUMAN, STATE_WAITING}:
        log(f"poll: {context} -- issue #{number} is not needs-human, owner comment recorded as progress")
        return None

    named = None if STATE_EPIC in labels else _issue_row(item, issue)  # None: deferred below, nothing runs
    if named is not None and is_fleet_capability_issue(item.repo, named["title"], named["body"]):
        log(f"poll: {context} -- issue #{number} is a held fleet fault, owner comment recorded as progress")
        return None

    if STATE_EPIC in labels and STATE_NEEDS_HUMAN in labels and has_milestones(item.repo, number):
        # A needs-human epic whose milestones exist: the comment is progress, and the closer checks the epic's own
        # criteria again (it reads owner_input()). Never re-planned: its milestones are already filed.
        _, rec = waiting.find_record(item)
        rec = waiting.as_unknown(rec)
        # A wait on a no-verdict gap is not a milestone: the comment is a changed input, so it does not hold the closer.
        targets = [t for t in (rec or {}).get("targets", []) if t not in no_verdict.gap_targets(rec)]
        if not targets or any(not waiting.is_met(t, item.repo) for t in targets):
            outcome = _recheck_waiting(item)
            log(f"poll: {context} -- owner comment on epic #{number}: milestones open, waits re-checked: {outcome}")
            return outcome
        return _owner_comment_epic_closure(item, context)
    epic_phase = epic_decision_phase(item.repo, number) if STATE_EPIC in labels else None
    if epic_phase == PHASE_PLAN:
        if is_epic_acceptance(comment_body):
            log(f"poll: {context} -- owner approved epic #{number} by comment")
            outcome = process_plan_approval(item.repo, number)
            log(f"poll: {context} -- epic approval: {outcome}")
            return outcome
        log(f"poll: {context} -- owner amendment on epic #{number}, re-dispatching planner")
        outcome = dispatch_planner(
            item.repo, number, issue.get("title") or "", issue.get("body") or "", issue.get("default_branch"),
            amendment=comment_body,
        )
        log(f"poll: {context} -- planner: {outcome}")
        return outcome

    row = _issue_row(item, issue)
    if row is None:  # the delivery had no title/default branch and the live read failed: not "nothing to act on"
        pool.defer(f"{item.repo}#{number}: its title or default branch could not be read, so the owner's comment "
                   "is not acted on", pool.RecordUnread)
    stalled = _stalled_choice(item, context)
    if stalled is not None:
        return stalled
    # Read first: the answer supersedes the recorded waits, and waits cleared over a reply that could not be read
    # would be lost with the answer still unacted on.
    resolved = _resolved_choice(item)
    if resolved is reads.COULD_NOT_READ:
        pool.defer(f"{item.repo}#{number}: the owner's reply could not be read, so its waits are not cleared",
                   pool.RecordUnread)
    discarded = None  # the PRs the chosen option discards, read before anything is cleared or recorded
    if resolved and option_action(resolved[0].body) is None:
        from consumer.discard_pr import discarded_pr_numbers
        discarded = discarded_pr_numbers(item.repo, number, row["title"], row["body"],
                                         resolved[0].body, resolved[0].name, resolved[1])
        if discarded is reads.COULD_NOT_READ:  # not "none to close": the discarded PR would be waited on again
            pool.defer(f"{item.repo}#{number}: its open PRs could not be read, so the owner's choice is not acted on",
                       pool.RecordUnread)
    try:
        before_id, before = waiting.find_record(item)
        before = waiting.as_unknown(before)
    except Exception:  # noqa: BLE001 -- unreadable: nothing to put back
        before_id, before = None, None
    if before_id is waiting.COULD_NOT_READ:  # waits cleared without this read could not be put back
        log(f"poll: {context} -- the fleet record of #{number} could not be read: its waits are not cleared")
    else:
        _supersede_waits(item, context)
    chosen = resolved[0].name if resolved else None
    if chosen:
        log(f"poll: {context} -- owner resolved the decision on #{number} with option '{chosen}'")
        action = option_action(resolved[0].body)
        try:
            if action is None:
                waiting.record_choice(item, chosen, resolved[1])
                from consumer.discard_pr import close_discarded_prs
                closed = close_discarded_prs(item.repo, number, row["title"], row["body"],
                                             resolved[0].body, chosen, resolved[1], numbers=discarded)
                if closed:
                    log(f"poll: {context} -- closed discarded PR(s) {closed} per the owner's decision")
            else:
                ok = waiting.wait_on_option_action(item, action, chosen, resolved[1])
                log(f"poll: {context} -- option '{chosen}' is outside the fleet ({action.note}); "
                    f"waiting on its result, no agent re-dispatched (ok: {ok})")
                if ok:
                    return f"waiting on owner action: {action.note}"
        except pool.AgentDeferred:
            raise
        except Exception as e:  # noqa: BLE001 -- recording must not lose the owner's answer
            log(f"poll: {context} -- could not record the choice on #{number}: {e!r}")
    try:
        return retriage_parked_issue(
            item.repo, number, row["title"], row["body"], row["default_branch"], context
        )
    except pool.UsageLimited:  # triage never ran: the waits the answer superseded stand until it does
        waiting.restore_waits(item, before)
        raise


def _approve_finding(item: Item, comment: dict, live: dict, issue: dict, context: str) -> str | None:
    """A comment on a held unrelated finding (`live` is its title and body). Only an owner's approval releases it: the
    held line is rewritten and the issue goes to triage. Anything else (a question, a rejection) leaves it held."""
    number = item.number
    if not (is_owner_comment(comment, fleet_bot_login(item.repo))
            and owner_answer.states_approval(comment.get("body") or "")):
        log(f"poll: {context} -- issue #{number} is a held finding and this is no owner's approval, left held")
        return None
    return release_finding(item, live, issue.get("default_branch"), context)


def release_finding(item: Item, live: dict, default_branch: str | None, context: str, note: str = "") -> str | None:
    """The one release of an approved finding, for an approval on the issue and on the held list: rewrites the held
    line (adding `note`), then runs triage."""
    number = item.number
    body = capability_gap.approved_body(live["body"])
    if note:
        body = f"{body.rstrip()}\n\n{note}"
    branch = default_branch or _default_branch(item.repo)
    wrote = branch and subprocess.run(
        ["gh", "api", "-X", "PATCH", f"repos/{item.repo}/issues/{number}", "-f", f"body={body}"],
        env=env_for(item.repo), capture_output=True, text=True,
    ).returncode == 0
    if not wrote:  # still held: the approval is redelivered
        pool.defer(f"{item.repo}#{number}: the owner's approval could not be recorded", pool.RecordUnread)
    log(f"poll: {context} -- owner approved the finding #{number}, dispatching triage")
    return retriage_parked_issue(item.repo, number, live["title"], body, branch, context)


def _owner_comment_epic_closure(item: Item, context: str) -> str:
    """The closer an owner comment on an epic runs, counted like the completion check's. When it did not run to an end
    nothing else may bring it back (no re-check runs a `needs-human` epic), so the comment stays queued."""
    outcome = run_counted_epic_closure(item.repo, item.number, trigger=run_item.OWNER_COMMENT)
    log(f"poll: {context} -- owner comment on epic #{item.number}: closure check: {outcome}")
    if outcome == CLOSURE_USAGE_LIMITED:
        pool.defer(outcome, pool.UsageLimited)
    if outcome in (CLOSURE_UNREAD, CLOSURE_INPUTS_UNREAD, CLOSURE_NOT_READ):
        pool.defer(outcome, pool.RecordUnread)
    if outcome != CLOSURE_RUNNING and not closure_ran(outcome):
        pool.defer(outcome)
    return outcome


def _stalled_choice(item: Item, context: str) -> str | None:
    """The owner answered a Stalled escalation (consumer/stall.py) with `Keep waiting 48h` or `Close as not
    needed`: carried out here, before the answer supersedes the recorded waits. `Re-run` (and anything else)
    returns None and takes the ordinary re-dispatch. Raises only the deferral (pool.RecordUnread) of a reply that
    could not be read: not "no choice", which would take the re-dispatch over an answer."""
    try:
        from consumer import stall

        if not stall.escalated(waiting.as_unknown(waiting.find_record(item)[1])):
            return None
        resolved = _resolved_choice(item)
        if resolved is reads.COULD_NOT_READ:
            pool.defer(f"{item.repo}#{item.number}: the owner's reply could not be read", pool.RecordUnread)
        chosen = resolved[0].name if resolved else None
        if chosen == stall.KEEP_OPTION:
            ok = stall.keep_waiting(item)
            log(f"poll: {context} -- stalled #{item.number}: kept waiting 48h (ok: {ok})")
            return "kept waiting 48h" if ok else None
        if chosen == stall.CLOSE_OPTION:
            ok = stall.close_not_needed(item)
            log(f"poll: {context} -- stalled #{item.number}: closed as not needed (ok: {ok})")
            return "closed as not needed" if ok else None
    except pool.AgentDeferred:
        raise
    except Exception as e:  # noqa: BLE001
        log(f"poll: {context} -- stalled-choice handling failed on #{item.number}: {e!r}")
    return None


def _supersede_waits(item: Item, context: str) -> None:
    """An owner's answer supersedes the item's recorded waits: they are cleared before the re-dispatch."""
    try:
        if not waiting.clear_waits(item):
            log(f"poll: {context} -- could not clear the recorded waits on #{item.number}")
    except Exception as e:  # noqa: BLE001 -- clearing must not lose the owner's answer
        log(f"poll: {context} -- could not clear the recorded waits on #{item.number}: {e!r}")


def _resolved_choice(item: Item):
    """(option, decision) the owner's newest reply selects (a bare affirmation takes the
    recommended one), or None when the replies that could be read choose none. The re-dispatched step applies it:
    triage reads the resolved decision. COULD_NOT_READ when the comments could not be read: never "no choice"."""
    try:
        from consumer.decision_reply import resolve_decision
        from consumer.owner_comments import fetch_raw_comments

        comments = fetch_raw_comments(item.repo, item.number)
        if comments is None:
            return reads.COULD_NOT_READ
        resolved = resolve_decision(comments, fleet_bot_login(item.repo))
    except Exception:  # noqa: BLE001
        return reads.COULD_NOT_READ
    return resolved


def _issue_row(item: Item, issue: dict) -> dict | None:
    """{title, body, default_branch} from the delivery, else read live; None if unavailable."""
    title, body, branch = issue.get("title"), issue.get("body"), issue.get("default_branch")
    if not title:
        from consumer.escalate import _view

        data = _view(item, "title,body")
        title, body = data.get("title"), data.get("body")
    if not branch:
        branch = _default_branch(item.repo)
    if not title or not branch:
        return None
    return {"title": title, "body": body or "", "default_branch": branch}


def handle_workflow_run_message(secret: str, body: str, attributes: dict) -> str | None:
    """Verifies and filters one `workflow_run` webhook delivery, then hands a completed,
    failed run to watch_deploy_failure(), which owns the deploy-workflow-name and
    tracked-branch checks itself (never duplicated here). Same shape as
    handle_issue_message().
    """
    event_type = attributes.get("x-github-event", {}).get("StringValue")
    signature = attributes.get("x-hub-signature-256", {}).get("StringValue")
    delivery_id = attributes.get("x-github-delivery", {}).get("StringValue", "unknown")

    if not verify(secret, body.encode(), signature):
        log(f"poll: delivery {delivery_id} -- signature verification FAILED, discarding")
        return None

    if event_type != "workflow_run":
        log(f"poll: delivery {delivery_id} -- event type '{event_type}' not handled, ignoring")
        return None

    try:
        payload = json.loads(body)
    except json.JSONDecodeError as e:
        log(f"poll: delivery {delivery_id} -- body is not valid JSON: {e}")
        return None

    action = payload.get("action")
    if action not in WORKFLOW_RUN_HANDLED_ACTIONS:
        log(f"poll: delivery {delivery_id} -- workflow_run action '{action}' not handled, ignoring")
        return None

    workflow_run = payload.get("workflow_run") or {}
    conclusion = workflow_run.get("conclusion")
    if conclusion not in ("failure", "success"):
        log(f"poll: delivery {delivery_id} -- workflow_run conclusion '{conclusion}' is not a failure or success, ignoring")
        return None

    repository = payload.get("repository") or {}
    repo_full_name = repository.get("full_name")
    default_branch = repository.get("default_branch")
    workflow_name = workflow_run.get("name")
    head_branch = workflow_run.get("head_branch")
    run_url = workflow_run.get("html_url")
    run_id = workflow_run.get("id")

    if not all([repo_full_name, default_branch, workflow_name, head_branch, run_url, run_id]):
        log(f"poll: delivery {delivery_id} -- payload missing repo/workflow run fields, cannot act")
        return None

    if repo_full_name not in load_enabled_repos():
        log(f"poll: delivery {delivery_id} -- repo '{repo_full_name}' is not in enabled-repos.txt, refusing")
        return None

    if conclusion == "failure" and not intake.require_commit(repo_full_name, workflow_run.get("head_sha")):
        log(f"poll: delivery {delivery_id} -- the failed run's commit is from no pull request the fleet handles, "
            "ignoring")
        return None

    if is_ci_workflow(workflow_name):
        watch = clear_ci_failures_on_success if conclusion == "success" else watch_ci_failure
    else:
        watch = clear_deploy_failures_on_success if conclusion == "success" else watch_deploy_failure
    outcome = watch(repo_full_name, workflow_name, run_id, run_url, head_branch, default_branch)
    log(f"poll: delivery {delivery_id} -- deploy watch: {outcome}")
    return outcome


def fetch_pr(repo_full_name: str, pr_number: int) -> dict | None:
    """Current title/body/head/base/labels of one PR, or None if it can't be read. The
    check_suite payload carries only number/head/base, not the title, body or labels."""
    result = subprocess.run(
        [
            "gh", "pr", "view", str(pr_number), "--repo", repo_full_name,
            "--json", "title,body,headRefOid,headRefName,baseRefName,labels,author,state,mergeable,mergeStateStatus,isCrossRepository",
        ],
        env=env_for(repo_full_name),
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return None
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return None


def handle_check_suite_message(secret: str, body: str, attributes: dict) -> list[str | None] | None:
    """Verifies and filters one `check_suite` webhook delivery. On a `completed` action,
    re-dispatches (via dispatch_pr()) every PR `waiting` on event(check_suite, <the suite's head
    sha>) in its fleet record, and a PR at that head the CodeQL gate could not judge, once it can.
    Returns one outcome line per PR re-checked, or None if the
    delivery was filtered out before any PR was considered.
    """
    event_type = attributes.get("x-github-event", {}).get("StringValue")
    signature = attributes.get("x-hub-signature-256", {}).get("StringValue")
    delivery_id = attributes.get("x-github-delivery", {}).get("StringValue", "unknown")

    if not verify(secret, body.encode(), signature):
        log(f"poll: delivery {delivery_id} -- signature verification FAILED, discarding")
        return None

    if event_type != "check_suite":
        log(f"poll: delivery {delivery_id} -- event type '{event_type}' not handled, ignoring")
        return None

    try:
        payload = json.loads(body)
    except json.JSONDecodeError as e:
        log(f"poll: delivery {delivery_id} -- body is not valid JSON: {e}")
        return None

    action = payload.get("action")
    if action != "completed":
        log(f"poll: delivery {delivery_id} -- check_suite action '{action}' not handled, ignoring")
        return None

    repo_full_name = (payload.get("repository") or {}).get("full_name")
    if not repo_full_name:
        log(f"poll: delivery {delivery_id} -- payload missing repo, cannot act")
        return None

    if repo_full_name not in load_enabled_repos():
        log(f"poll: delivery {delivery_id} -- repo '{repo_full_name}' is not in enabled-repos.txt, refusing")
        return None

    # Only a PR `waiting` on exactly this head sha's check suite is re-dispatched (through
    # dispatch_pr(), by waiting.recheck_check_suite()); a payload for any other sha is nobody's wait.
    head_sha = (payload.get("check_suite") or {}).get("head_sha")
    results: list[str | None] = []
    outcomes = waiting.recheck_check_suite(repo_full_name, head_sha, context=f"delivery {delivery_id}") if head_sha else []
    dispatched = bool(outcomes)
    results.extend(outcomes)
    log(f"poll: delivery {delivery_id} -- check_suite at {head_sha}: re-checked waiting PRs: {outcomes or 'none'}")

    # A late-completing check on an already-merged commit. Deliberately resolved by head
    # SHA, NOT via check_suite.pull_requests[]: GitHub empties that once the head branch is
    # deleted, and every fleet merge uses --delete-branch.
    if not dispatched and head_sha:
        merged = find_merged_pr_by_sha(repo_full_name, head_sha)
        if merged is not None:
            outcome = check_merged_pr(
                repo_full_name, merged["number"], head_sha, merged.get("baseRefName"),
                context=f"delivery {delivery_id}",
            )
            log(f"poll: delivery {delivery_id} -- merged-pr check: {outcome}")
    return results


def handle_push_message(secret: str, body: str, attributes: dict) -> list[str | None] | None:
    """A push to a repo's default branch can turn any open PR CONFLICTING, so re-check
    every open PR of that repo (rebase_if_conflicting(), hold label irrelevant)."""
    signature = attributes.get("x-hub-signature-256", {}).get("StringValue")
    delivery_id = attributes.get("x-github-delivery", {}).get("StringValue", "unknown")
    if not verify(secret, body.encode(), signature):
        log(f"poll: delivery {delivery_id} -- signature verification FAILED, discarding")
        return None
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as e:
        log(f"poll: delivery {delivery_id} -- body is not valid JSON: {e}")
        return None
    repo = (payload.get("repository") or {}).get("full_name")
    default_branch = (payload.get("repository") or {}).get("default_branch")
    if (not repo or not default_branch or payload.get("deleted") is True
            or payload.get("ref") != f"refs/heads/{default_branch}"):
        log(f"poll: delivery {delivery_id} -- push is not to a default branch, ignoring")
        return None
    if repo not in load_enabled_repos():
        log(f"poll: delivery {delivery_id} -- repo '{repo}' is not in enabled-repos.txt, refusing")
        return None
    result = subprocess.run(
        ["gh", "pr", "list", "--repo", repo, "--state", "open", "--json", "number", "--jq", "[.[].number]"],
        env=env_for(repo), capture_output=True, text=True,
    )
    if result.returncode != 0:  # not "no open PRs": a conflict this push caused would never be rebased
        pool.defer(f"delivery {delivery_id}: the open PRs of {repo} could not be listed", pool.RecordUnread)
    try:
        numbers = json.loads(result.stdout)
    except json.JSONDecodeError:
        pool.defer(f"delivery {delivery_id}: the open PR list of {repo} could not be parsed", pool.RecordUnread)
    results, deferred = [], []
    for n in numbers:
        outcome, unread = pool.skip_unread(functools.partial(
            rebase_if_conflicting, repo, n, None, None, None, context=f"delivery {delivery_id}"))
        if unread is None:
            results.append(outcome)
        else:
            deferred.append(str(unread))
    from consumer import merge_order

    ordered = merge_order.advance(repo, context=f"delivery {delivery_id}", defer_unread=True)
    log(f"poll: delivery {delivery_id} -- push to {default_branch}: re-checked {len(numbers)} open PRs of {repo}; "
        f"merge order: {ordered}")
    if deferred:  # the others were re-checked; the delivery is still redelivered for these
        pool.defer(f"delivery {delivery_id}: {'; '.join(deferred)}", pool.RecordUnread)
    return results


def record_delivery(body: str, event_type: str | None) -> None:
    """Records the last-received time per (repo, event type) for R2's event_received(). Never raises."""
    try:
        repo = (json.loads(body).get("repository") or {}).get("full_name")
        event_state.record_event(repo, event_type)
    except Exception as e:  # noqa: BLE001
        log(f"poll: could not record delivery: {e}")


def route_message(secret: str, body: str, attributes: dict) -> str | None:
    """Picks handle_message() (pull_request) or handle_issue_message() (issues) by the
    delivery's own event-type header -- the one place this process branches on it, so
    the queue can carry both event types without either handler needing to know the
    other exists.
    """
    event_type = attributes.get("x-github-event", {}).get("StringValue")
    record_delivery(body, event_type)
    if event_type == "issues":
        return handle_issue_message(secret, body, attributes)
    if event_type == "issue_comment":
        return handle_issue_comment_message(secret, body, attributes)
    if event_type == "check_suite":
        return handle_check_suite_message(secret, body, attributes)
    if event_type == "workflow_run":
        return handle_workflow_run_message(secret, body, attributes)
    if event_type == "push":
        return handle_push_message(secret, body, attributes)
    return handle_message(secret, body, attributes)


DEPLOYED_SHA = "unknown"
HEARTBEAT_PATH = os.environ.get("FLEET_HEARTBEAT_PATH", str(config.get().heartbeat_path))


def touch_heartbeat() -> None:
    """Records that this process is alive and actually reaching the message loop --
    read by fleet-dashboard's collector as a liveness signal (file mtime), replacing
    v1's PAUSED/RAMP_HALTED marker files, which nothing in this pipeline ever writes.
    Best-effort: a failure here must never interrupt message processing.
    """
    try:
        with open(HEARTBEAT_PATH, "w") as fh:
            fh.write(datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") + f"\n{DEPLOYED_SHA}\n")
    except OSError:
        pass


def max_concurrency() -> int:
    try:
        return max(1, int(os.environ.get("FLEET_MAX_CONCURRENCY", "5")))
    except ValueError:
        return 5


def visibility_extend_interval() -> float:
    try:
        return max(0.01, float(os.environ.get("FLEET_VISIBILITY_EXTEND_SECONDS", "300")))
    except ValueError:
        return 300.0


def _extend_visibility(source, message: dict, stop: threading.Event) -> None:
    """Pushes the message's visibility out every interval until `stop` is set, so a handler
    that outlives the VisibilityTimeout is never redelivered while still running."""
    while not stop.wait(visibility_extend_interval()):
        try:
            source.extend(message)
        except Exception as e:
            log(f"poll: failed to extend visibility for {message.get('MessageId')}: {e}")


def _process_message(sqs, queue_url: str, secret: str, message: dict) -> None:
    """_handle() for one SQS message."""
    _handle(event_source.SqsSource(sqs, queue_url, secret), message)


# A failed read (pool.RecordUnread) is redelivered after the source's visibility timeout (20 minutes) like any other
# deferral. From this delivery on it is hidden for UNREAD_DELAY_SECONDS instead, so a read that keeps failing is
# tried a few times an hour at first and then twice a day until the queue's retention ends it, not about 290 times
# (each of which may start a paid agent run first). The event is never dropped for it.
DELIVERIES_BEFORE_DELAY = 3
UNREAD_DELAY_SECONDS = 12 * 3600  # SQS's ceiling, counted from receipt: SqsSource.delay asks for what is left


def _delay_unread(source, message: dict, reason: str) -> bool:
    """True when the message was hidden for longer."""
    n = event_source.receive_count(message)
    try:
        source.delay(message, UNREAD_DELAY_SECONDS)
    except Exception as e:  # noqa: BLE001 -- redelivered after the normal visibility timeout instead
        log(f"poll: message {message.get('MessageId')} delivered {n} times ({reason}): could not be delayed ({e!r})")
        return False
    log(f"poll: message {message.get('MessageId')} delivered {n} times ({reason}): next delivery within "
        f"{UNREAD_DELAY_SECONDS // 3600} hours")
    return True


def _recovery_step(message: dict) -> str:
    """What the operator does to run a dropped event again. Never "redeliver it from GitHub": the delivery-log source
    ignores a redelivery of one it has handled."""
    event = message.get("MessageAttributes", {}).get("x-github-event", {}).get("StringValue")
    restart = "restart the poller: its startup pass re-checks waiting items, `ready` issues and PRs with no state"
    try:
        payload = json.loads(message["Body"])
        action = payload.get("action")
        number = (payload.get("issue") or {}).get("number")
        ref = f"{payload['repository']['full_name']}#{number}"
        label = (payload.get("label") or {}).get("name")
    except (KeyError, TypeError, ValueError, AttributeError):
        return restart
    if event == "issues" and action == "labeled":
        return f"remove the `{label}` label from {ref} and add it again"
    if event == "issues" and action == "edited":
        return f"edit the body of {ref} again"
    if event == "issues" and action == "opened":
        return f"add the `{STATE_READY}` label to {ref}"
    if event == "issue_comment":
        return f"post the comment on {ref} again"
    if event in ("check_suite", "workflow_run"):
        return "re-run the failed or completed checks or workflow run in GitHub Actions"
    return restart


def _handle(source, message: dict) -> None:
    """Per-message isolation: one message's exception never affects any other."""
    pool.clear_deferred()
    stop = threading.Event()
    extender = threading.Thread(target=_extend_visibility, args=(source, message, stop), daemon=True)
    extender.start()
    try:
        usage_limit.defer_for_github()  # a GitHub rate-limit pause: every gh call would fail, so it waits unread
        route_message(source.secret, message["Body"], message.get("MessageAttributes", {}))
    except missing_tool.ToolMissing as e:  # reported on its item already (missing_tool.stop()); kept below
        log(f"poll: message {message.get('MessageId')} kept: {e}")
    except Exception as e:
        log(f"poll: unhandled error processing message {message.get('MessageId')}: {e}")
        if not pool.deferred_on_this_thread():  # it is deleted below
            log(f"poll: message {message.get('MessageId')} is dropped; to recover: {_recovery_step(message)}")
    stop.set()
    if pool.deferred_on_this_thread():
        # An agent could not start (a self-deploy drain, or no disk headroom): neither delete the message nor
        # extend it further, so the source redelivers it (the drain releases it at once, for the restarted poller).
        # A failed read (RecordUnread) delivered DELIVERIES_BEFORE_DELAY times or more is hidden for longer (_delay_unread).
        kind, reason = pool.deferral() or (pool.AgentDeferred, "")
        delayed = (issubclass(kind, pool.RecordUnread)
                   and event_source.receive_count(message) >= DELIVERIES_BEFORE_DELAY
                   and _delay_unread(source, message, reason))
        d = get_dispatcher()
        if d is not None and not delayed:  # kept, a drain or a usage-limit resume would release it at once
            d.keep_deferred(source, message)
        pool.clear_deferred()
        return
    # Always delete, even on error: a poison message that always raises
    # would otherwise redeliver forever once its visibility timeout expires.
    # A dead-letter queue is the real fix for that and isn't built yet for
    # this milestone -- errors reaching here are logged with a recovery step, not retried
    # (a failed intake is caught before this and retried, _retried_intake()).
    try:
        source.delete(message)
    except Exception as e:
        log(f"poll: failed to delete message {message.get('MessageId')}: {e}")


def _startup_waiting_job() -> None:
    """Poller startup: re-check every open `waiting` issue once so an event missed while down cannot strand an item."""
    try:
        outcomes = waiting.recheck_all_waiting()
        log(f"poll: startup -- re-checked {len(outcomes)} waiting issue(s)")
        retried = waiting.retry_depth_refusals()
        log(f"poll: startup -- retried {len(retried)} chain-depth refusal(s)")
    except Exception as e:  # noqa: BLE001
        log(f"poll: startup waiting re-check failed: {e!r}")
    try:  # no re-check reaches an epic with no state: the planners a usage limit cut off run from their own list
        waiting.resume_unplanned_epics()
    except Exception as e:  # noqa: BLE001
        log(f"poll: startup run of cut-off planners failed: {e!r}")
    try:  # once per item: those held because no verifier could judge their live item
        from consumer.verify import reevaluate_unjudged_items

        for line in reevaluate_unjudged_items():
            log(f"poll: startup re-evaluation -- {line}")
    except Exception as e:  # noqa: BLE001
        log(f"poll: startup re-evaluation of unjudgeable items failed: {e!r}")


ANSWER_RELEASE_KEY = "answer-release"
ANSWER_RELEASE = budget.ANSWER_RELEASE  # the attempt outcome that marks a released item; not an attempt for the budget


def _release_answered_items() -> list[str]:
    """One-time startup release: each open `needs-human` or `waiting` issue (never an epic) whose newest owner
    answer has not been acted on (no agent but triage since) goes to owner_reply() with that answer. The run is
    recorded in the item's `attempts` (as a triage entry, so it does not count as acting on the answer) before the run and
    finished once owner_reply() returns, so an item is released once and one cut off midway is released again. The entry
    resets the item's automatic-attempt budget and is never itself an attempt. Returns one line per released item."""
    out: list[str] = []
    for repo in sorted(load_enabled_repos()):
        seen: set[int] = set()
        for label in (STATE_NEEDS_HUMAN, STATE_WAITING):
            rows = waiting._gh_json(repo, ["issue", "list", "--repo", repo, "--state", "open", "--label", label,
                                           "--limit", "200", "--json", "number,labels"])
            if not isinstance(rows, list):  # not "none to release": logged, and left for the next startup
                log(f"poll: startup release of answered items -- {repo}: the `{label}` issues could not be read, "
                    "so none of them is released this startup")
            for row in rows if isinstance(rows, list) else []:
                number = int(row["number"])
                if number in seen or STATE_EPIC in {l.get("name") for l in row.get("labels") or []} \
                        or intake.may_work_issue(repo, number, row.get("labels") or []) is not True:
                    continue
                seen.add(number)
                item = Item(repo, number)
                try:
                    # Only an item that is `needs-human` right now holds an answer not yet acted on: read live,
                    # not from the listing (an answer already applied has moved it to `waiting`).
                    live = current_issue_labels(repo, number)
                    if live is None or STATE_NEEDS_HUMAN not in live:
                        continue
                    answer = None
                    _, rec = waiting.find_record(item)
                    entries = list((waiting.as_unknown(rec) or {}).get("attempts") or [])
                    pending = any(a.get("release") == ANSWER_RELEASE_KEY and not a.get("done") for a in entries)
                    if not pending:  # a release the poller was stopped in is run again, whatever the answer's state
                        answer = waiting.unacted_answer(item)
                        if answer is reads.COULD_NOT_READ:  # not "no answer": left for the next startup pass
                            log(f"poll: startup release of {repo}#{number} left: its owner answers could not be read")
                            continue
                        if answer is None:
                            continue
                    if not budget.begin_release(item, ANSWER_RELEASE_KEY, agent="triage",
                                                legacy=lambda a: a.get("outcome") == ANSWER_RELEASE and "release" not in a):
                        continue
                    if answer is None:
                        from consumer.owner_comments import item_answers

                        given = item_answers(repo, number, strict=True)
                        if given is reads.COULD_NOT_READ:  # the release stays pending: run again next startup
                            log(f"poll: startup release of {repo}#{number} left: its owner answers could not be read")
                            continue
                        answer = max(given, key=lambda a: a["at"]) if given else None
                    if answer is None:
                        continue
                    comment = {"body": answer["body"], "createdAt": answer["at"], "html_url": None}
                    result = owner_reply(item, comment, context='startup release')
                    if result is not None:
                        budget.finish_release(item, ANSWER_RELEASE_KEY)
                    out.append(f"{repo}#{number}: {result}")
                except pool.UsageLimited as e:
                    # one triage marked `epic` is skipped by every later pass: its planner runs from the pause record
                    waiting.remember_if_epic((repo, number), answered=True)
                    log(f"poll: startup release of {repo}#{number} cut off: {e}")
                except Exception as e:  # noqa: BLE001 -- one item must not stop the rest
                    log(f"poll: startup release of {repo}#{number} failed: {e!r}")
    return out


def _startup_backstop_job() -> None:
    """Poller startup backstop (replaces the cron sweep): a lost hand-off or event cannot strand
    an item. Hands each enabled repo's `ready`
    issues to claim_next_ready() and re-checks every `waiting` PR (a check suite that completed
    while the poller was down). A post-merge step cut off runs again from the startup re-check of `waiting`
    issues (_startup_waiting_job)."""
    try:
        for repo in sorted(load_enabled_repos()):
            submit_background(claim_next_ready, repo, context="startup")
    except Exception as e:  # noqa: BLE001
        log(f"poll: startup ready-issue hand-off failed: {e!r}")
    try:
        outcomes = waiting.recheck_all_waiting_prs()
        log(f"poll: startup -- re-checked {len(outcomes)} waiting PR(s)")
    except Exception as e:  # noqa: BLE001
        log(f"poll: startup waiting-PR re-check failed: {e!r}")
    try:
        log(f"poll: startup -- released {len(_release_answered_items())} item(s) holding an unacted owner answer")
    except Exception as e:  # noqa: BLE001
        log(f"poll: startup release of answered items failed: {e!r}")
    try:
        from consumer import merge_order

        log(f"poll: startup -- merge order: {merge_order.startup_pass()}")
    except Exception as e:  # noqa: BLE001
        log(f"poll: startup merge-order pass failed: {e!r}")
    try:
        log(f"poll: startup -- released stateless fleet PR(s): {release_stateless_prs()}")
    except Exception as e:  # noqa: BLE001
        log(f"poll: startup stateless-PR release failed: {e!r}")
    try:  # last: a smoke command can take minutes, and nothing above waits for it
        from consumer import toolchain

        toolchain.startup_check(load_enabled_repos)
    except Exception as e:  # noqa: BLE001
        log(f"poll: startup toolchain check failed: {e!r}")


STATELESS_RELEASE_KEY = "stateless-pr-release"
BOUNDS_APPROVAL_RELEASE_KEY = "bounds-approval"


def _release_ended(repo: str, number: int) -> bool:
    """True when a released PR ended with a state label (waiting and needs-human are state labels, so a recorded
    wait counts), or is merged, closed or gone. False when the run was deferred (a self-deploy drain: the
    run's no-dead-end re-check was cut short and the re-check it recorded goes with the restart) or the PR
    still has no state, so the next startup releases it again."""
    if pool.deferred_on_this_thread():
        return False
    pr = fetch_pr(repo, number)
    if pr is None:  # not "gone": the release is not finished over a PR that could not be read
        return False
    if pr.get("state", "OPEN") != "OPEN":
        return True
    return bool({l.get("name") for l in pr.get("labels") or []} & PR_STATE_LABELS)


def release_stateless_prs() -> list[str]:
    """One-time startup pass (issue: intake waits behind agent work): each open fleet-authored PR with no state
    label and no lease is re-dispatched once through redispatch_pr(). The release is recorded in the PR's
    `attempts` before the dispatch and finished once the PR ended with a state (_release_ended), so a PR is released once and one
    cut off midway is released again. Returns one line per PR."""
    from consumer.issue_state import RECOGNISED_STATE_LABELS
    from consumer.owner_comments import fleet_bot_login, is_fleet_actor

    out: list[str] = []
    for repo in sorted(load_enabled_repos()):
        rows = waiting._gh_json(repo, ["pr", "list", "--repo", repo, "--state", "open", "--limit", "200",
                                       "--json", "number,labels,author"])
        if not isinstance(rows, list):  # not "no stateless PRs": logged, and left for the next startup
            log(f"poll: startup stateless release -- {repo}: its open PRs could not be read, so none is released "
                "this startup")
        for row in rows if isinstance(rows, list) else []:
            number = int(row["number"])
            try:
                labels = {l.get("name") for l in row.get("labels") or []}
                if labels & RECOGNISED_STATE_LABELS or not is_fleet_actor(row.get("author"), fleet_bot_login(repo)):
                    continue
                if lease.held_since(lease.pr_lease(repo, number)) is not None:
                    continue
                item = Item(repo, number, "pr")
                if not budget.begin_release(item, STATELESS_RELEASE_KEY, agent=STATELESS_RELEASE_KEY):
                    continue
                pool.clear_deferred()  # this thread runs every PR in turn; a deferral is per PR
                token = redispatch_pr(repo, number, "startup stateless release")
                if token is reads.COULD_NOT_READ:  # nothing ran: the release stays unfinished for the next startup
                    log(f"poll: startup stateless release -- {repo}#{number} could not be read, left unfinished "
                        "for the next startup")
                    out.append(f"{repo}#{number}: could not be read")
                    continue
                if token is not None and _release_ended(repo, number):
                    budget.finish_release(item, STATELESS_RELEASE_KEY)
                elif token is not None:
                    log(f"poll: startup stateless release -- {repo}#{number} has no state after its run "
                        "(deferred or interrupted), left unfinished for the next startup")
                out.append(f"{repo}#{number}: {token}")
            except Exception as e:  # noqa: BLE001 -- one bad PR must not stop the rest
                out.append(f"{repo}#{number}: left alone ({e!r})")
    return out


def release_approved_bounds_prs() -> list[str]:
    """Part of the check pass, since a review is not an event the fleet handles: each open `needs-human` PR that
    touches a bounds-owned path and has the owner's approval of its current head is re-dispatched, and decide()
    merges it. Once per approving review, recorded in the PR's `attempts` like a startup release, so one that
    comes back to `needs-human` is not run every pass. Anything unreadable is read again on the next pass.
    Returns one line per PR."""
    out: list[str] = []
    for repo in sorted(load_enabled_repos()):
        rows = waiting._gh_json(repo, ["pr", "list", "--repo", repo, "--state", "open", "--label", STATE_NEEDS_HUMAN,
                                       "--limit", "200", "--json", "number,headRefOid,author,labels"])
        if not isinstance(rows, list):  # not "no approved PRs": logged, and listed again on the next pass
            log(f"poll: check of approved bounds PRs -- {repo}: its needs-human PRs could not be read")
        for row in rows if isinstance(rows, list) else []:
            try:
                number = int(row["number"])
                # unreadable is not True: read again next pass
                if intake.may_work_pr(repo, number, row.get("author"), row.get("labels")) is not True:
                    continue
                approval = _decide_module.owner_approval(repo, number, row["headRefOid"])
                if approval is reads.COULD_NOT_READ or not approval:  # unreadable: read again next pass
                    continue
                diff = _decide_module.pr_diff(repo, number)
                if diff is None or not _decide_module.bounds_touched(diff)[0]:
                    continue
                if lease.held_since(lease.pr_lease(repo, number)) is not None:
                    continue
                item = Item(repo, number, "pr")
                key = f"{BOUNDS_APPROVAL_RELEASE_KEY}:{approval}"
                if not budget.begin_release(item, key, agent=BOUNDS_APPROVAL_RELEASE_KEY):
                    continue
                pool.clear_deferred()  # this thread runs every PR in turn; a deferral is per PR
                token = redispatch_pr(repo, number, "owner approved the bounds change")
                if token is reads.COULD_NOT_READ:  # nothing ran: left unfinished for the next pass
                    out.append(f"{repo}#{number}: could not be read")
                    continue
                if token is not None and _release_ended(repo, number):
                    budget.finish_release(item, key)
                out.append(f"{repo}#{number}: {token}")
            except Exception as e:  # noqa: BLE001 -- one bad PR must not stop the rest
                out.append(f"{repo}#{row.get('number')}: left alone ({e!r})")
    pool.clear_deferred()
    return out


REVIEW_REWORK_RELEASE_KEY = "review-rework"


def release_rejected_prs() -> list[str]:
    """Part of the check pass, since a review is not an event the fleet handles: each open `needs-human` PR that was
    asked for an approval (merge REVIEW_REQUIRED or BOUNDS_SIGN_OFF), or parked on an UNVERIFIED verdict, and
    has since had changes requested is re-dispatched, and decide() reworks it. Once per rejecting review, recorded in
    the PR's `attempts`, keeping the builder attempts already spent. Anything unreadable is read again on the next
    pass. Returns one line per PR."""
    out: list[str] = []
    for repo in sorted(load_enabled_repos()):
        rows = waiting._gh_json(repo, ["pr", "list", "--repo", repo, "--state", "open", "--label", STATE_NEEDS_HUMAN,
                                       "--limit", "200", "--json", "number,author,labels,reviewDecision"])
        if not isinstance(rows, list):  # not "no rejected PRs": logged, and listed again on the next pass
            log(f"poll: check of rejected PRs -- {repo}: its needs-human PRs could not be read")
        for row in rows if isinstance(rows, list) else []:
            try:
                number = int(row["number"])
                if row.get("reviewDecision") != "CHANGES_REQUESTED":
                    continue
                # unreadable is not True: read again next pass
                if intake.may_work_pr(repo, number, row.get("author"), row.get("labels")) is not True:
                    continue
                item = Item(repo, number, "pr")
                failure = (waiting.as_unknown(waiting.find_record(item)[1]) or {}).get("failure") or {}
                asked = (failure.get("agent"), failure.get("outcome"))
                if asked not in (*APPROVAL_ASKS, ("prosecutor", "UNVERIFIED")) \
                        or asked == ("merge", _decide_module.REVIEW_UNRESOLVED):
                    continue  # parked for another reason, an unresolved review included
                standing = _decide_module.standing_rejections(repo, number)
                if standing is reads.COULD_NOT_READ or not standing:
                    continue
                if lease.held_since(lease.pr_lease(repo, number)) is not None:
                    continue
                key = f"{REVIEW_REWORK_RELEASE_KEY}:{','.join(str(r.get('id')) for r in standing)}"
                # The review is new, the builder's attempts are not: a spent budget asks to resolve the review.
                if not budget.begin_release(item, key, agent=REVIEW_REWORK_RELEASE_KEY, keeps_attempts=True):
                    continue
                pool.clear_deferred()  # this thread runs every PR in turn; a deferral is per PR
                token = redispatch_pr(repo, number, "a reviewer requested changes")
                if token is reads.COULD_NOT_READ:  # nothing ran: left unfinished for the next pass
                    out.append(f"{repo}#{number}: could not be read")
                    continue
                if token is not None and _release_ended(repo, number):
                    budget.finish_release(item, key)
                out.append(f"{repo}#{number}: {token}")
            except Exception as e:  # noqa: BLE001 -- one bad PR must not stop the rest
                out.append(f"{repo}#{row.get('number')}: left alone ({e!r})")
    pool.clear_deferred()
    return out


def resume_after_usage_limit(dispatcher) -> bool:
    """Called from the receive loop: two minutes after a usage-limit pause's reset time it clears the pause, has the
    deferred messages redelivered and runs again what was deferred. True when this call resumed."""
    try:
        usage_limit.retry_ask()
        due = usage_limit.take_resume()
    except Exception as e:  # noqa: BLE001 -- the receive loop must go on; the next turn tries again
        log(f"poll: usage-limit resume failed: {e!r}")
        return False
    if due is None:
        return False
    for source, message in dispatcher.take_deferred():
        try:
            source.release(message)
        except Exception as e:  # noqa: BLE001 -- it is redelivered anyway once its visibility times out
            log(f"poll: failed to release deferred message {message.get('MessageId')}: {e}")
    dispatcher.submit(_usage_limit_resume_job, due["prs"])
    return True


def _usage_limit_resume_job(prs: list) -> None:
    """Runs again what the pause deferred. First the PRs cut short, one at a time. Then, side by side as at startup,
    the re-check of every `waiting` issue (_startup_waiting_job) and the backstop (_startup_backstop_job: the `ready`
    hand-off, the `waiting` PRs and the answers not yet acted on), so a `ready` item never waits for a re-check and an
    error in one job leaves the other running. Once both have ended, the re-route of bare `needs-human` items. This
    task stays in flight until then, so a self-deploy drain waits for all of it."""
    waiting.forget_entries()
    for repo, number in prs:
        pool.clear_deferred()
        try:
            pr = fetch_pr(repo, number)
            if pr is None:  # not "gone": it is remembered again, to be run on the next resume
                log(f"poll: usage-limit resume of {repo}#{number}: the PR could not be read, remembered again")
                usage_limit.remember_pr(repo, number)
                continue
            if STATE_WAITING in {label.get("name") for label in pr.get("labels") or []}:
                continue  # a `waiting` PR is the waiting re-check's, below
            if redispatch_pr(repo, number, "usage-limit resume") is reads.COULD_NOT_READ:
                usage_limit.remember_pr(repo, number)
        except Exception as e:  # noqa: BLE001 -- one PR must not stop the rest (a new pause remembers it again)
            log(f"poll: usage-limit resume of {repo}#{number} failed: {e!r}")
    pool.clear_deferred()
    jobs = [threading.Thread(target=job, daemon=True) for job in (_startup_waiting_job, _startup_backstop_job)]
    for job in jobs:
        job.start()
    for job in jobs:
        job.join()
    try:
        from consumer import precondition

        precondition.reroute_needs_human(load_enabled_repos())
    except Exception as e:  # noqa: BLE001
        log(f"poll: usage-limit resume needs-human re-route failed: {e!r}")
    pool.clear_deferred()


def _check_pass_loop() -> None:
    """The one 15-minute in-process timer: the deferred `ready` hand-offs, then the bounded check pass (waiting items
    with a `check` condition, the `needs-human` bounds PRs the owner has approved and those awaiting approval that got
    changes requested), then the liveness scan and the held list. Not a cron job; a failed pass is logged and the next
    one runs on schedule."""
    from consumer import held_list, liveness

    while True:
        time.sleep(liveness.CHECK_PASS_INTERVAL_SECONDS)
        usage_limit.publish_status()  # keeps the 7-day hit count current; never raises
        fleet_metrics.start_publish_if_due()  # fleet-metrics.json, hourly, on its own thread; never raises
        if usage_limit.github_holds():  # every read would fail: the resume re-checks every waiting item instead
            log("poll: check pass skipped: a GitHub rate-limit pause holds")
            continue
        try:  # first: it only submits, and the re-checks below can run agents for many minutes
            log(f"poll: check pass -- deferred hand-offs run again: {retry_deferred_handoffs() or 'none'}")
        except Exception as e:  # noqa: BLE001
            log(f"poll: retry of deferred hand-offs failed: {e!r}")
        try:
            log(f"poll: check pass -- {len(waiting.check_pass())} waiting item(s) with a check re-checked")
        except Exception as e:  # noqa: BLE001
            log(f"poll: check pass failed: {e!r}")
        try:
            log(f"poll: check pass -- approved bounds PRs re-dispatched: {release_approved_bounds_prs() or 'none'}")
        except Exception as e:  # noqa: BLE001
            log(f"poll: check of approved bounds PRs failed: {e!r}")
        try:
            log(f"poll: check pass -- rejected PRs re-dispatched: {release_rejected_prs() or 'none'}")
        except Exception as e:  # noqa: BLE001
            log(f"poll: check of rejected PRs failed: {e!r}")
        try:
            log(f"poll: liveness scan -- {liveness.scan()}")
        except Exception as e:  # noqa: BLE001
            log(f"poll: liveness scan failed: {e!r}")
        log(f"poll: held list -- {held_list.update()}")  # never raises


def preflight(queue_url: str | None) -> None:
    """Every check run() makes before it listens, without listening: the real config, an App JWT and an
    installation token, the installation permissions and the event source (the queue's attributes, or a read
    of the delivery log). Raises on the first failure."""
    from consumer import gh_app

    cfg = config.get()
    if not cfg.app_id:
        raise RuntimeError("config has no [app] id: the GitHub App ID is empty")
    gh_app.mint_jwt()
    owners = list(gh_app.installations())
    if not owners:
        raise RuntimeError("the App has no installations")
    gh_app.installation_token(owners[0])
    gh_app.check_installation_permissions()
    if cfg.event_source == event_source.DELIVERY_LOG:
        event_source.DeliveryLogSource()  # the read position must be readable
        event_source.check_delivery_log()
        return
    import boto3

    boto3.client("sqs").get_queue_attributes(QueueUrl=queue_url, AttributeNames=["All"])


def run(queue_url: str | None, secret: str | None) -> None:
    """Listens on the configured event source until a restart is asked for. `queue_url` and `secret` belong
    to the SQS source and are unused by the delivery log."""
    from consumer import gh_app, startup_migration

    try:  # before anything uses the cache or browser directory
        startup_migration.migrate_default_paths()
    except Exception as e:  # noqa: BLE001 -- never block startup
        log(f"poll: startup path migration failed: {e!r}")

    try:  # refuse to switch over (fail loudly) until the App can push workflow changes
        gh_app.check_installation_permissions()
    except gh_app.AppAuthError as e:
        log(f"poll: FATAL GitHub App not ready, refusing to start: {e}")
        self_deploy.record_startup_error(f"GitHub App not ready: {e}")
        raise SystemExit(f"GitHub App not ready: {e}") from e
    source = event_source.open_source(queue_url, secret)
    global DEPLOYED_SHA
    DEPLOYED_SHA = self_deploy.current_sha()
    self_deploy.RUNNING_SHA = DEPLOYED_SHA
    log(f"poll: listening on {source.description} at {DEPLOYED_SHA}")
    try:  # clears the pending deploy; reports a start-guard rollback
        self_deploy.listening(DEPLOYED_SHA)
    except Exception as e:  # noqa: BLE001 -- never block startup
        log(f"poll: could not clear the pending deploy: {e!r}")
    try:
        tmp_hygiene.reap_stale(min_age=0)  # whatever no live run holds is left over from a dead process
        tmp_hygiene.trim_caches_daily()
        tmp_hygiene.reap_literal_tmp_hourly()
    except Exception as e:  # noqa: BLE001 -- never block startup
        log(f"tmp-reap: failed: {e}")
    if source.uses_aws:  # the edge Lambda exists only in front of SQS
        from consumer import edge_deploy

        threading.Thread(target=edge_deploy.reconcile, daemon=True).start()  # never blocks the poller
    dispatcher = Dispatcher(max_concurrency())
    set_dispatcher(dispatcher)
    if usage_limit.holds():
        until = usage_limit.resumes_at()
        log("poll: a Claude pause holds: no agent starts until "
            + (until.isoformat() if until else "Claude can authenticate"))
    usage_limit.publish_status()
    _install_drain_signal_handlers()
    try:  # the "v2" rename: old label -> new in every enabled repo (idempotent)
        from consumer import startup_migration

        startup_migration.migrate_in_progress_label(load_enabled_repos())
    except Exception as e:  # noqa: BLE001 -- never block startup
        log(f"poll: startup label migration failed: {e!r}")
    try:  # a fault or unapproved finding is held for the owner: never `ready`, never without a state
        from consumer import startup_migration

        startup_migration.hold_unheld_items(load_enabled_repos())
    except Exception as e:  # noqa: BLE001 -- never block startup
        log(f"poll: startup held-item correction failed: {e!r}")
    try:  # once per start: each bare needs-human item is re-routed through the failure resolution
        from consumer import precondition

        threading.Thread(target=lambda: precondition.reroute_needs_human(load_enabled_repos()), daemon=True).start()
    except Exception as e:  # noqa: BLE001 -- never block startup
        log(f"poll: startup needs-human re-route failed: {e!r}")
    try:  # each release to ready dispatches through transition()
        recover_leaked_claims()
    except Exception as e:  # noqa: BLE001 -- never block startup
        log(f"poll: startup claim recovery failed: {e!r}")
    startup_waiting = threading.Thread(target=_startup_waiting_job, daemon=True)  # next to the claim recovery
    startup_backstop = threading.Thread(target=_startup_backstop_job, daemon=True)  # the backstop that replaced the sweep
    dispatcher.startup_threads = [startup_waiting, startup_backstop]  # the self-deploy drain waits for both
    startup_waiting.start()  # never blocks
    startup_backstop.start()
    threading.Thread(target=_check_pass_loop, daemon=True).start()  # check pass + liveness alarm, every 15 minutes
    try:
        # Intake never waits for an agent: always read. A self-deploy stops agents, not events -- reading goes on
        # while the drain waits for the running agents; the restart happens when the agent pool is idle.
        # A waiting release asks for that drain only when it is due: agents keep being dispatched until then.
        while not (self_deploy.restart_requested() and dispatcher.agents_idle() and not dispatcher.startup_running()):
            _report_signal()
            pool.restart_if_due()
            if not self_deploy.restart_requested():  # a restarted poller reads the record and resumes itself
                resume_after_usage_limit(dispatcher)
            messages = source.receive()
            touch_heartbeat()
            for m in messages:
                dispatcher.submit(_handle, source, m)
    finally:
        # Self-deploy drain (or shutdown): stop receiving, wait for in-flight work. Handoff
        # tasks submitted by finishing handlers are still accepted until the pool is idle.
        _report_signal()
        drained = _wait_idle(dispatcher, DRAIN_TIMEOUT_SECONDS)
        dispatcher.drain(wait=drained)
        for held_by, message in dispatcher.deferred_messages:  # work that needed an agent: redeliver now
            try:
                held_by.release(message)
            except Exception as e:  # noqa: BLE001
                log(f"poll: failed to release deferred message {message.get('MessageId')}: {e}")
        set_dispatcher(None)
    if not drained:
        # A stuck task's thread would keep the interpreter from exiting: leave now (its message is not deleted).
        log(f"poll: drain time limit passed at {DEPLOYED_SHA}; exiting for restart with work still running")
        _hard_exit(0)
    log(f"poll: self-deploy requested, in-flight work finished at {DEPLOYED_SHA}; exiting for restart")


# The signal the drain handler caught and the main loop has not yet logged (None when there is none).
_signal_unreported: int | None = None


def _install_drain_signal_handlers() -> None:
    """SIGTERM (systemctl restart/stop) drains like a self-deploy: stop receiving, let in-flight
    implementers finish, then exit. Without it the default action killed in-flight work.

    The handler only records the signal and requests the drain. It must not print: Python runs it on the main
    thread between bytecodes, and a print while the main thread is part-way through writing to stdout raises
    `RuntimeError: reentrant call inside <_io.BufferedWriter name='<stdout>'>`. The main loop logs it instead
    (_report_signal())."""
    import signal

    def _drain(signum, _frame):
        global _signal_unreported
        _signal_unreported = signum
        self_deploy.request_restart()

    try:
        signal.signal(signal.SIGTERM, _drain)
    except ValueError:  # not the main thread
        pass


def _report_signal() -> None:
    """Logs, once and outside the signal handler, a signal the drain handler caught."""
    global _signal_unreported
    signum, _signal_unreported = _signal_unreported, None
    if signum is not None:
        log(f"poll: signal {signum} received, draining in-flight work before exit")


# The longest the drain waits for in-flight work: longer than the longest agent timeout. Past it the poller exits
# anyway; the messages behind the stuck work are not deleted, so they are redelivered to the restarted poller.
DRAIN_TIMEOUT_SECONDS = 20 * 60


def _hard_exit(code: int) -> None:
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)


def _wait_idle(dispatcher: Dispatcher, timeout: float | None = None) -> bool:
    """Waits until no work is in flight; True when idle, False when `timeout` seconds passed first (the work still
    running is logged)."""
    deadline = None if timeout is None else time.monotonic() + timeout
    with dispatcher.cond:
        while dispatcher.inflight > 0 or dispatcher.startup_running():
            left = None if deadline is None else deadline - time.monotonic()
            if left is not None and left <= 0:
                log(f"poll: drain timed out after {timeout:.0f}s with {dispatcher.inflight} task(s) still running: "
                    f"{dispatcher.running_summary()}; exiting anyway, their messages are redelivered")
                return False
            dispatcher.cond.wait(0.2 if left is None else min(0.2, left))
    return True


def _needs_queue() -> bool:
    return config.get().event_source == event_source.SQS


def main(argv: list[str] | None = None) -> int:
    if "--preflight" in (sys.argv[1:] if argv is None else argv):
        queue_url = os.environ.get("QUEUE_URL")
        try:
            if _needs_queue() and not queue_url:
                raise RuntimeError("QUEUE_URL must be set")
            preflight(queue_url)
        except Exception as e:  # noqa: BLE001
            print(f"preflight FAILED: {e}", file=sys.stderr, flush=True)
            return 1
        print("preflight ok", flush=True)
        return 0
    queue_url = os.environ.get("QUEUE_URL")
    secret = os.environ.get("GITHUB_WEBHOOK_SECRET")
    try:
        if _needs_queue() and (not queue_url or not secret):
            log("poll: QUEUE_URL and GITHUB_WEBHOOK_SECRET must both be set")
            return 2
        run(queue_url, secret)
    except SystemExit:
        raise
    except Exception as e:
        self_deploy.record_startup_error(f"{type(e).__name__}: {e}")  # the start guard reports the last one
        raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
