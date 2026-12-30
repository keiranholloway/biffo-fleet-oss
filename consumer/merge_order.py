"""Merge one approved PR at a time, per repo, under strict up-to-date protection.

With `required_status_checks.strict` every merge to the default branch makes every other open PR BEHIND.
Updating all of them re-runs the full CI for each and the first to finish makes the rest BEHIND again, so
CI work grows with the square of the queue. Instead the PRs whose stored verdict at their current head is
SURVIVES (or SURVIVES-*) form an order, oldest first, and only the first is moved: BEHIND -> updated from
base and waiting on the new head's check suite; CLEAN -> merged. Every other PR in the order waits on the
first PR's closing (`waiting` on that PR), which a merge or a close releases; decide() applies the same
rule when it finds a PR BEHIND. A conflicting PR is the rebaser's, not part of the order. One the rebaser has
resolved `[agents] max_consecutive_rebases` times in a row waits on the order instead (hold_at_rebase_cap).
"""
from __future__ import annotations

import functools
import json
import subprocess

from consumer import budget, config, intake, lease, pool, retry, waiting
from consumer.credentials import env_for
from consumer.issue_state import STATE_NEEDS_HUMAN, STATE_WAITING
from consumer.owner_comments import with_comments
from consumer.reads import COULD_NOT_READ
from consumer.repos import load_enabled_repos
from consumer.transition import Item, transition

MERGE_ORDER_MARK = "waiting for its turn in the merge order"
# In the record's reason of a PR waiting at the rebase cap. Deliberately not MERGE_ORDER_MARK: advance() ends a turn
# wait of the first PR in the order, and this wait must end only when its own condition is met.
REBASE_CAP_MARK = "consecutive rebase cap reached"


def log(msg: str) -> None:
    print(msg, flush=True)


def is_survives(token) -> bool:
    return isinstance(token, str) and (token == "SURVIVES" or token.startswith("SURVIVES-"))


def _open_prs(repo: str):
    """The repo's open PRs; COULD_NOT_READ when they cannot be listed (never an empty order)."""
    try:
        result = subprocess.run(
            ["gh", "pr", "list", "--repo", repo, "--state", "open", "--limit", "200", "--json",
             "number,createdAt,headRefOid,mergeStateStatus,mergeable,labels,author"],
            env=env_for(repo), capture_output=True, text=True,
        )
    except RuntimeError:  # no token for the repo
        return COULD_NOT_READ
    if result.returncode != 0:
        return COULD_NOT_READ
    try:
        rows = json.loads(result.stdout)
    except json.JSONDecodeError:
        return COULD_NOT_READ
    if not isinstance(rows, list):
        return COULD_NOT_READ
    rows = [r for r in rows if isinstance(r, dict)]
    # Only a `waiting` PR's record is read: comments are fetched for those alone.
    held = [r for r in rows if STATE_WAITING in {l.get("name") for l in r.get("labels") or []}]
    comments = {r["number"]: r["comments"] for r in with_comments(repo, held)}
    return [{**r, "comments": comments[r["number"]]} if r["number"] in comments else r for r in rows]


def queue(repo: str, prs: list[dict] | None = None):
    """The PRs in the repo's merge order, oldest first: stored verdict at the current head is SURVIVES(-*),
    not at needs-human, not conflicting, and not waiting on anything but its turn or a check suite. COULD_NOT_READ
    when the open PRs could not be read: not an empty order."""
    from consumer import poll  # lazy: poll imports decide

    prs = _open_prs(repo) if prs is None else prs
    if prs is COULD_NOT_READ:
        return COULD_NOT_READ
    out = []
    for pr in prs or []:
        number = pr.get("number")
        labels = {l.get("name") for l in pr.get("labels") or []}
        if STATE_NEEDS_HUMAN in labels:
            continue
        allowed = intake.may_work_pr(repo, number, pr.get("author"), pr.get("labels") or [])
        if allowed is COULD_NOT_READ:  # not "not ours": the order is unknown
            return COULD_NOT_READ
        if not allowed:  # skipped: it takes no turn, so it holds nobody up
            continue
        if pr.get("mergeStateStatus") == "DIRTY" or pr.get("mergeable") == "CONFLICTING":
            continue
        if STATE_WAITING in labels:
            rec = waiting.record_from_comments(pr.get("comments")) or {}
            if rec.get("checks") or not (rec.get("events") or MERGE_ORDER_MARK in (rec.get("reason") or "")):
                continue  # waiting on something this order does not own
        stored = poll.stored_verdict(repo, number)
        if not stored or not is_survives(stored.get("token")):
            continue
        if str(stored.get("head") or "").lower() != str(pr.get("headRefOid") or "").lower():
            # An older head is accepted when the diff is the same (the fleet's own update from base moved it).
            if not stored.get("diff") or stored.get("diff") != poll.pr_diff_fingerprint(repo, number):
                continue
        out.append({**pr, "labels": sorted(l for l in labels if l)})
    return sorted(out, key=lambda p: (str(p.get("createdAt") or ""), int(p["number"])))


def ahead_of(repo: str, pr_number: int):
    """The number of the PR whose turn comes before this one's, or None when this PR is first or not in
    the order. COULD_NOT_READ when the order cannot be read: not "first", which would update the branch out of turn.
    Never raises."""
    try:
        q = queue(repo)
        if q is COULD_NOT_READ:
            log(f"merge_order: could not read the order of {repo}: its open PRs could not be listed")
            return COULD_NOT_READ
        numbers = [int(p["number"]) for p in q]
        if pr_number in numbers and numbers[0] != pr_number:
            return numbers[0]
    except Exception as e:  # noqa: BLE001
        log(f"merge_order: could not read the order of {repo}: {e!r}")
        return COULD_NOT_READ
    return None


def wait_for_turn(repo: str, pr_number: int, ahead: int, situation: str):
    """`waiting` on the PR ahead in the order; its merge (or close) releases this one."""
    from consumer.decide import ACTION_WAIT, Decision

    waited = waiting.wait_on(Item(repo, pr_number, "pr"), [ahead],
                             f"{situation}; {MERGE_ORDER_MARK} (after #{ahead})")
    state = f"waiting for #{ahead}'s merge" if waited else "wait FAILED"
    return Decision(merged=False, action=ACTION_WAIT, reason=f"{situation}: {state}, not merged")


def hold_at_rebase_cap(repo: str, pr_number: int) -> str | None:
    """None when the rebaser may run on this conflicting PR. Else it has resolved and pushed it as many times in a
    row as configured, and the PR is `waiting`, never `needs-human`: on the first PR in the merge order (its merge or
    close releases this one), or, with none it can wait on, on a timed re-check. Returns what was done. A record that
    cannot be read carries no wait here, and the cap holds only if the count's own read answers (as budget.allow)."""
    item = Item(repo, pr_number, "pr")
    _, rec = waiting.find_record(item)
    rec = waiting.as_unknown(rec) or {}
    if REBASE_CAP_MARK in rec.get("reason", "") and (rec.get("targets") or rec.get("recheck_at")):
        from consumer.decide import current_labels  # lazy: decide imports this module

        labels = current_labels(repo, pr_number)
        if labels is not None and not {STATE_WAITING, STATE_NEEDS_HUMAN} & set(labels):
            transition(item, STATE_WAITING)  # a re-dispatch took the label off: the recorded wait still holds
        return "already waiting at the rebase cap, rebaser not run"
    cap = config.get().max_consecutive_rebases
    count = budget.consecutive_rebases(repo, pr_number, cap)
    if count < cap:
        return None
    why = f"rebased {count} times in a row without merging, {REBASE_CAP_MARK} ({cap})"
    if rec.get("events") and not (rec.get("targets") or rec.get("checks")):
        waiting.clear_waits(item)  # a check suite wait on a head that now conflicts
    ahead = _cap_target(repo, pr_number)
    waited = ahead is not None and waiting.wait_on(
        item, [ahead], f"{why}; behind #{ahead} in the merge order",
        on_refusal=lambda problem: None)  # a refused wait falls back to the timer, never `needs-human`
    on = f"#{ahead}"
    if not waited:
        on = "a timed re-check"
        waited = waiting.wait_for_timer(item, f"{why}; no PR in the merge order to wait on",
                                        waiting.TIMED_RECHECK_SECONDS)
    if not waited:
        return "rebase cap reached: wait FAILED, rebaser not run"
    budget.end_rebase_run(repo, pr_number)
    log(f"merge_order: {repo}#{pr_number} {why}: waiting on {on}")
    return f"rebase cap reached: waiting on {on}, rebaser not run"


def _cap_target(repo: str, pr_number: int) -> int | None:
    """The first PR in the merge order this one can wait on: not itself, and not one already waiting (directly or
    through others) on this one. None when there is none or the order cannot be read. Never raises."""
    try:
        q = queue(repo)
        if q is COULD_NOT_READ:  # the caller falls back to a timed re-check, which reads again
            log(f"merge_order: could not read the order of {repo}: its open PRs could not be listed")
            return None
        for pr in q:
            number = int(pr["number"])
            if number != pr_number and not waiting.reaches((repo, number), (repo, pr_number)):
                return number
    except Exception as e:  # noqa: BLE001
        log(f"merge_order: could not read the order of {repo}: {e!r}")
    return None


def advance(repo: str, context: str = "push", defer_unread: bool = False) -> str | None:
    """Moves the first PR in the repo's merge order and parks the rest behind it. Idempotent; never raises, except
    the deferral (pool.AgentDeferred) of an order that could not be read, when `defer_unread` (the caller is a
    message handler, so the message is left for redelivery). Returns what was done, or None when the order is empty
    (or, without `defer_unread`, could not be read: logged, and the next push or startup reads it again)."""
    try:
        return _advance(repo, context, defer_unread)
    except pool.AgentDeferred:
        raise
    except Exception as e:  # noqa: BLE001
        log(f"merge_order: {context} -- {repo} failed: {e!r}")
        return None


def _advance(repo: str, context: str, defer_unread: bool = False) -> str | None:
    from consumer import poll
    from consumer.decide import head_after_update, settle_merge_state, update_branch, wait_for_checks

    q = queue(repo)
    if q is COULD_NOT_READ:  # not "an empty order": nothing is moved, and nothing is parked or released
        log(f"merge_order: {context} -- {repo}: could not read the open PRs, the merge order is not advanced")
        if defer_unread:
            pool.defer(f"{context}: the open PRs of {repo} could not be read", pool.RecordUnread)
        return None
    if not q:
        return None
    first = q[0]
    number = int(first["number"])
    item = Item(repo, number, "pr")
    for other in q[1:]:
        if STATE_WAITING not in other["labels"]:
            wait_for_turn(repo, int(other["number"]), number, "queued behind the first approved PR")
    status = first.get("mergeStateStatus")
    if status == "UNKNOWN":
        status = settle_merge_state(repo, number)
        if status is COULD_NOT_READ:  # not "not behind": nothing is updated, merged or re-dispatched out of turn
            log(f"merge_order: {context} -- {repo}#{number}: its merge state could not be read, not advanced")
            if defer_unread:
                pool.defer(f"{context}: {repo}#{number}'s merge state could not be read", pool.RecordUnread)
            return f"#{number}: its merge state could not be read"
    labels = first["labels"]
    if status == "BEHIND":
        with lease.hold(lease.pr_lease(repo, number)) as held:
            if not held:
                return f"#{number} is already being processed"
            waiting.clear_waits(item)  # its turn has come: the wait on the PR ahead is over
            if not update_branch(repo, number):
                return f"#{number}: update from base failed"
            sha = head_after_update(repo, number, str(first["headRefOid"]))
            poll.carry_verdict(repo, number, sha)
            wait_for_checks(repo, number, sha or str(first["headRefOid"]),
                            "first in the merge order: was behind base, updated from it -- a fresh check will follow")
            log(f"merge_order: {context} -- {repo}#{number} updated from base, the others wait for it")
            return f"#{number}: updated from base"
    rec = waiting.record_from_comments(first.get("comments")) or {}
    turn_wait = STATE_WAITING in labels and MERGE_ORDER_MARK in (rec.get("reason") or "") and not rec.get("events")
    # First in the order while still `waiting` on its turn behind a PR that left the order (held, conflicting, or
    # waiting on something else): its turn has come. Read as "its checks are running", it parked the whole order.
    if status == "CLEAN" or STATE_WAITING not in labels or turn_wait:
        waiting.clear_waits(item)
        outcome = poll.redispatch_pr(repo, number, f"merge order ({context})")
        if outcome is COULD_NOT_READ:  # nothing ran: not "re-dispatched"
            log(f"merge_order: {context} -- {repo}#{number} first in the order, but the PR could not be read")
            if defer_unread:
                pool.defer(f"{context}: {repo}#{number} could not be read", pool.RecordUnread)
            retry.failed(item, "its merge-order turn came but the PR could not be read")
            return f"#{number}: could not be read, retried by the check pass"
        log(f"merge_order: {context} -- {repo}#{number} first in the order, re-dispatched: {outcome}")
        return f"#{number}: re-dispatched"
    return f"#{number}: first in the order, its checks are running"


def startup_pass() -> list[str]:
    """One-time startup pass: each open PR whose stored verdict at its current head is SURVIVES and which has
    no state is put into its repo's merge order (advance() is idempotent, so a repeat changes nothing)."""
    out = []
    for repo in sorted(load_enabled_repos()):
        outcome, unread = pool.skip_unread(functools.partial(advance, repo, "startup"))
        out.append(f"{repo}: {outcome if unread is None else f'deferred ({unread})'}")
    return out
