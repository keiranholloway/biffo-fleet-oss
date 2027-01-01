"""The poller's worker pool, in a module of its own.

`python consumer/poll.py` makes poll.py the module `__main__`, and `from consumer.poll import ...`
loads a second copy of it. Anything held in poll.py's globals therefore exists twice. The pool lives
here so every copy of poll.py and transition.py sees one object, however the poller is started."""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

from consumer import self_deploy

INTAKE_THREADS = 256  # message handlers and background tasks; the bound on agents is the agent gate


class AgentDeferred(Exception):
    """An agent may not start now (a self-deploy drain, a usage-limit pause, or no disk headroom): the work stays
    queued and its message is left for redelivery."""


class UsageLimited(AgentDeferred):
    """The deferral of a Claude usage limit or a GitHub rate limit (consumer/usage_limit.py): unlike a drain, no
    restart follows, so the handlers that would otherwise record a failure let it through and put back what they had
    changed."""


class RecordUnread(AgentDeferred):
    """The deferral of a failure that could not be recorded (the item's fleet record could not be read): no restart
    follows, so a claim held for the work is put back for the redelivery."""


_local = threading.local()

# Deferred `ready` hand-offs, which have no message to redeliver them: (repo, issue or None for the queue) -> the
# issue numbers that hand-off leaves out.
_handoffs: dict[tuple[str, int | None], frozenset[int]] = {}
_handoffs_lock = threading.Lock()


def remember_handoff(repo: str, only: int | None = None, exclude=()) -> None:
    with _handoffs_lock:
        _handoffs[(repo, only)] = frozenset(exclude)


def handoffs_pending() -> bool:
    with _handoffs_lock:
        return bool(_handoffs)


def take_handoffs() -> dict[tuple[str, int | None], frozenset[int]]:
    with _handoffs_lock:
        taken = dict(_handoffs)
        _handoffs.clear()
        return taken


def deferred_on_this_thread() -> bool:
    return bool(getattr(_local, "deferred", False))


def deferral() -> tuple[type[AgentDeferred], str] | None:
    """Which deferral this thread's message was (the error class and its reason); None when it was not deferred."""
    if not deferred_on_this_thread():
        return None
    return getattr(_local, "error", None) or AgentDeferred, getattr(_local, "reason", "")


def clear_deferred() -> None:
    _local.deferred = False
    _local.error = None
    _local.reason = ""
    _local.on_start = None
    _local.on_cut = []


def on_agent_start(record) -> None:
    """budget.allow() passed: `record()` charges the attempt when this thread's agent actually starts (agent_slot),
    once. A dispatch deferred before its agent starts never calls it, so nothing needs refunding."""
    _local.on_start = record


def on_attempt_cut(mark) -> None:
    """An attempt charged on this thread (budget._start): `mark()` un-charges it if this thread's dispatch is cut
    short by the fleet itself (defer()) before the attempt has an outcome."""
    _local.on_cut = [*getattr(_local, "on_cut", []), mark]


def defer(reason: str, error: type[AgentDeferred] = AgentDeferred):
    """Leaves this thread's message for redelivery (the restarted or resumed poller runs it): raises `error`. An
    attempt this dispatch already charged was cut short by the fleet (drain, pause, headroom guard), not by the work,
    so it is marked a fleet fault and not counted (a run of self-deploys could otherwise spend its budget
    on runs the fleet itself stopped). A crash (OOM, signal) never comes through here, so crash loops stay bounded."""
    _local.deferred = True
    _local.error = error
    _local.reason = reason
    _local.on_start = None
    marks, _local.on_cut = getattr(_local, "on_cut", []), []
    for mark in marks:
        try:
            mark(reason)
        except Exception:  # noqa: BLE001 -- the record is advisory; the deferral must still happen
            pass
    raise error(reason)


def skip_unread(run) -> tuple:
    """run(), the step of one item in a loop over many: (its result, None), or (None, its RecordUnread) so the caller
    goes on to the next item. One item's unreadable record must not stop the others: a record that stays unreadable
    would stop them on every pass. The thread's deferral mark is cleared (it is per item); a caller holding a message
    defers again once its loop is done. Every other deferral (a drain, a usage limit, no disk headroom) holds for all
    items and propagates."""
    try:
        return run(), None
    except RecordUnread as e:
        clear_deferred()
        return None, e


class Dispatcher:
    """Event intake and agent work are separate. Handlers run in an intake pool that is never the
    reason the receive loop stops reading; an agent (agent_slot()) waits for one of `size` agent slots
    (FLEET_MAX_CONCURRENCY), so a full agent pool delays the work, not the reading of events."""

    def __init__(self, size: int):
        self.size = size
        self.pool = ThreadPoolExecutor(max_workers=INTAKE_THREADS)
        self.agents_running = 0
        self.deferred_messages: list = []  # (event source, message) left for redelivery by a drain
        self.cond = threading.Condition()
        self.inflight = 0
        self.running: dict[int, str] = {}  # task id -> what it is, for the drain's timeout log
        self._task_seq = 0
        self.startup_threads: list[threading.Thread] = []  # startup passes: the self-deploy drain waits for them

    def startup_running(self) -> bool:
        """A startup pass still runs (a release's prosecution is lost if the poller exits before its decision)."""
        return any(t.is_alive() for t in self.startup_threads)

    def free(self) -> int:
        with self.cond:
            return self.size - self.agents_running

    def agents_idle(self) -> bool:
        with self.cond:
            return self.agents_running == 0

    def acquire_agent(self, poll_seconds: float = 1.0) -> None:
        """Waits for an agent slot. Raises AgentDeferred at once when a self-deploy is draining or a usage-limit
        pause holds (no new agent starts, even for work already waiting) or the work root's filesystem has
        no headroom."""
        from consumer import tmp_hygiene, usage_limit  # lazy: usage_limit imports this module

        usage_limit.defer_if_held()
        if not self_deploy.restart_requested() and not tmp_hygiene.guard_dispatch():
            defer("disk headroom")
        with self.cond:
            while True:
                if self_deploy.restart_requested():
                    defer("self-deploy draining")
                usage_limit.defer_if_held()
                if self.agents_running < self.size:
                    self.agents_running += 1
                    return
                self.cond.wait(poll_seconds)

    def keep_deferred(self, source, message: dict) -> None:
        """Notes a message left for redelivery. A redelivery replaces its earlier entry (the receipt is newer)."""
        with self.cond:
            self.deferred_messages = [(s, m) for s, m in self.deferred_messages
                                      if m is not message and (m.get("MessageId") is None
                                                               or m.get("MessageId") != message.get("MessageId"))]
            self.deferred_messages.append((source, message))

    def take_deferred(self) -> list:
        with self.cond:
            taken, self.deferred_messages = self.deferred_messages, []
            return taken

    def release_agent(self) -> None:
        with self.cond:
            self.agents_running -= 1
            self.cond.notify_all()

    def submit(self, fn, *args, **kwargs):
        with self.cond:
            self.inflight += 1
            self._task_seq += 1
            task_id = self._task_seq
            self.running[task_id] = f"{getattr(fn, '__name__', fn)} args={args!r}"[:300]

        def wrapped():
            _local.on_start = None  # a pooled thread never charges an earlier task's attempt
            _local.on_cut = []  # nor un-charges one
            try:
                return fn(*args, **kwargs)
            finally:
                with self.cond:
                    self.inflight -= 1
                    self.running.pop(task_id, None)
                    self.cond.notify_all()

        return self.pool.submit(wrapped)

    def running_summary(self) -> str:
        with self.cond:
            return "; ".join(self.running.values()) or "(startup passes)"

    def drain(self, wait: bool = True) -> None:
        """Shuts the pool down. wait=False (the drain's time limit passed with work still running) returns at once;
        the stuck threads are abandoned and die with the process."""
        self.pool.shutdown(wait=wait)


_DISPATCHER: Dispatcher | None = None


def get_dispatcher() -> Dispatcher | None:
    return _DISPATCHER


def set_dispatcher(dispatcher: Dispatcher | None) -> None:
    global _DISPATCHER
    _DISPATCHER = dispatcher


def restart_if_due() -> bool:
    """Asks for a waiting release's restart when it is due (self_deploy.restart_if_due). Idle means no agent runs and
    no startup pass is between two agents; with no worker pool in this process nothing can be running."""
    d = _DISPATCHER
    return self_deploy.restart_if_due(d is None or (d.agents_idle() and not d.startup_running()))


def submit_background(fn, *args, **kwargs) -> None:
    """Runs fn as its own work item in the poller's worker pool. Outside the poller (the
    cron sweep, tests) there is no pool and it runs inline. Never raises."""
    d = _DISPATCHER
    if d is None:
        fn(*args, **kwargs)
        return
    if self_deploy.restart_requested():
        # Draining for a self-deploy: starting new agent work (the ready hand-off, claim_next_ready,
        # a PR dispatch) would keep the pool from ever going idle. Startup recovery picks it up.
        extra = " ".join(f"{k}={v!r}" for k, v in kwargs.items() if k in ("context", "only"))
        print(f"poll: self-deploy draining, deferred new work {getattr(fn, '__name__', fn)}"
              f" args={args!r} {extra}".rstrip(), flush=True)
        return

    def guarded():
        try:
            fn(*args, **kwargs)
        except Exception as e:
            print(f"poll: background task {getattr(fn, '__name__', fn)} failed: {e!r}", flush=True)

    d.submit(guarded)


class work_slot:
    """Context manager around one heavy step (an agent, or a dependency install): takes one of the poller's
    FLEET_MAX_CONCURRENCY slots (no Dispatcher, no gate). Raises AgentDeferred when it may not start. Never
    nest it: with every slot held, the inner wait would never end."""

    def __enter__(self):
        self.d = _DISPATCHER
        if self.d is not None:
            self.d.acquire_agent()
        return self

    def __exit__(self, *exc):
        if self.d is not None:
            self.d.release_agent()
        return False


class agent_slot(work_slot):
    """A work_slot around starting one agent, which is also when its attempt is charged."""

    def __enter__(self):
        super().__enter__()
        record, _local.on_start = getattr(_local, "on_start", None), None
        if record is not None:  # the agent starts: its attempt is charged now (budget.allow() recorded nothing)
            try:
                record()
            except BaseException:  # not started (an attempt that could not be charged defers): free the slot
                self.__exit__(None, None, None)
                raise
        return self
