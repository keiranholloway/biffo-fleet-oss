"""`transition(item, state, record)` -- the single state writer (ADR-0020 path 1).

One exclusive label track per item kind: an issue's state, an epic's state (an epic is an issue carrying
the `epic` flag, in the shared states) and a PR's state --
a PR uses the issue state writer (ADR-0020 path 6) but only `waiting` and `needs-human` apply to
it (a PR is WORKING under its lease with no label). Every other member of the track is removed
in the same edit. A `state` outside the kind's existing set
is refused before anything is written; it introduces no label, state, marker or knob. For an
issue, `CLOSED` closes it, clears every state label it carries and drops its record's wait conditions. `state=None` on a PR clears
its state label (a merged PR, or one being worked on, keeps none). `KEEP` writes no label: the item stays where it is.

`record` is an optional callable receiving one dict per transition
(`{"repo", "number", "kind", "state", "ok"}`); pass None to skip. For the labels actually
written per call site use consumer._testing.LabelRecorder.
"""
from __future__ import annotations
from consumer.branding import PRODUCT_NAME

import subprocess
from typing import Callable, NamedTuple

from consumer import fleet_events
from consumer.credentials import env_for
from consumer.decide import current_labels
from consumer.epic_state import log
from consumer.issue_state import (
    ALL_ISSUE_STATE_LABELS, RECOGNISED_STATE_LABELS, STATE_NEEDS_HUMAN, STATE_WAITING,
)
from consumer.routes import CLOSED, KEEP

KIND_ISSUE = "issue"
KIND_PR = "pr"
KIND_EPIC = "epic"


class Item(NamedTuple):
    repo: str
    number: int
    kind: str = KIND_ISSUE


def _labels_of(item: Item) -> set[str] | None:
    from consumer import issue_state as ist

    return current_labels(item.repo, item.number) if item.kind == KIND_PR else ist.current_issue_labels(item.repo, item.number)


def state_lock(repo: str, number: int) -> str:
    """The lock that orders a state write (write + read-back) against a state clear on the same item. Not the
    PR's work lease: the writer is often called by the lease's holder, and a second flock would deadlock."""
    return f"state-{repo.replace('/', '__')}#{number}"


def _repo_has_label(repo: str, label: str) -> bool | None:
    """Whether the repo's label list has `label`; None when the list cannot be read."""
    import json

    res = _run(["gh", "label", "list", "--repo", repo, "--limit", "500", "--json", "name"], env=env_for(repo))
    if res.returncode != 0:
        return None
    try:
        return label in {r.get("name") for r in json.loads(res.stdout) if isinstance(r, dict)}
    except (json.JSONDecodeError, TypeError):
        return None


def _warned_missing_label(repo: str, number: int, phrase: str) -> bool | None:
    """Whether the fleet's missing-label warning holding `phrase` is already on the item; None when the comments
    cannot be read."""
    from consumer.owner_comments import fetch_raw_comments, fleet_bodies

    comments = fetch_raw_comments(repo, number)
    if comments is None:
        return None
    return any(body.startswith("⚠️") and phrase in body for body in fleet_bodies(comments))


def _write_issue(item: Item, label: str) -> bool:
    from consumer import lease

    with lease.hold(state_lock(item.repo, item.number), wait=True):
        return _write_issue_locked(item, label)


def _write_issue_locked(item: Item, label: str) -> bool:
    """Apply `label`, removing every other state label in one edit (unreadable labels skip the
    cleanup only). A PR is written the same way, through `gh pr edit`. A label missing afterwards
    (absent on the repo) is escalated with a comment, once per item and label; a repo whose label list or an item
    whose comments cannot be read gets none (the write just reports failure)."""
    from consumer import issue_state as ist
    from consumer.bounds import enforce

    repo, number = item.repo, item.number
    sub = "pr" if item.kind == KIND_PR else "issue"
    if not enforce("issue_states", label, "transition", repo, number):
        return False
    env = env_for(repo)
    args = ["gh", sub, "edit", str(number), "--repo", repo, "--add-label", label]
    current = _labels_of(item)
    removed = sorted((current & RECOGNISED_STATE_LABELS) - {label}) if current is not None else []
    for stale in removed:
        args += ["--remove-label", stale]
    ok = ist._run(args, env=env).returncode == 0
    ist.log(f"issue_state: {repo}#{number} -> {label} (removed: {removed}, ok: {ok})")
    after = _labels_of(item)
    if after is not None and label not in after:
        ist.log(f"issue_state: {repo}#{number} LABEL NOT APPLIED: {label} missing after edit (removed: {removed}, gh ok: {ok})")
        has_label = _repo_has_label(repo, label)
        if has_label is None:
            # The repo's label list could not be read: "the label does not exist" is not known, so no comment says it.
            ist.log(f"issue_state: {repo}#{number} could not read the repo's labels, no missing-label comment")
            return False
        if has_label is True:
            # The repo has the label: something cleared it between the write and the read-back. Not a missing
            # label, so no comment; the write is retried once.
            ok = ist._run(args, env=env).returncode == 0
            after = _labels_of(item)
            return bool(ok and (after is None or label in after))
        phrase = f"tried to set state label `{label}` on this {sub} but it is not present afterwards"
        # Failing writes are retried (every liveness scan, every start): the warning is said once.
        warned = _warned_missing_label(repo, number, phrase)
        if warned is None:
            ist.log(f"issue_state: {repo}#{number} could not read the comments, no missing-label comment")
        elif not warned:
            ist._run(["gh", sub, "comment", str(number), "--repo", repo, "--body",
                      f"⚠️ {PRODUCT_NAME} {phrase} (removed: {removed}). The label most likely does not exist on this "
                      f"repo -- create it (see the onboard_repo skill, Step 4), then re-apply. Until then this {sub} "
                      "may be invisible to triage."],
                     env=env)
        return False
    return ok


def _run(args: list[str], env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, env=env, capture_output=True, text=True)


def _clear_state(repo_full_name: str, pr_number: int) -> bool:
    from consumer import lease

    with lease.hold(state_lock(repo_full_name, pr_number), wait=True):
        return _clear_state_locked(repo_full_name, pr_number)


def _clear_state_locked(repo_full_name: str, pr_number: int) -> bool:
    """Removes the PR's state labels (`waiting`, `needs-human`): it is WORKING, or merged. True if
    none remain (or none were present)."""
    current = current_labels(repo_full_name, pr_number)
    stale = sorted((current or set()) & RECOGNISED_STATE_LABELS)
    if not stale:
        return current is not None
    args = ["gh", "pr", "edit", str(pr_number), "--repo", repo_full_name]
    for label in stale:
        args += ["--remove-label", label]
    ok = _run(args, env=env_for(repo_full_name)).returncode == 0
    log(f"transition: {repo_full_name}#{pr_number} state cleared (removed: {stale}, ok: {ok})")
    return ok


def _clear_issue_state(repo: str, number: int) -> bool:
    """Removes an issue's state labels (a closed waiter's `waiting`): adds nothing. True if none remain."""
    from consumer import issue_state as ist

    current = ist.current_issue_labels(repo, number)
    stale = sorted((current or set()) & RECOGNISED_STATE_LABELS)
    if not stale:
        return current is not None
    ok = ist._run(["gh", "issue", "edit", str(number), "--repo", repo]
                  + [x for label in stale for x in ("--remove-label", label)], env=env_for(repo)).returncode == 0
    log(f"transition: {repo}#{number} state cleared (removed: {stale}, ok: {ok})")
    return ok


def _close_issue(item: Item, _state: str) -> bool:
    """Close the issue, then clear its state labels. True if it was closed."""
    from consumer import issue_state as ist

    env = env_for(item.repo)
    if ist._run(["gh", "issue", "close", str(item.number), "--repo", item.repo], env=env).returncode != 0:
        return False
    from consumer import refused_work

    refused_work.delete(item.repo, item.number)  # the commits a refused push left behind are of no further use
    current = ist.current_issue_labels(item.repo, item.number)
    stale = sorted(RECOGNISED_STATE_LABELS if current is None else current & RECOGNISED_STATE_LABELS)
    if stale:
        ist.log(f"issue_state: {item.repo}#{item.number} closed, cleared {stale}")
        ist._run(["gh", "issue", "edit", str(item.number), "--repo", item.repo]
                 + [x for label in stale for x in ("--remove-label", label)], env=env)
    return True


def retire_labels(item: Item, labels) -> bool:
    """Removes retired labels (the one-shot dependency-label and PR hold-label migrations) from an
    issue or PR; adds nothing. True if the edit succeeded or there was nothing to remove."""
    labels = sorted(set(labels))
    if not labels:
        return True
    args = ["gh", "pr" if item.kind == KIND_PR else "issue", "edit", str(item.number), "--repo", item.repo]
    args += [x for label in labels for x in ("--remove-label", label)]
    ok = _run(args, env=env_for(item.repo)).returncode == 0
    log(f"transition: {item.repo}#{item.number} retired labels {labels} (ok: {ok})")
    return ok


def _clear_epic_state(repo: str, number: int) -> bool:
    """Epic accepted and closed: remove its state label(s), add nothing."""
    removed = sorted(RECOGNISED_STATE_LABELS)
    args = ["gh", "issue", "edit", str(number), "--repo", repo]
    for stale in removed:
        args += ["--remove-label", stale]
    ok = subprocess.run(args, env=env_for(repo), capture_output=True, text=True).returncode == 0
    log(f"epic_state: {repo}#{number} -> cleared (removed: {removed}, ok: {ok})")
    return ok


def _has_condition(item: Item) -> bool:
    """True when the item's fleet record holds a condition that can resolve: `waiting` is written only then."""
    from consumer import waiting  # lazy: waiting imports this module

    rec = waiting.as_unknown(waiting.find_record(item)[1]) or {}
    return bool(rec.get("targets") or rec.get("events") or rec.get("checks") or rec.get("recheck_at"))


def _supersede_stall(item: Item) -> None:
    """This `needs-human` write is newer than any stall escalation recorded on the item. Never blocks the write."""
    from consumer import waiting  # lazy: waiting imports this module

    try:
        waiting.supersede_stall(item)
    except Exception as e:  # noqa: BLE001 -- parking must not fail over the record
        log(f"transition: {item.repo}#{item.number} stall marker not superseded: {e!r}")


def _drop_closed_waits(item: Item) -> None:
    """A closed issue's record keeps no wait condition. Never fails the close."""
    from consumer import waiting  # lazy: waiting imports this module

    try:
        waiting.drop_closed_waits(item)
    except Exception as e:  # noqa: BLE001 -- the issue is closed; the startup pass drops what is left
        log(f"transition: {item.repo}#{item.number} closed, its recorded wait not dropped: {e!r}")


def transition(item: Item, state: str | None, record: Callable[[dict], None] | None = None,
               handoff: bool = True) -> bool:
    """Move `item` to `state`; True if the label was applied (an issue closed, for CLOSED; for
    `state=None` on a PR: the state label is gone). Raises ValueError for an unknown kind or a
    state not in the kind's existing label set. `handoff=False`: an issue written `ready` is not dispatched
    now (its dispatch was deferred, and the redelivery or a later hand-off takes it)."""
    if state == KEEP:  # an outcome that writes no label: the item stays where it is
        if record is not None:
            record({"repo": item.repo, "number": item.number, "kind": item.kind, "state": state, "ok": True})
        return True
    tracks = {
        KIND_ISSUE: (ALL_ISSUE_STATE_LABELS | {CLOSED}, None),
        KIND_PR: (frozenset({STATE_WAITING, STATE_NEEDS_HUMAN}), _write_issue),
        KIND_EPIC: (ALL_ISSUE_STATE_LABELS, _write_issue),
    }
    if state is None and item.kind == KIND_EPIC:
        ok = _clear_epic_state(item.repo, item.number)
        if ok:
            fleet_events.state(item.repo, item.number, item.kind, None)
        if record is not None:
            record({"repo": item.repo, "number": item.number, "kind": item.kind, "state": None, "ok": ok})
        return ok
    if item.kind not in tracks:
        raise ValueError(f"unknown item kind {item.kind!r}; expected one of {sorted(tracks)}")
    allowed, writer = tracks[item.kind]
    # A write that leaves `ready` unchanged dispatches nothing (else it re-fires the hand-off in a loop).
    # Unreadable labels count as a change: the claim's live check still guards the dispatch.
    was_ready = bool(item.kind == KIND_ISSUE and state == "ready" and "ready" in (_labels_of(item) or ()))
    if state is None and item.kind == KIND_PR:
        ok = _clear_state(item.repo, item.number)
    elif state is None and item.kind == KIND_ISSUE:
        ok = _clear_issue_state(item.repo, item.number)
    elif state not in allowed:
        raise ValueError(f"{state!r} is not a {item.kind} state; expected one of {sorted(allowed)}")
    elif state == STATE_WAITING and not _has_condition(item):
        log(f"transition: {item.repo}#{item.number} -> waiting REFUSED: no fleet record with a condition that can resolve")
        ok = False
    else:
        if state == STATE_NEEDS_HUMAN and item.kind != KIND_PR:
            _supersede_stall(item)  # before the label, so no check pass sees the new `needs-human` with an old marker
        ok = (_close_issue if state == CLOSED else writer or _write_issue)(item, state)
    if ok:
        fleet_events.state(item.repo, item.number, item.kind, state)  # for fleet-metrics.json; never raises
    if record is not None:
        record({"repo": item.repo, "number": item.number, "kind": item.kind, "state": state, "ok": ok})
    if ok and handoff and item.kind == KIND_ISSUE and state == "ready" and not was_ready:
        # Dispatch this very issue (never a label search, which lags the write) as a pool task.
        from consumer.poll import dispatch_ready
        dispatch_ready(item.repo, item.number)
    if ok and item.kind == KIND_ISSUE and state == CLOSED:
        _drop_closed_waits(item)
        # A target changed: re-check every item waiting on it (consumer/waiting.py).
        from consumer import waiting
        waiting.recheck_waiters(item.repo, item.number)
    return ok
