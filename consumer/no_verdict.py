"""What follows an agent run that ended without a verdict (ADR-0020 Amendment 2, B1): a run killed at its time
limit or memory cap, one that produced no output, or one with no verdict line has judged nothing.

`after_no_verdict()` is the one place that decides what happens next:

* the first such run on an input is retried once, with more time where the repo's limit allows (run_timeout());
* the second waits on one reused fleet-gap issue (ADR-0020 A1.2). It never goes to `needs-human`;
* a deferral (a draining poller) ran nothing: it is not a failed run and is not counted.

The count lives in the item's fleet record, so a poller restart keeps it:
`no_verdict: {<agent>: {input, runs, gap, seen}}`. The process also keeps the entries it counted (_SEEN), so a record
that cannot be read back never makes a later run the first one again. Once the retry is used up the agent is not
launched on that input again: a wait that could not be recorded is recorded later without a run
(held_without_a_run(), which settle() and dispatch.prosecute_pr() ask before every launch). The count starts again
when `input` changes (for a PR, its head), when the gap the item waited on has closed, when what GitHub holds of the
run's inputs has changed (read_inputs(): `seen`, read before the first run), or when a later run reaches a verdict
(forget(); for the prosecutor, dispatch.prosecute_pr() calls it). A change to those inputs also ends the wait on the
gap (reopen_changed()): the entry is marked `changed`, its gap no longer holds the item (is_released()) and the step
is run once, as when the gap closes. waiting.recheck() looks for one, so an owner comment, an edited body and every
check pass do; so does every launch.

The prosecutor's second run for a SURVIVES-INCOMPLETE verdict's missing remaining scope is counted under its own
key, SCOPE_RERUN: the retry's first run reaches that verdict again, which clears the prosecutor's count but not
this one. A verdict of that second run, or any verdict but SURVIVES-INCOMPLETE, clears it.

Every agent uses it. The prosecutor's run is routed by decide._no_progress(), which re-dispatches the PR. Every
other agent run goes through settle() (settle_unattached() for a run on no item), which retries it in place and
hands the caller `Settled.waiting` when the item now waits: the caller returns it and routes nothing itself
(consumer/test_no_verdict_guard.py). When the gap closes the item's next step is the run that got no verdict
(resume_step()). The one exception is the closer of an epic with milestones, whether the completion check runs it
(epic.check_epic_completion()) or a stalled wait's release, an owner comment or a spent timed wait does
(epic.run_counted_epic_closure()): its `input` is a fingerprint (epic.closer_inputs()), so epic.py counts and
routes its own run, and settle() only runs it once (`counted_by_caller`). A closer run settle() counted on an epic
with no milestones is left to its resume step: neither of those runs the closer while its gap is open. A verifier's
or decider's run on an epic with milestones is resumed by that closer too, which drops the gap a changed input
released. While such a run still holds the epic on an open gap, the closer is not run, although an earlier closer
entry may name the same gap (held_by_another()).
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import Callable
from typing import NamedTuple

from consumer import fleet_events, pool, run_item
from consumer import retry as retry_path
from consumer.dispatch import (
    AGENT_TIMEOUT_CEILING_SECONDS,
    AgentMemoryExceeded,
    agent_timeout_for,
)
from consumer.transition import Item

Target = tuple[str, int]

TIMEOUT = "timeout"
MEMORY_KILL = "memory kill"
NO_OUTPUT = "no output"
NO_VERDICT_LINE = "no verdict line"
CAUSES = (TIMEOUT, MEMORY_KILL, NO_OUTPUT, NO_VERDICT_LINE)
DEFERRED = "deferred"  # pool.AgentDeferred (a draining poller): no run ended, so not one of CAUSES

RETRY = "retry"
RETRIED = "retried once"  # Routed.detail of a RETRY: what a caller joins the retry's own outcome to
WAIT = "wait"
NOT_COUNTED = "not counted"

# The agent types (.claude/agents/).
AGENTS = (
    "prosecutor",
    "closer",
    "implementer",
    "builder",
    "rebaser",
    "triage",
    "planner",
    "decider",
    "verifier",
)
# The count's key for the prosecutor's remaining-scope re-prosecution (decide.decide()): not an agent type.
SCOPE_RERUN = "prosecutor-scope"
# How an outcome string says the item now waits on a fleet gap. Not "NONE": callers route that.
WAITING_PREFIX = "NO_VERDICT:"
ALREADY_HELD = "already waiting on fleet gap"

# The step an issue or epic takes when its gap closes, kept in the entry as `resume`. None: the ordinary release
# (an issue to `ready`, a PR re-dispatched, an epic's completion check).
RESUME_CLOSER = "closer"
RESUME_TRIAGE = "triage"
# Triage, after a closer run with no verdict in closure.check_issue_closure(quiet=True): the owner-only item's check
# (owner_only.hold(), which triage reaches). Older records also hold it for the check of a newly opened issue.
RESUME_INTAKE = "intake"
RESUME_PLANNER = "planner"
RESUME_DECIDER = "decider"  # the step that needed the decision

GAP_TITLE = "FLEET FAULT (High): an agent run ends without a verdict twice"


class Routed(NamedTuple):
    action: str  # RETRY | WAIT | NOT_COUNTED
    detail: str


class Settled(NamedTuple):
    value: object  # what the last run returned
    waiting: str | None = (
        None  # set: no verdict twice, the item waits; return this and route nothing
    )


# The entries this process counted, by (repo, number, agent). A failed record read says nothing about the count.
_SEEN: dict[tuple[str, int, str], dict] = {}
# The cause of the last run counted, for a wait recorded after that run (held_without_a_run()).
_CAUSE: dict[tuple[str, int, str], str] = {}
# (input key, inputs) read as a run was launched (_read_at_launch()), for the entry that counts its retry.
_LAUNCHED: dict[tuple[str, int, str], tuple[str, dict]] = {}


def _seen_key(item: Item, agent: str) -> tuple[str, int, str]:
    return item.repo.lower(), int(item.number), agent


def reset() -> None:
    """Drops the counts held in memory, as a poller restart does."""
    _SEEN.clear()
    _CAUSE.clear()
    _LAUNCHED.clear()


def log(msg: str) -> None:
    print(msg, flush=True)


def waited(outcome: object) -> bool:
    """True when `outcome` says the item now waits on a fleet gap after two runs without a verdict."""
    return isinstance(outcome, str) and WAITING_PREFIX in outcome


def input_key(*parts: object) -> str:
    """Names what a run judged, from the texts it was given."""
    joined = "\0".join(str(p or "") for p in parts)
    return hashlib.sha256(joined.encode()).hexdigest()[:16]


def _without_token(value) -> bool:
    return value[0] is None


def cause_of_kill(error: subprocess.TimeoutExpired) -> str:
    """The cause of a run that dispatch.run_bounded() killed."""
    return MEMORY_KILL if isinstance(error, AgentMemoryExceeded) else TIMEOUT


def read_inputs(item: Item, record: dict | None) -> dict | None:
    """What GitHub holds of the inputs an agent judges on `item`, as {"sha", "closed"}: `sha` fingerprints a PR's
    head, the head of its base branch (for an issue or epic: of the default branch), the title and body of the item
    (and of the issue a PR references) and the owner's comments on them; `closed` names the blockers in `record`
    (its targets other than a no-verdict gap) that are met. Only GitHub's own state goes in, so a poller restart
    never changes it. None when any of it cannot be read. Never raises."""
    # lazy: waiting imports transition, which imports decide
    from consumer import waiting
    from consumer.issue_ref import find_referenced_issue
    from consumer.owner_comments import (
        fetch_raw_comments,
        fleet_bot_login,
        is_owner_comment,
    )

    repo = item.repo

    def read(path: str) -> dict:
        data = waiting._gh_json(repo, ["api", f"repos/{repo}/{path}"])
        if not isinstance(data, dict):
            raise LookupError(f"{repo}/{path} could not be read")
        return data

    try:
        parts: list = []
        numbers = [item.number]
        ref = "HEAD"
        if item.kind == "pr":
            pr = read(f"pulls/{item.number}")
            head, ref = pr["head"], pr["base"]["ref"]
            parts += [head["sha"], pr.get("title"), pr.get("body")]
            linked = find_referenced_issue(pr.get("body"), head.get("ref"))
            if linked is not None:
                numbers.append(linked)
                issue = read(f"issues/{linked}")
                parts += [issue.get("title"), issue.get("body")]
        else:
            issue = read(f"issues/{item.number}")
            parts += [issue.get("title"), issue.get("body")]
        parts.append(read(f"commits/{ref}")["sha"])
        bot = fleet_bot_login(repo)
        for number in numbers:
            comments = fetch_raw_comments(repo, number)
            if comments is None:
                return None
            parts.append(
                [
                    [c.get("id"), c.get("body")]
                    for c in comments
                    if is_owner_comment(c, bot)
                ]
            )
        gaps = gap_targets(record)
        closed = sorted(
            f"{r}#{n}".lower()
            for r, n in (record or {}).get("targets") or []
            if (r, n) not in gaps and waiting.is_met((r, n), repo)
        )
    except Exception as e:  # noqa: BLE001 -- unread inputs are never a change
        log(f"no_verdict: could not read the inputs of {repo}#{item.number}: {e!r}")
        return None
    return {"sha": input_key(*(json.dumps(p) for p in parts)), "closed": closed}


def _changed(seen: dict, now: dict) -> bool:
    """A blocker that left the record is no change; one that closed since is."""
    return seen.get("sha") != now["sha"] or bool(
        set(now["closed"]) - set(seen.get("closed") or [])
    )


def _counted_by_epic(item: Item, agent: str, entry: dict) -> bool:
    """An entry epic.py counts, under its own fingerprint of these inputs (epic.closer_inputs()): the only closer
    entry on an issue or epic with no resume step."""
    return agent == "closer" and item.kind != "pr" and not entry.get("resume")


def _held_agents(item: Item, record: dict) -> list[str]:
    """The agents whose runs without a verdict hold the item at a gap its record waits on."""
    from consumer.capability_gap import FLEET_REPO

    targets = {(r.lower(), n) for r, n in record.get("targets") or []}
    return [
        agent
        for agent, entry in (record.get("no_verdict") or {}).items()
        if _runs(entry) >= 2 and (FLEET_REPO.lower(), entry.get("gap")) in targets
    ]


def waits_on_a_gap(item: Item):
    """True when the item's record waits on a gap after two runs without a verdict. COULD_NOT_READ when the record
    could not be read: never "does not wait" (the caller defers)."""
    from consumer import waiting
    from consumer.reads import COULD_NOT_READ

    record = waiting.find_record(item)[1]
    if record is COULD_NOT_READ:
        return COULD_NOT_READ
    return bool(_held_agents(item, waiting.as_unknown(record) or {}))


def is_released(record: dict | None, target: Target) -> bool:
    """True for a no-verdict gap that no longer holds the item although it is open: the inputs changed
    (reopen_changed()) and no other agent's runs still wait on it."""
    from consumer.capability_gap import FLEET_REPO

    entries = ((record or {}).get("no_verdict") or {}).values()
    if (record or {}).get("retry_gap") == target[1] or target[
        0
    ].lower() != FLEET_REPO.lower():
        return False
    named = [e for e in entries if e.get("gap") == target[1]]
    return any(e.get("changed") for e in named) and not any(
        _runs(e) >= 2 and not e.get("changed") for e in named
    )


def reopen_changed(item: Item, record: dict) -> dict:
    """Ends each wait of the item on a no-verdict gap whose inputs changed since the runs that led to it: the count
    starts again and the gap no longer holds the item (is_released()). An entry recorded without its inputs takes
    the current ones, so only a later change counts. Returns the record as it then reads. Never raises."""
    from consumer import waiting
    from consumer.capability_gap import FLEET_REPO

    try:
        entries = {a: dict(e) for a, e in (record.get("no_verdict") or {}).items()}
        held = [
            a
            for a in _held_agents(item, record)
            if not _counted_by_epic(item, a, entries[a])
        ]
        now = read_inputs(item, record) if held else None
        if now is None:
            return record
        changed, dirty = [], False
        for agent in held:
            entry = entries[agent]
            if not entry.get("seen"):
                entry["seen"], dirty = now, True
            elif _changed(entry["seen"], now):
                entries[agent] = {
                    k: entry[k] for k in ("gap", "resume", "trigger") if k in entry
                } | {"changed": True}
                changed.append(agent)
        if not (changed or dirty):
            return record
        after = {**record, "no_verdict": entries}
        # The `issue_closed` hold wait_on(until_closed=True) put on a released gap goes with it.
        released = {
            ("issue_closed", (_gap_ref(n),))
            for r, n in record.get("targets") or []
            if is_released(after, (r, n))
        }
        checks = [c for c in record.get("checks") or [] if c not in released]
        if "checks" in record:
            after["checks"] = checks
        if not waiting.update_record(
            item, no_verdict=entries, **({"checks": checks} if released else {})
        ):
            log(
                f"no_verdict: {item.repo}#{item.number} could not record that its inputs changed"
            )
            return record
        for agent in changed:
            _SEEN.pop(_seen_key(item, agent), None)
            _CAUSE.pop(_seen_key(item, agent), None)
            log(
                f"no_verdict: {item.repo}#{item.number} the {agent}'s inputs changed, "
                f"its wait on {FLEET_REPO}#{entries[agent]['gap']} ends"
            )
        return after
    except Exception as e:  # noqa: BLE001 -- the item stays held; the next re-check looks again
        log(
            f"no_verdict: could not look for changed inputs on {item.repo}#{item.number}: {e!r}"
        )
        return record


def _counted(
    item: Item, agent: str, input_key: str
) -> tuple[dict | None, dict, dict | None]:
    """(the record's `no_verdict` field, the agent's entry for its runs without a verdict on this input, by the
    record or by what this process counted, whichever counts more; {} when neither counts any, and the record). The
    field and the record are None when the record could not be read: the entry is then the process's own. An entry
    whose gap has closed, or whose runs judged inputs that have since changed, counts nothing."""
    # lazy: waiting imports transition, which imports decide
    from consumer import reports, waiting
    from consumer.capability_gap import FLEET_REPO

    comment_id, found = waiting.find_record(item)
    record = (
        None
        if comment_id is waiting.COULD_NOT_READ
        else waiting.as_unknown(found) or {}
    )
    entries = None if record is None else dict(record.get("no_verdict") or {})
    seen = _SEEN.get(_seen_key(item, agent)) or {}
    live = []
    for entry in (seen, (entries or {}).get(agent) or {}):
        if entry.get("input") != input_key:
            continue
        # A gap recorded under a removed fleet repo is not read, so its runs still count (held_without_a_run()).
        if entry.get("gap") and reports.named(FLEET_REPO, f"reading fleet gap #{entry['gap']}"):
            gap = waiting.read_target((FLEET_REPO, int(entry["gap"])))
            # The blocker closed: a changed input. Only this entry ended: the other may count later runs.
            if isinstance(gap, dict) and gap.get("state") == "closed":
                if entry is seen:
                    _SEEN.pop(_seen_key(item, agent), None)
                continue
        if _runs(entry) >= 2 and entry.get("seen"):
            now = read_inputs(item, record)
            if now is not None and _changed(entry["seen"], now):
                if entry is seen:
                    _SEEN.pop(_seen_key(item, agent), None)
                continue
        live.append(entry)
    return entries, max(live, key=_runs, default={}), record


def _runs(entry: dict) -> int:
    return int(entry.get("runs") or 0)


def runs_on(item: Item, agent: str, input_key: str) -> int:
    """The agent's runs without a verdict on this input so far; 0 once the gap the item waited on has closed."""
    return _runs(_counted(item, agent, input_key.lower())[1])


def _read_at_launch(
    item: Item, agent: str, input_key: str, runs: int, record: dict | None
) -> None:
    """Reads the inputs (read_inputs()) the first run on `input_key` starts from. Its retry keeps them, since it may
    carry the same brief: what changed while the first one ran is then still a change."""
    key = _seen_key(item, agent)
    if runs and _LAUNCHED.get(key, ("",))[0] == input_key:
        return
    _LAUNCHED.pop(key, None)
    inputs = read_inputs(item, record)
    if inputs:
        _LAUNCHED[key] = input_key, inputs


def held_without_a_run(
    item: Item, agent: str, input_key: str, resume: str | None = None
) -> str | None:
    """None: the agent may run on this input. Otherwise its one retry there is used up, so it is not launched:
    the wait on the fleet gap is recorded now and the WAITING_PREFIX outcome returned. Raises pool.AgentDeferred
    while that wait cannot be recorded. A gap recorded under a fleet repo that has since been removed cannot be
    waited on: the item is parked (_wait_on_gap())."""
    from consumer import reports, waiting
    from consumer.capability_gap import FLEET_REPO

    entries, entry, record = _counted(item, agent, input_key.lower())
    if record and _held_agents(
        item, record
    ):  # a changed input ends the wait before the launch it allows
        reopen_changed(item, record)
        entries, entry, record = _counted(item, agent, input_key.lower())
    if _runs(entry) < 2:
        _read_at_launch(item, agent, input_key.lower(), _runs(entry), record)
        return None
    if entries is None:
        pool.defer("no-verdict wait not recorded: the record could not be read", pool.RecordUnread)
    if entry.get("gap") and reports.named(FLEET_REPO, f"reading fleet gap #{entry['gap']}"):
        gap = waiting.read_target((FLEET_REPO, int(entry["gap"])))
        # Unread, or closed since it was counted: the redelivery reads it again before anything is filed.
        if gap is waiting.COULD_NOT_READ or (
            isinstance(gap, dict) and gap.get("state") == "closed"
        ):
            pool.defer("no-verdict wait not recorded: its gap's state is not settled")
    gap = entry.get("gap")
    waits = {(r.lower(), n) for r, n in (record or {}).get("targets") or []}
    if gap and not entry.get("changed") and (FLEET_REPO.lower(), gap) in waits \
            and (not resume or entry.get("resume") == resume):
        # The wait is already recorded: filing again would comment on the gap on every pass.
        return (f"{WAITING_PREFIX} the {agent} ended without a verdict twice, {ALREADY_HELD} "
                f"{FLEET_REPO}#{gap}")
    key = _seen_key(item, agent)
    entry = dict(entry)
    if resume:
        entry["resume"] = resume
    entries[agent] = _SEEN[key] = entry
    cause = _CAUSE.get(key, NO_VERDICT_LINE)
    gap_ref = _wait_on_gap(item, agent, cause, entries)
    on = gap_ref if gap_ref == reports.PARKED else f"waiting on fleet gap {gap_ref}"
    return f"{WAITING_PREFIX} the {agent} ended without a verdict twice ({cause}), {on}"


def entry_of(record: dict | None, agent: str) -> tuple[dict, Target | None]:
    """(the agent's `no_verdict` entry in a fleet record, the gap it names as a wait target or None)."""
    from consumer.capability_gap import FLEET_REPO

    entry = ((record or {}).get("no_verdict") or {}).get(agent) or {}
    return entry, (FLEET_REPO, int(entry["gap"])) if entry.get("gap") else None


def forget(item: Item, agent: str) -> None:
    """The agent reached a verdict: its runs without one no longer count, and no step resumes them. A gap the
    record still holds as a target stays named (`gap`, alone): a gap no entry names reads as a milestone. A record
    that cannot be read or written keeps the clear on the retry path."""
    _SEEN.pop(_seen_key(item, agent), None)
    _CAUSE.pop(_seen_key(item, agent), None)
    _LAUNCHED.pop(_seen_key(item, agent), None)
    if not _forget_entry(item, agent):
        retry_path.keep(item, {"kind": "forget", "agent": agent},
                        f"the {agent}'s runs without a verdict could not be forgotten")


def _forget_entry(item: Item, agent: str) -> bool:
    """forget()'s write. False when the record could not be read or written."""
    from consumer import waiting
    from consumer.capability_gap import FLEET_REPO

    comment_id, found = waiting.find_record(item)
    if comment_id is waiting.COULD_NOT_READ:  # not "nothing counted"
        return False
    record = waiting.as_unknown(found) or {}
    entries = dict(record.get("no_verdict") or {})
    entry = entries.pop(agent, None)
    if entry is None:
        return True
    held = {(r.lower(), n) for r, n in record.get("targets") or []}
    kept = [
        int(entry[k])
        for k in ("gap", "ended")
        if entry.get(k) and (FLEET_REPO.lower(), int(entry[k])) in held
    ]
    if kept:
        entries[agent] = {"gap": kept[0]} | (
            {"changed": True} if entry.get("changed") else {}
        )
    if entries.get(agent) == entry:  # no count left to clear
        return True
    return waiting.update_record(item, no_verdict=entries)


def write_kept(item: Item, write: dict) -> bool:
    """Makes a write this module left on the retry path (waiting.write_kept())."""
    if write["kind"] == "forget":
        return _forget_entry(item, write["agent"])
    return _set_resume(item, write["agent"], write["resume"], write["ended"])


def forget_after_verdict(item: Item, agent: str) -> None:
    """forget() for a run that has just reached its verdict. Never raises: bookkeeping must not lose it."""
    try:
        forget(item, agent)
    except Exception as e:  # noqa: BLE001
        log(
            f"no_verdict: could not clear the {agent}'s runs on {item.repo}#{item.number}: {e!r}"
        )


def run_timeout(item: Item, agent: str, input_key: str) -> int:
    """The wall-clock cap for the agent's next run: the repo's own, raised to AGENT_TIMEOUT_CEILING_SECONDS for
    a run that follows one without a verdict on the same input. Never raises."""
    base = agent_timeout_for(item.repo)
    try:
        if runs_on(item, agent, input_key):
            return max(base, AGENT_TIMEOUT_CEILING_SECONDS)
    except Exception as e:  # noqa: BLE001 -- an unreadable record only costs the extra time
        log(
            f"no_verdict: could not read the record of {item.repo}#{item.number}: {e!r}"
        )
    return base


def after_no_verdict(
    item: Item,
    agent: str,
    cause: str,
    input_key: str,
    retry: Callable[[], object],
    resume: str | None = None,
) -> Routed:
    """Routes a run of `agent` on `item` that ended without a verdict for `cause` (one of CAUSES, or DEFERRED).
    `input_key` names what the run judged (a PR's head); `retry` runs the agent's step again; `resume` is the
    step the item takes when a wait recorded here ends (resume_step()). Raises pool.AgentDeferred when neither a
    retry nor a wait can be recorded: the work is left for redelivery."""
    if cause == DEFERRED:
        return Routed(NOT_COUNTED, "the run was deferred, not failed")
    if cause not in CAUSES:
        raise ValueError(f"unknown no-verdict cause: {cause!r}")
    from consumer import waiting

    input_key = input_key.lower()
    entries, counted, record = _counted(item, agent, input_key)
    runs = _runs(counted) + 1
    _CAUSE[_seen_key(item, agent)] = cause
    # A forget still to be written is of runs before this one: made after it, it would erase this count.
    retry_path.drop_kept(item, lambda w: w.get("kind") == "forget" and w.get("agent") == agent)
    entry = {"input": input_key, "runs": runs}
    if resume:
        entry["resume"] = resume
    if agent == "closer" and run_item.current_trigger():  # a resumed retry keeps it (resume_step())
        entry["trigger"] = run_item.current_trigger()
    if runs >= 2:
        launched, inputs = _LAUNCHED.pop(_seen_key(item, agent), ("", None))
        inputs = inputs if launched == input_key else counted.get("seen")
        if inputs:
            entry["seen"] = inputs
    # A gap released by a changed input is still among the targets: the new count keeps naming it.
    prior = (entries or {}).get(agent) or {}
    if prior.get("changed") and prior.get("gap") in {
        n for _, n in record.get("targets") or []
    }:
        entry["gap"] = prior["gap"]
        if runs == 1:
            entry["changed"] = True
    if entries is None:
        # Nothing is written or waited on: a record built on nothing would drop the other agents' entries. The
        # run is counted in this process, which keeps the gap it knows of so that gap closing still ends the count.
        seen = _SEEN.get(_seen_key(item, agent)) or {}
        if seen.get("input") == input_key and seen.get("gap"):
            entry["gap"] = seen["gap"]
        _SEEN[_seen_key(item, agent)] = entry
        pool.defer("no-verdict run not recorded: the record could not be read", pool.RecordUnread)
    entries[agent] = entry
    _SEEN[_seen_key(item, agent)] = entry  # _wait_on_gap() adds `gap` to it
    recorded = waiting.update_record(item, no_verdict=entries)
    # A run that cannot be counted is not retried: the retries would never end.
    if runs == 1 and recorded:
        log(
            f"no_verdict: {item.repo}#{item.number} {agent} ended without a verdict ({cause}), retrying once"
        )
        # The run just ended is the one retried: its spend is `retried`, joined to the event by its run id.
        fleet_events.run(agent, fleet_events.RETRIED, item.repo, item.number,
                         run_id=run_item.last_run_id(item.repo, item.number, agent))
        retry()
        return Routed(RETRY, RETRIED)
    gap = _wait_on_gap(item, agent, cause, entries)
    from consumer import reports

    return Routed(WAIT, gap if gap == reports.PARKED else f"waiting on fleet gap {gap}")


def settle(
    item: Item,
    agent: str,
    key: str,
    launch: Callable[[int, dict], object],
    missing: Callable[[object], bool] = _without_token,
    resume: str | None = None,
    counted_by_caller: int | None = None,
    unrun: object = (None, ""),
) -> Settled:
    """Runs `agent` on `item` and applies the rule to a run without a verdict; a verdict clears the agent's count
    (forget()). `launch(timeout, result)` runs the agent once and returns its value; result["cause"] (one of CAUSES,
    or DEFERRED) names why there is no verdict. `missing(value)` is true for a value with no verdict (by default a
    (token, ...) with no token): such a run with no named cause had no verdict line. A DEFERRED run is returned to
    the caller as it is. With the retry on `key` already used up the agent is not launched (held_without_a_run()):
    the item waits and the value is `unrun`, shaped like launch()'s with no verdict. `counted_by_caller` is the
    wall-clock cap of a run whose caller counts and routes it (the epic completion check): it runs once and its value
    is returned as it is."""
    with run_item.working_on(item.repo, item.number):  # the runs launched here are for this item (run_item)
        return _settle(item, agent, key, launch, missing, resume, counted_by_caller, unrun)


def _settle(item, agent, key, launch, missing, resume, counted_by_caller, unrun) -> Settled:
    if counted_by_caller is not None:
        return Settled(launch(counted_by_caller, {}))
    while True:
        held = held_without_a_run(item, agent, key, resume)
        if held:
            return Settled(unrun, held)
        result: dict = {}
        value = launch(run_timeout(item, agent, key), result)
        cause = result.get("cause") or (NO_VERDICT_LINE if missing(value) else None)
        if cause is None:
            forget_after_verdict(item, agent)
            return Settled(value)
        # The retry is this loop's next turn.
        routed = after_no_verdict(item, agent, cause, key, lambda: None, resume)
        if routed.action == NOT_COUNTED:
            return Settled(value)
        if routed.action == WAIT:
            return Settled(
                value,
                f"{WAITING_PREFIX} the {agent} ended without a verdict twice ({cause}), {routed.detail}",
            )


def settle_unattached(
    repo: str,
    agent: str,
    subject: str,
    launch: Callable[[int, dict], object],
    missing: Callable[[object], bool],
) -> Settled:
    """settle() for a run on no issue or PR (a deploy diagnosis, named by `subject`): one retry, then the same
    fleet gap is filed (or found). There is no item to wait on it. With no `[repos] fleet` there is nowhere to
    file it: the fault is logged and the message finished, since a redelivery would only run the agent again."""
    from consumer.capability_gap import FLEET_REPO

    timeout = agent_timeout_for(repo)
    for attempt in (1, 2):
        result: dict = {}
        value = launch(timeout, result)
        cause = result.get("cause") or (NO_VERDICT_LINE if missing(value) else None)
        if cause is None or cause == DEFERRED:
            return Settled(value)
        if attempt == 1:
            log(
                f"no_verdict: {subject}: the {agent} ended without a verdict ({cause}), retrying once"
            )
            fleet_events.run(agent, fleet_events.RETRIED)
            timeout = max(timeout, AGENT_TIMEOUT_CEILING_SECONDS)
    if not FLEET_REPO:
        detail = "no `[repos] fleet` is set to file the fault in"
        log(f"no_verdict: {subject}: {GAP_TITLE}: the {agent} ({cause}), {detail}")
        return Settled(
            value,
            f"{WAITING_PREFIX} the {agent} ended without a verdict twice ({cause}), {detail}",
        )
    gap = _file_gap(GAP_TITLE, subject, agent, cause, instance=None)
    if gap is None:
        pool.defer("no-verdict gap not filed")
    detail = f"fleet gap {_gap_ref(gap)}"
    log(
        f"no_verdict: {subject}: the {agent} ended without a verdict again ({cause}), {detail}"
    )
    return Settled(
        value,
        f"{WAITING_PREFIX} the {agent} ended without a verdict twice ({cause}), {detail}",
    )


def gap_targets(record: dict | None) -> set[tuple[str, int]]:
    """The gap issues a record's no-verdict entries wait on (or `ended`: waited on, with the step that followed
    still to run), and the one its spent retries wait on (retry.py): waits that are not the item's own work."""
    from consumer.capability_gap import FLEET_REPO

    entries = ((record or {}).get("no_verdict") or {}).values()
    own = (record or {}).get("retry_gap")
    return {
        (FLEET_REPO, int(e[k])) for e in entries for k in ("gap", "ended") if e.get(k)
    } | ({(FLEET_REPO, own)} if own else set())


def resume_step(item: Item, record: dict, epic: bool) -> Callable[[], str] | None:
    """The step of an issue or epic whose wait on a no-verdict gap has ended: the run that got no verdict, once.
    None when the ordinary release applies. An epic's closer entry is forgotten once its step has completed."""
    from consumer.capability_gap import FLEET_REPO

    met = {(r.lower(), n) for r, n in record.get("targets") or []}
    for agent, entry in (record.get("no_verdict") or {}).items():
        resume = entry.get("resume")
        gap = entry.get("gap") or entry.get("ended")
        if not resume or (FLEET_REPO.lower(), gap) not in met:
            continue
        if epic and resume in (RESUME_CLOSER, RESUME_DECIDER):
            from consumer.epic import has_milestones

            if has_milestones(item.repo, item.number):
                continue  # the epic completion check runs its closer
            if resume == RESUME_DECIDER:
                resume = RESUME_PLANNER

        def step(agent=agent, resume=resume, gap=gap, trigger=entry.get("trigger")) -> str:
            if not _set_resume(item, agent, None):  # run with the step still recorded, it would run again
                pool.defer(f"{item.repo}#{item.number}: the {agent}'s resume step could not be taken", pool.RecordUnread)
            try:
                outcome = _run_resume(item, resume, trigger)
            except pool.AgentDeferred:
                # The deferred run may follow a counted one, whose entry names no gap: `ended` keeps the step.
                if not _set_resume(item, agent, resume, ended=gap):
                    retry_path.keep(item, {"kind": "resume", "agent": agent, "resume": resume, "ended": gap},
                               f"the {agent}'s resume step could not be put back")
                raise
            if waited(outcome):  # a new gap wait replaces the ended one
                _drop_ended_gap(item, (FLEET_REPO, gap))
            if epic and agent == "closer":
                _retire_closer(item, outcome, (FLEET_REPO, gap))
            return outcome

        return step
    return None


def _set_resume(
    item: Item, agent: str, resume: str | None, ended: int | None = None
) -> bool:
    """Records (or removes) the step the agent's entry resumes with. False when it could not be read or written."""
    from consumer import waiting

    comment_id, record = waiting.find_record(item)
    if (
        comment_id is waiting.COULD_NOT_READ
    ):  # the other agents' entries are unknown: nothing is written
        log(
            f"no_verdict: {item.repo}#{item.number} could not record the {agent}'s resume step"
        )
        return False
    entries = dict((record or {}).get("no_verdict") or {})
    # A verdict inside the resumed step may have dropped the entry; a step still to run (`ended`) restores it.
    if agent not in entries and not ended:
        return True
    entries[agent] = {k: v for k, v in entries.get(agent, {}).items() if k != "resume"}
    if resume:
        entries[agent]["resume"] = resume
    if ended and not entries[agent].get("gap"):
        entries[agent]["ended"] = ended
    return waiting.update_record(item, no_verdict=entries)


def _retire_closer(item: Item, outcome: str, ended: Target) -> None:
    """After the resumed step of an epic's closer entry: unless the closer now waits on a new gap, or never ran,
    its entry and the ended gap wait go. Left there, the entry would read to the completion check as a counted run
    on changed inputs, and it would run the closer again past the checks that run left pending."""
    from consumer import waiting
    from consumer.closure import CLOSURE_NOT_READ

    comment_id, record = waiting.find_record(item)
    if (
        comment_id is waiting.COULD_NOT_READ
    ):  # whether the closer now waits on a new gap is unknown
        log(
            f"no_verdict: {item.repo}#{item.number} could not retire the closer's entry"
        )
        return
    gap = entry_of(record, "closer")[1]
    if outcome == CLOSURE_NOT_READ or waited(outcome) or gap not in (None, ended):
        return
    # The entry stays if the target does: a gap no entry names reads as a milestone.
    if _drop_ended_gap(item, ended):
        forget(item, "closer")


def _drop_ended_gap(item: Item, target: Target) -> bool:
    """Left in the record, a gap no entry names any more would read as a milestone (epic.has_milestones())."""
    from consumer import waiting

    comment_id, rec = waiting.find_record(item)
    if comment_id is not waiting.COULD_NOT_READ and _waits_again(rec, target):
        return (
            False  # released by a changed input while open, and waited on again since
        )
    # The reason to keep is unknown when the record could not be read.
    dropped = comment_id is not waiting.COULD_NOT_READ and waiting.drop_target_wait(
        item, target, (rec or {}).get("reason", "")
    )
    if not dropped:
        log(f"no_verdict: {item.repo}#{item.number} could not drop the ended gap wait")
    return dropped


def _waits_again(record: dict | None, target: Target, but: str | None = None) -> bool:
    """True when runs without a verdict, of any agent other than `but`, hold the item at `target`, a gap that is
    still open."""
    from consumer import waiting

    entries = ((waiting.as_unknown(record) or {}).get("no_verdict") or {}).items()
    if not any(
        agent != but
        and _runs(e) >= 2
        and e.get("gap") == target[1]
        and not e.get("changed")
        for agent, e in entries
    ):
        return False
    info = waiting.read_target(target)
    if info is waiting.COULD_NOT_READ:  # the wait is kept: an ended-gap wait is never dropped over a target that was not read
        return True
    return isinstance(info, dict) and info.get("state") == "open"


def held_by_another(record: dict | None, target: Target) -> bool:
    """True while another agent's runs without a verdict on unchanged inputs wait on `target`, an open no-verdict
    gap: it is then not the epic closer's own ended wait, whatever the closer's entry still names (forget())."""
    from consumer.capability_gap import FLEET_REPO

    return target[0].lower() == FLEET_REPO.lower() and _waits_again(
        record, target, but="closer"
    )


def _run_resume(item: Item, resume: str, trigger: str | None = None) -> str:
    from consumer.closure import fetch_issue, recheck_closure
    from consumer.escalate import _default_branch

    if resume == RESUME_CLOSER:
        return recheck_closure(item.repo, item.number, trigger=trigger)
    issue = fetch_issue(item.repo, item.number)
    branch = _default_branch(item.repo)
    if issue is None or not branch:
        pool.defer("no-verdict resume: the issue could not be read")
    title, body = issue.get("title") or "", issue.get("body") or ""
    if resume == RESUME_PLANNER:
        from consumer.epic import dispatch_planner, find_latest_plan_comment
        from consumer.owner_comments import owner_input, trusted_comments

        amendment = ""
        if find_latest_plan_comment(item.repo, item.number) is not None:
            newest = trusted_comments(owner_input(item).comments, owners=True)[-1:]
            amendment = "".join(c.get("body") or "" for c in newest)
        return dispatch_planner(
            item.repo, item.number, title, body, branch, amendment=amendment
        )
    from consumer.owner_only import is_owner_only
    from consumer.triage import check_ready_for_triage

    if resume == RESUME_INTAKE and not is_owner_only(body):
        forget_after_verdict(item, "closer")  # no closer runs before triage here, so nothing else clears its count
    return check_ready_for_triage(item.repo, item.number, title, body, branch)


def _gap_ref(gap: int) -> str:
    from consumer.capability_gap import FLEET_REPO

    return f"{FLEET_REPO}#{gap}"


def _file_gap(
    title: str, where: str, agent: str, cause: str, instance: str | None
) -> int | None:
    """Finds or files the open gap issue called `title`. The item (`instance`) is named as leaving `needs-human`,
    which a waiting item already has: closing the gap never depends on the item that waits on it closing or
    moving."""
    from consumer import capability_gap

    body = (
        f"{capability_gap.CAPABILITY_MARKER}\n\nAn agent run ended without a verdict (timeout, memory kill, no "
        "output or no verdict line), and so did its one retry. Nothing was judged, so this is a gap in the "
        "fleet, not a choice for the owner. Items hitting it wait on this issue and are released when it "
        f"closes.\n\nFirst seen: the {agent}, {cause}, on {where} (see its comments).\n\n"
        "### Done-when\n- [ ] The cause of the missing verdict is fixed in the fleet and covered by a test. "
        "This does not require any item waiting on this issue to close or move first."
    )
    return capability_gap.file_capability_gap(title, body, instance=instance)


def _wait_on_gap(item: Item, agent: str, cause: str, entries: dict) -> str:
    """Puts the item at `waiting` on the gap issue and returns its `owner/repo#N`. When the shared gap itself
    waits on this item (the item is the PR that fixes it), the item gets a gap of its own, so neither waits on
    the other."""
    from consumer import reports, waiting
    from consumer.capability_gap import FLEET_REPO

    me = (item.repo, item.number)
    where = f"{item.repo}#{item.number}"
    if not FLEET_REPO:
        if reports.park_without_fleet_repo(item, f"the {agent} ended without a verdict twice ({cause})"):
            return reports.PARKED
        pool.defer("no-verdict fault not recorded on the item")
    gap = _file_gap(GAP_TITLE, where, agent, cause, where)
    # The item is the shared gap itself, or the shared gap waits on it.
    if gap is not None and (
        (FLEET_REPO, gap) == me or waiting.reaches((FLEET_REPO, gap), me)
    ):
        gap = _file_gap(f"{GAP_TITLE} ({where})", where, agent, cause, where)
    if gap is not None:
        entries[agent]["gap"] = gap
        entries[agent].pop("changed", None)
    # No wait without the entry that names its gap: a gap no entry names reads as a milestone.
    if gap is not None and waiting.update_record(item, no_verdict=entries):
        # Refusals are taken here: a refused wait must not become `needs-human`.
        refusals: list[str] = []
        ok = waiting.wait_on(
            item,
            [(FLEET_REPO, gap)],
            f"{agent} ended without a verdict twice ({cause})",
            on_refusal=refusals.append,
            until_closed=True,
        )
        if ok and not refusals:
            log(
                f"no_verdict: {item.repo}#{item.number} {agent} ended without a verdict again ({cause}), "
                f"waiting on {FLEET_REPO}#{gap}"
            )
            return f"{FLEET_REPO}#{gap}"
    log(
        f"no_verdict: {item.repo}#{item.number} the wait on a fleet gap could not be recorded, left for redelivery"
    )
    pool.defer("no-verdict wait not recorded")
