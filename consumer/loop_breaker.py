"""Loop breaker: one item re-dispatched again and again at the same head must not hold a lease forever.

On 2026-10-12 biffo-fleet PR 731 cycled 110 times at one head inside one `dispatch_pr` holder; each cycle reused
its verdict, so no agent ran and no budget attempt was spent, and the holder blocked a self-deploy drain.

Dispatches are counted in memory per (repo, item, head) over a rolling hour. Past MAX_DISPATCHES the item goes to
`needs-human` through the failure path (escalate.fail). A new head is a new key; an owner comment (or other
progress, budget.latest_progress) after the window's first dispatch resets the count. No new state: constants only."""
from __future__ import annotations

import threading
import time

from consumer import pool

MAX_DISPATCHES = 10  # dispatches of one item at one head within WINDOW_SECONDS
WINDOW_SECONDS = 3600.0

_lock = threading.Lock()
_state: dict[tuple[str, int, str], dict] = {}
_last_decision: dict[tuple[str, int, str], str] = {}


def _key(repo: str, number: int, kind: str) -> tuple[str, int, str]:
    return (repo, int(number), kind)


def reset() -> None:
    with _lock:
        _state.clear()
        _last_decision.clear()


def note_decision(repo: str, number: int, kind: str, line: str) -> None:
    with _lock:
        _last_decision[_key(repo, number, kind)] = line


def count(repo: str, number: int, kind: str, head: str, now: float | None = None) -> int:
    """Records one dispatch of the item at `head` and returns how many fall in the rolling hour at that head. A
    different head starts the count again."""
    now = time.time() if now is None else now
    k, head = _key(repo, number, kind), (head or "").lower()
    with _lock:
        st = _state.get(k)
        if st is None or st["head"] != head:
            st = _state[k] = {"head": head, "times": []}
        st["times"] = [t for t in st["times"] if now - t < WINDOW_SECONDS]
        st["times"].append(now)
        return len(st["times"])


def uncount(repo: str, number: int, kind: str) -> None:
    """Takes back the item's newest counted dispatch: the fleet itself cut it short, so it was no loop."""
    with _lock:
        st = _state.get(_key(repo, number, kind))
        if st and st["times"]:
            st["times"].pop()
            if not st["times"]:
                del _state[_key(repo, number, kind)]


def _progress_since(repo: str, number: int, kind: str, since: float):
    """Owner progress since `since`; COULD_NOT_READ when it could not be read (never "no progress")."""
    from consumer import budget
    from consumer.reads import COULD_NOT_READ

    try:
        at = budget.latest_progress(repo, number, kind)
    except Exception:  # noqa: BLE001
        return COULD_NOT_READ
    if at is COULD_NOT_READ:
        return COULD_NOT_READ
    return at is not None and at.timestamp() > since


def tripped(repo: str, number: int, kind: str, head: str, now: float | None = None) -> int | None:
    """Counts one dispatch; returns the count when it is past MAX_DISPATCHES with no owner progress since the
    window began, else None. Owner progress clears the count."""
    n = count(repo, number, kind, head, now)
    if n <= MAX_DISPATCHES:
        return None
    k = _key(repo, number, kind)
    with _lock:
        first = min(_state[k]["times"])
    progress = _progress_since(repo, number, kind, first)
    if progress is not True and progress is not False:  # unreadable: the dispatch is left for redelivery, count kept
        from consumer import pool

        pool.defer(f"{repo}#{number}: its progress could not be read, so whether it loops is unknown",
                   pool.RecordUnread)
    if progress:
        with _lock:
            _state[k] = {"head": (head or "").lower(), "times": [first if now is None else now]}
        return None
    return n


def escalate(repo: str, number: int, kind: str, head: str, n: int) -> bool:
    """Sends the item to needs-human through the existing failure path. Never raises, except pool.AgentDeferred
    (pool.UsageLimited included) from that path: the item is not parked, and the caller leaves it to be redelivered."""
    try:
        from consumer.escalate import fail
        from consumer.transition import Item

        with _lock:
            last = _last_decision.get(_key(repo, number, kind), "")
        cause = f"re-dispatched {n} times at {(head or '')[:8]} without progress"
        detail = f"The {'PR' if kind == 'pr' else 'issue'} was {cause} within the last hour."
        if last:
            detail += f"\n\nLast decision: {last}"
        return fail(Item(repo, number, kind), "loop-breaker", "LOOP", cause, detail)
    except pool.AgentDeferred:
        raise
    except Exception as e:  # noqa: BLE001
        print(f"loop-breaker: could not park {repo}#{number}: {e!r}", flush=True)
        return False
