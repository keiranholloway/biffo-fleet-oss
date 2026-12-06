"""Issue-state labels -- the derived, disposable cache ADR-0019 (old estate) requires: one
mutually-exclusive state label per issue, read live from GitHub every time, never a second
store competing with anything else. There is no journal in biffo-fleet to compete with --
that is the honest reading of
ADR-0019's actual principle (one authority per fact), not just its specific journal-based
mechanism for achieving it.

Structurally identical to consumer/decide.py's set_hold_label()/ALL_HOLD_LABELS, applied to
issues instead of PRs -- reuses the exact stale-label-removal pattern already proven there.
"""
from __future__ import annotations

import json
import os
import subprocess

from consumer import lease
from consumer.credentials import env_for


def log(msg: str) -> None:
    print(msg, flush=True)

STATE_READY = "ready"
# NOT bare "in-progress": that label already exists on the template repo as the OLD fleet's own
# lease marker -- dispatch-supervised.py actively SETS it, and stale_claims.py actively REAPS
# stale ones. Reusing the same name would let the old fleet's automation (paused now, but not
# guaranteed to stay paused) remove biffo-fleet-v2's own claim mid-implementation, or dispatch
# its own builder concurrently against the same issue. This was observed while
# onboarding, not assumed.
STATE_IN_PROGRESS = "fleet-in-progress"
# The label this state carried before the "v2" was dropped. Never written: recognised on read (so an item
# still carrying it is in progress) and removed on the next transition. startup migration renames it per repo.
OLD_IN_PROGRESS = "fleet-v2-in-progress"
IN_PROGRESS_LABELS = frozenset({STATE_IN_PROGRESS, OLD_IN_PROGRESS})
STATE_NEEDS_HUMAN = "needs-human"
STATE_WAITING = "waiting"  # the item waits on a condition, then its next step runs; both are its fleet-record comment
ALL_ISSUE_STATE_LABELS = frozenset({
    STATE_READY,
    STATE_IN_PROGRESS,
    STATE_NEEDS_HUMAN,
    STATE_WAITING,
})
# Every state label an item may carry on GitHub today: the current set plus the pre-rename in-progress label.
RECOGNISED_STATE_LABELS = ALL_ISSUE_STATE_LABELS | {OLD_IN_PROGRESS}


def is_in_progress(labels) -> bool:
    """True if `labels` carries the in-progress label, under its current or its pre-rename name."""
    return bool(IN_PROGRESS_LABELS & set(labels or ()))


def _run(args: list[str], env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, env=env, capture_output=True, text=True)


def current_issue_labels(repo_full_name: str, issue_number: int) -> set[str] | None:
    result = _run(
        ["gh", "issue", "view", str(issue_number), "--repo", repo_full_name, "--json", "labels", "--jq", "[.labels[].name]"],
        env=env_for(repo_full_name),
    )
    if result.returncode != 0:
        return None
    try:
        return set(json.loads(result.stdout))
    except json.JSONDecodeError:
        return None


def current_issue_view(repo_full_name: str, issue_number: int) -> tuple[bool, set[str]] | None:
    """(is_closed, labels) read together in one live call, or None if unreadable. Callers that act
    on an issue use this so a closed issue is never released, claimed or answered."""
    result = _run(
        ["gh", "issue", "view", str(issue_number), "--repo", repo_full_name, "--json", "state,labels"],
        env=env_for(repo_full_name),
    )
    if result.returncode != 0:
        return None
    try:
        data = json.loads(result.stdout)
        return str(data["state"]).upper() == "CLOSED", {l["name"] for l in data["labels"]}
    except (json.JSONDecodeError, KeyError, TypeError):
        return None


DEFAULT_MAX_IN_PROGRESS_PER_REPO = 3


def max_in_progress_per_repo() -> int:
    """FLEET_MAX_IN_PROGRESS_PER_REPO (default 3). Invalid or < 1 values fall back to the default."""
    try:
        value = int(os.environ.get("FLEET_MAX_IN_PROGRESS_PER_REPO", ""))
    except ValueError:
        return DEFAULT_MAX_IN_PROGRESS_PER_REPO
    return value if value >= 1 else DEFAULT_MAX_IN_PROGRESS_PER_REPO


def in_progress_issue_numbers(repo_full_name: str) -> set[int] | None:
    """Numbers of the open issues in this repo that are in progress (under either label name), or None
    if unreadable."""
    numbers: set[int] = set()
    for label in sorted(IN_PROGRESS_LABELS):
        result = _run(
            ["gh", "issue", "list", "--repo", repo_full_name, "--state", "open", "--label", label,
             "--limit", "100", "--json", "number"],
            env=env_for(repo_full_name),
        )
        if result.returncode != 0:
            return None
        try:
            numbers.update(int(row["number"]) for row in json.loads(result.stdout))
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            return None
    return numbers


def in_progress_count(repo_full_name: str) -> int | None:
    """Number of open issues in this repo in progress, or None if unreadable."""
    numbers = in_progress_issue_numbers(repo_full_name)
    return None if numbers is None else len(numbers)


def repo_at_capacity(repo_full_name: str) -> bool:
    """True if the repo already has FLEET_MAX_IN_PROGRESS_PER_REPO issues in progress. Fails
    CLOSED (True) if the count can't be read -- a false "busy" only delays one dispatch, a
    false "not busy" risks exceeding the cap."""
    count = in_progress_count(repo_full_name)
    return count is None or count >= max_in_progress_per_repo()


def claim_ready_issue(repo_full_name: str, issue_number: int) -> bool:
    """The claim step. The caller holds the issue's lease (lease.issue_lease); this re-reads the issue's
    labels live and claims only if it still carries `ready` -- so a stale list (the sweep)
    racing the poller cannot claim the same issue twice. Also refuses at the per-repo cap
    (FLEET_MAX_IN_PROGRESS_PER_REPO); a per-repo lock makes count-then-claim atomic across
    threads/processes. Flips ready -> in-progress immediately, before any LLM call.
    """
    from consumer import retry
    from consumer.transition import Item

    if retry.holds_wait(Item(repo_full_name, issue_number)):
        log(f"claim_ready_issue: {repo_full_name}#{issue_number} not claimed, its wait is still to be written")
        return False
    safe = repo_full_name.replace("/", "__")
    view = current_issue_view(repo_full_name, issue_number)
    if view is None:
        log(f"claim_ready_issue: {repo_full_name}#{issue_number} not claimed, labels unreadable")
        return False
    closed, labels = view
    if closed:
        log(f"claim_ready_issue: {repo_full_name}#{issue_number} not claimed, issue is closed (labels: {sorted(labels)})")
        return False
    if STATE_READY not in labels:
        log(f"claim_ready_issue: {repo_full_name}#{issue_number} not claimed, no longer `{STATE_READY}` (labels: {sorted(labels)})")
        return False
    with lease.hold(f"repo-{safe}", wait=True):
        if repo_at_capacity(repo_full_name):
            log(f"claim_ready_issue: {repo_full_name}#{issue_number} not claimed, repo at in-progress cap ({max_in_progress_per_repo()}) or count unreadable")
            return False
        from consumer import budget

        allowed = budget.allow(repo_full_name, issue_number, "implementer")
        if allowed is budget.COULD_NOT_READ:  # left `ready` for the next claim: one item never stops the others
            log(f"claim_ready_issue: {repo_full_name}#{issue_number} not claimed, its record could not be read")
            return False
        if not allowed:
            log(f"claim_ready_issue: {repo_full_name}#{issue_number} not claimed, recheck budget spent")
            return False
        from consumer.transition import transition

        claimed = transition(Item(repo_full_name, issue_number), STATE_IN_PROGRESS)
        if not claimed:
            # allow() registered a deferred charge; no agent works this unclaimed issue, so drop it.
            from consumer import pool

            pool.on_agent_start(None)
        return claimed
