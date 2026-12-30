"""The one retry path for an item the fleet could not read, or could not write back.

A step that failed that way is noted here (failed()) and run again by the next check pass (waiting.check_pass()),
whether it first failed there, at the startup re-check or on an event. Each item gets `[retries] per_item` retries
(config.toml). Past that cap it waits on one reused fleet-gap issue (ADR-0020 A1.2): never `needs-human`, and no
decider runs. When the item's record cannot be read or written then, nothing is written over it and its labels
stay: the gap issue names the item, and the step is not retried until that gap closes (or the poller restarts).

A fault in the fleet's own bookkeeping that running the step again cannot change (a refused wait, a PR left with no
state, a budget spent on attempts that all succeeded) goes straight to the end of this path (fault()): it waits on
its own reused gap. It is the fleet's to fix, so it is never the owner's decision either.

While a GitHub rate-limit pause holds (usage_limit.github_holds()) a failure is the quota's, not the item's: it is
noted but not counted, and a fault is not filed (no gap can be listed or filed then either). The item's step runs
again after the pause: a PR from the resume, an issue (sent into the flow again if it has no state) and every
noted step from the check pass.

The entries are held in memory: after a restart the startup re-check finds the `waiting` items again. No listing
finds an issue whose pending triage an author check held up (`intake`): those entries are also saved in the state
directory and read back after a restart.

A record write that did not happen, and that nothing else would make again, is kept here too (keep(): data, applied
by waiting.write_kept()) and written by the next check pass, counted against the same cap. Kept writes are saved with
the `intake` entries: the fleet's own deferral for a self-deploy is followed by a restart. While a wait is kept
(holds_wait()) its item is neither claimed, released nor re-checked on what its record holds now. An opened one takes the gap wait past the cap like any other item. A body
edit's keeps its labels (the issue was already parked, and nothing here may park it again): the gap names it, and it
is checked again once that gap closes.
"""

from __future__ import annotations

import json
import os
import re
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass, field

from consumer import config, lease, usage_limit
from consumer.transition import Item

GAP_TITLE = "FLEET FAULT (High): the fleet cannot read or write an item after its retries"
FAULT_GAP_TITLE = "FLEET FAULT (Standard): the fleet's own bookkeeping left an item with no next step"
_BODIES = {
    GAP_TITLE: "The fleet could not read or write an item, and its retries are used up.",
    FAULT_GAP_TITLE: "The fleet's own bookkeeping left an item with no next step (a wait it could not record, a PR "
                     "left with no state, a budget spent on attempts that all succeeded), and running the step again "
                     "would change nothing.",
}
INTAKE_FILE = "pending-intake.json"  # in the state directory: the entries with an `intake`
OPENED = "opened"
EDITED = "edited"


@dataclass
class Retry:
    why: str = ""
    failures: int = 0
    noted: int = 0  # times schedule() or failed() registered it: how attempt() tells a run that succeeded
    spent: bool = False  # past the cap and not (yet) recorded as waiting on its gap
    gap: int | None = None
    stateless: bool = False  # a target other items wait on, with no state, whose triage read failed
    spent_mark: dict | None = None  # a woken spent timed wait's marker, still to be put back
    lost_wait: dict | None = None  # a released PR's wait, still to be put back
    # A triage held up by an author check: {"event": OPENED} or {"event": EDITED, "editors": [login, ...]}.
    intake: dict | None = None
    title: str = GAP_TITLE  # the reused gap it waits on past the cap
    writes: list = field(default_factory=list)  # record writes still to be made (keep()), oldest first
    step: bool = False  # a step of the item's is to be run again (schedule()); False: it holds only `writes`


_WAITS = ("wait", "restore")  # the kinds of kept write that record a wait


_items: dict[tuple[str, int, str], Retry] = {}
_lock = threading.RLock()
_loaded = False


def log(msg: str) -> None:
    print(msg, flush=True)


def cap() -> int:
    return config.get().item_retries


def _key(item: Item) -> tuple[str, int, str]:
    return item.repo.lower(), item.number, item.kind


def _load() -> None:
    """Reads the saved entries, once per process."""
    global _loaded
    with _lock:
        if _loaded:
            return
        _loaded = True
        path = lease.state_dir() / INTAKE_FILE
        try:
            for row in json.loads(path.read_text()):
                key = (row.pop("repo"), row.pop("number"), row.pop("kind"))
                _items.setdefault(key, Retry(**row))
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as e:
            log(f"retry: the saved pending checks could not be read from {path}: {e!r}")


def _save() -> None:
    """Writes the entries with an `intake` or kept writes; no file when there are none. Never raises."""
    with _lock:
        rows = [
            {"repo": repo, "number": number, "kind": kind, **asdict(entry)}
            for (repo, number, kind), entry in list(_items.items())
            if entry.intake or entry.writes
        ]
        path = lease.state_dir() / INTAKE_FILE
        try:
            if not rows:
                path.unlink(missing_ok=True)
                return
            path.parent.mkdir(parents=True, exist_ok=True)
            temp = path.with_suffix(".tmp")
            temp.write_text(json.dumps(rows))
            os.replace(temp, path)
        except OSError as e:
            log(f"retry: the pending checks could not be saved to {path}: {e!r}")


def get(item: Item) -> Retry | None:
    _load()
    return _items.get(_key(item))


def done(item: Item) -> None:
    """The item's step succeeded: its entry goes. Writes still to be made stay (only making them ends them)."""
    _load()
    with _lock:
        entry = _items.get(_key(item))
        if entry is None:
            return
        saved = bool(entry.intake or entry.writes)
        if entry.writes:
            entry.step = entry.stateless = False
            entry.spent_mark = entry.lost_wait = entry.intake = None
        else:
            del _items[_key(item)]
    if saved:
        _save()


def restart() -> None:
    """Forgets what is held in memory, as a restarted poller does (tests)."""
    global _loaded
    with _lock:
        _items.clear()
        _loaded = False


def reset() -> None:
    """Forgets every entry, the saved ones too (tests)."""
    (lease.state_dir() / INTAKE_FILE).unlink(missing_ok=True)
    restart()


def pending(repo: str) -> list[tuple[Item, Retry]]:
    _load()
    return [(Item(repo, number, kind), entry) for (r, number, kind), entry in list(_items.items()) if r == repo.lower()]


def _merged(old: dict | None, new: dict | None) -> dict | None:
    """Two body edits waiting for their author check: either editor's write access re-triages. An `opened` and a
    `labeled` one of one issue: either the author or whoever added the intake label may be the one trusted."""
    if old and new and old["event"] == new["event"] == OPENED:
        editors = list(dict.fromkeys([*old.get("editors", []), *new.get("editors", [])]))
        if not editors:
            return new
        author = any(e.get("author") or not e.get("editors") for e in (old, new))
        return {"event": OPENED, "editors": editors, **({"author": True} if author else {})}
    if old and new and old["event"] == new["event"] == EDITED:
        return {"event": EDITED, "editors": list(dict.fromkeys([*old["editors"], *new["editors"]]))}
    return new or old


def schedule(
    item: Item,
    why: str,
    *,
    stateless: bool = False,
    spent_mark: dict | None = None,
    lost_wait: dict | None = None,
    intake: dict | None = None,
) -> Retry:
    """The next check pass runs the item's step again. Nothing is counted: for a step the fleet deferred itself."""
    _load()
    with _lock:
        entry = _items.setdefault(_key(item), Retry())
        entry.why, entry.noted, entry.step = why, entry.noted + 1, True
        entry.stateless = entry.stateless or stateless
        entry.spent_mark = spent_mark or entry.spent_mark
        entry.lost_wait = lost_wait or entry.lost_wait
        entry.intake = _merged(entry.intake, intake)
    if entry.intake:
        _save()
    return entry


def failed(item: Item, why: str, **what) -> Retry:
    """schedule() for a step that failed: counted. The failure after the item's last retry moves it to the gap wait.
    The returned entry's `spent` says the cap is passed."""
    return _count(item, schedule(item, why, **what), why)


def _count(item: Item, entry: Retry, why: str) -> Retry:
    """One more failure of the entry's item; past the cap it moves to the gap wait."""
    if entry.spent:
        return entry  # already at its gap: filed once
    if usage_limit.github_holds():
        log(f"retry: {item.repo}#{item.number} {why}: not counted, a GitHub rate-limit pause holds: "
            "run again at a later check pass")
        return entry
    entry.failures += 1
    if entry.failures > cap():
        entry.spent = True
        _wait_on_gap(item, entry)
    else:
        log(f"retry: {item.repo}#{item.number} {why}: retry {entry.failures} of {cap()} at a later check pass")
    if entry.intake or entry.writes:
        _save()
    return entry


def keep(item: Item, write: dict, why: str) -> None:
    """A record write that did not happen: kept (JSON-able data, waiting.write_kept()) for the next check pass.
    Nothing is counted until it fails there."""
    _load()
    with _lock:
        entry = _items.setdefault(_key(item), Retry())
        entry.why = entry.why or why
        entry.writes.append(write)
    log(f"retry: {item.repo}#{item.number} {why}: kept, written at a later check pass")
    _save()


def kept(item: Item) -> list[dict]:
    """The item's writes still to be made, oldest first."""
    entry = get(item)
    return list(entry.writes) if entry else []


def holds_wait(item: Item) -> bool:
    """A wait of the item's is still to be written: its record does not yet say what it waits on."""
    return any(w.get("kind") in _WAITS for w in kept(item))


def drop_kept(item: Item, unwanted: Callable[[dict], bool]) -> None:
    """Forgets the kept writes `unwanted` accepts: made meanwhile, or superseded."""
    _load()
    with _lock:
        entry = _items.get(_key(item))
        if entry is None or not entry.writes:
            return
        left = [w for w in entry.writes if not unwanted(w)]
        if len(left) == len(entry.writes):
            return
        entry.writes = left
        _discard_if_empty(item, entry)
    _save()


def _discard_if_empty(item: Item, entry: Retry) -> None:
    if not (entry.writes or entry.step or entry.intake or entry.spent) and _items.get(_key(item)) is entry:
        del _items[_key(item)]


def flush(item: Item, count: bool = False) -> bool:
    """Makes the item's kept writes, oldest first, stopping at one that still cannot be made. `count`: that failure
    counts against the item's retries. True when none is left. Never raises."""
    from consumer import waiting  # lazy: waiting imports this module

    entry = get(item)
    if entry is None or not entry.writes:
        return True
    for write in list(entry.writes):
        with _lock:
            if write not in entry.writes:  # made along with an earlier one
                continue
            at = entry.writes.index(write)
            entry.writes.pop(at)  # taken first: making it may re-check the item, which comes back here
        try:
            made = waiting.write_kept(item, write)
        except Exception as e:  # noqa: BLE001 -- still kept
            log(f"retry: {item.repo}#{item.number} a kept write raised: {e!r}")
            made = False
        if not made:
            with _lock:
                entry = _items.setdefault(_key(item), entry)
                entry.writes.insert(min(at, len(entry.writes)), write)
            if count:
                _count(item, entry, "a kept record write failed again")
            _save()
            return False
    with _lock:
        _discard_if_empty(item, entry)
    _save()
    return not kept(item)


def flush_repo(repo: str) -> None:
    """For the check pass: makes the kept writes of the repo's items that are not past their cap."""
    for item, entry in pending(repo):
        if entry.writes and not entry.spent:
            flush(item, count=True)


def fault(item: Item, why: str) -> bool:
    """A fault in the fleet's own bookkeeping that a retry cannot change: the item waits on the reused fault gap
    now, keeping its other conditions and its next step; no decider runs and nothing is put to the owner. True when
    that wait is recorded; otherwise the item is left as it is and the check pass files or records it later. During
    a GitHub rate-limit pause nothing is filed: the step runs again after it (False)."""
    if usage_limit.github_holds():
        schedule(item, why, stateless=item.kind == "issue")
        if item.kind == "pr":
            usage_limit.remember_pr(item.repo, item.number)
        log(f"retry: {item.repo}#{item.number} {why}: no fault filed, a GitHub rate-limit pause holds: "
            "run again after it")
        return False
    entry = schedule(item, why)
    if entry.gap is None:
        entry.title = FAULT_GAP_TITLE
    entry.spent = True
    return _wait_on_gap(item, entry)


def attempt(item: Item, run: Callable[[], str]) -> str:
    """Runs one re-check of the item. One that returns without noting a failure succeeded: its entry goes."""
    entry = get(item)
    noted = entry.noted if entry else 0
    outcome = run()
    if entry is not None and get(item) is entry and entry.noted == noted:
        done(item)
    return outcome


def revisit(repo: str) -> None:
    """For the check pass, over the repo's items past the cap: a gap that could not be filed is filed now, and one
    that has closed gives its item fresh retries. The failed step itself is not run here."""
    from consumer import waiting  # lazy: waiting imports this module
    from consumer.capability_gap import FLEET_REPO

    for item, entry in pending(repo):
        if not entry.spent:
            continue
        if entry.gap is None:
            _wait_on_gap(item, entry)
            continue
        info = waiting.read_target((FLEET_REPO, entry.gap))
        if info is not waiting.COULD_NOT_READ and isinstance(info, dict) and info["state"] == "closed":
            entry.spent, entry.gap, entry.failures = False, None, 0
            if entry.intake:
                _save()


def _file(title: str, item: Item, why: str) -> int | None:
    """Finds or files the open gap issue `title`, naming the item."""
    from consumer import capability_gap
    from consumer.issue_state import STATE_READY
    from consumer.transition import transition

    ref = f"{item.repo}#{item.number}"
    body = (
        f"{capability_gap.CAPABILITY_MARKER}\n\n{_BODIES.get(re.sub(r" \([^()]*\)$", "", title), _BODIES[GAP_TITLE])} "
        "This is a gap in the fleet, not a choice for the owner. Items that can be written wait on this issue and "
        "are released when it closes; one that cannot is named here and left as it is.\n\n"
        f"First seen on {ref}: {why}.\n\n"
        "### Done-when\n- [ ] The cause is fixed in the fleet and covered by a test. "
        "This does not require any item waiting on this issue to close or move first."
    )
    created: list[int] = []
    gap = capability_gap.file_capability_gap(title, body, instance=ref, filed=created)
    if gap is not None and created:
        transition(Item(capability_gap.FLEET_REPO, gap), STATE_READY)
    return gap


def _wait_on_gap(item: Item, entry: Retry) -> bool:
    """Files the gap (once per entry) and records the item as waiting on it, which ends the entry (writes still kept
    for it are tried once more, and stay if they fail). True when that wait is recorded. Never raises."""
    from consumer import reports, waiting
    from consumer.capability_gap import FLEET_REPO

    ref = f"{item.repo}#{item.number}"
    me = (item.repo, item.number)
    try:
        if not FLEET_REPO:
            if not reports.park_without_fleet_repo(item, entry.why):
                return False
            flush(item)
            done(item)
            return True
        if entry.gap is None:
            gap = _file(entry.title, item, entry.why)
            # The item is the shared gap, or the shared gap waits on it: it gets its own, so neither waits on the other.
            if gap is not None and ((FLEET_REPO, gap) == me or waiting.reaches((FLEET_REPO, gap), me)):
                gap = _file(f"{entry.title} ({ref})", item, entry.why)
            if gap is None:
                log(f"retry: {ref} retries spent, but the fleet gap could not be filed: filed at a later check pass")
                return False
            entry.gap = gap
            if entry.intake:
                _save()
        if entry.intake and entry.intake["event"] == EDITED:
            log(
                f"retry: {ref} retries spent ({entry.why}): named on fleet gap {FLEET_REPO}#{entry.gap}, its labels "
                "stay, checked again once that closes"
            )
            return False
        if waiting.record_gap_wait(item, entry):
            log(f"retry: {ref} retries spent ({entry.why}): waiting on fleet gap {FLEET_REPO}#{entry.gap}")
            flush(item)
            done(item)
            return True
    except Exception as e:  # noqa: BLE001 -- the item is left as it is
        log(f"retry: {ref} could not be made to wait on a fleet gap: {e!r}")
        return False
    log(
        f"retry: {ref} retries spent ({entry.why}) and its wait on {FLEET_REPO}#{entry.gap} could not be recorded: "
        "left as it is, named on the gap, not retried until it closes"
    )
    return False
