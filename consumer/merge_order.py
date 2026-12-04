"""Merge one approved PR at a time, per repo, under strict up-to-date protection.

With `required_status_checks.strict` every merge to the default branch makes every other open PR BEHIND.
Updating all of them re-runs the full CI for each and the first to finish makes the rest BEHIND again, so
CI work grows with the square of the queue. Instead the PRs whose stored verdict at their current head is
SURVIVES (or SURVIVES-*) form an order, oldest first, and only the first is moved: BEHIND -> updated from
base and waiting on the new head's check suite; CLEAN -> merged. Every other PR in the order waits on the
first PR's closing (`waiting` on that PR), which a merge or a close releases; decide() applies the same
rule when it finds a PR BEHIND. A conflicting PR is the rebaser's, not part of the order.
"""
from __future__ import annotations

import json
import subprocess

from consumer import lease, waiting
from consumer.credentials import env_for
from consumer.issue_state import STATE_NEEDS_HUMAN, STATE_WAITING
from consumer.owner_comments import with_comments
from consumer.repos import load_enabled_repos
from consumer.transition import Item

MERGE_ORDER_MARK = "waiting for its turn in the merge order"


def log(msg: str) -> None:
    print(msg, flush=True)


def is_survives(token) -> bool:
    return isinstance(token, str) and (token == "SURVIVES" or token.startswith("SURVIVES-"))


def _open_prs(repo: str) -> list[dict] | None:
    result = subprocess.run(
        ["gh", "pr", "list", "--repo", repo, "--state", "open", "--limit", "200", "--json",
         "number,createdAt,headRefOid,mergeStateStatus,mergeable,labels"],
        env=env_for(repo), capture_output=True, text=True,
    )
    if result.returncode != 0:
        return None
    try:
        rows = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(rows, list):
        return None
    rows = [r for r in rows if isinstance(r, dict)]
    # Only a `waiting` PR's record is read: comments are fetched for those alone.
    held = [r for r in rows if STATE_WAITING in {l.get("name") for l in r.get("labels") or []}]
    comments = {r["number"]: r["comments"] for r in with_comments(repo, held)}
    return [{**r, "comments": comments[r["number"]]} if r["number"] in comments else r for r in rows]


def queue(repo: str, prs: list[dict] | None = None) -> list[dict]:
    """The PRs in the repo's merge order, oldest first: stored verdict at the current head is SURVIVES(-*),
    not at needs-human, not conflicting, and not waiting on anything but its turn or a check suite."""
    from consumer import poll  # lazy: poll imports decide

    prs = _open_prs(repo) if prs is None else prs
    out = []
    for pr in prs or []:
        number = pr.get("number")
        labels = {l.get("name") for l in pr.get("labels") or []}
        if STATE_NEEDS_HUMAN in labels:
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


def ahead_of(repo: str, pr_number: int) -> int | None:
    """The number of the PR whose turn comes before this one's, or None when this PR is first or not in
    the order (or the order cannot be read). Never raises."""
    try:
        q = queue(repo)
        numbers = [int(p["number"]) for p in q]
        if pr_number in numbers and numbers[0] != pr_number:
            return numbers[0]
    except Exception as e:  # noqa: BLE001
        log(f"merge_order: could not read the order of {repo}: {e!r}")
    return None


def wait_for_turn(repo: str, pr_number: int, ahead: int, situation: str):
    """`waiting` on the PR ahead in the order; its merge (or close) releases this one."""
    from consumer.decide import ACTION_WAIT, Decision

    waited = waiting.wait_on(Item(repo, pr_number, "pr"), [ahead],
                             f"{situation}; {MERGE_ORDER_MARK} (after #{ahead})")
    state = f"waiting for #{ahead}'s merge" if waited else "wait FAILED"
    return Decision(merged=False, action=ACTION_WAIT, reason=f"{situation}: {state}, not merged")


def advance(repo: str, context: str = "push") -> str | None:
    """Moves the first PR in the repo's merge order and parks the rest behind it. Idempotent; never raises.
    Returns what was done, or None when the order is empty."""
    try:
        return _advance(repo, context)
    except Exception as e:  # noqa: BLE001
        log(f"merge_order: {context} -- {repo} failed: {e!r}")
        return None


def _advance(repo: str, context: str) -> str | None:
    from consumer import poll
    from consumer.decide import head_after_update, settle_merge_state, update_branch, wait_for_checks

    q = queue(repo)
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
        log(f"merge_order: {context} -- {repo}#{number} first in the order, re-dispatched: {outcome}")
        return f"#{number}: re-dispatched"
    return f"#{number}: first in the order, its checks are running"


def startup_pass() -> list[str]:
    """One-time startup pass: each open PR whose stored verdict at its current head is SURVIVES and which has
    no state is put into its repo's merge order (advance() is idempotent, so a repeat changes nothing)."""
    return [f"{repo}: {advance(repo, 'startup')}" for repo in sorted(load_enabled_repos())]
