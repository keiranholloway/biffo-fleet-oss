"""Which item an agent run is for, and which run it is, so a run's cost can be told per issue (`item_usage` in
fleet-metrics.json, consumer/fleet_metrics.py).

The fleet knows the item for certain where it starts a run, so the run is tagged then and nothing is guessed later:

* working_on(repo, number) sets the current item for the code inside the block (a ContextVar, as
  run_journal._ON_EPIC is: one per worker thread, nothing to pass through the runner call sites). Entered where the
  poller works an item: no_verdict.settle() (every agent but the prosecutor) and dispatch.prosecute_pr().
* dispatch.run_bounded() reads current() for each agent run, makes a run id (new_run_id()) and passes both to the
  runner subprocess in the environment (tag_env()). usage.build_record() reads them back (from_env()), and the `run`
  event run_bounded() writes carries the same three fields, so the two records can be joined on `run_id`.
* run_bounded() also passes the run's wall-clock deadline (tag_deadline(), the moment its timeout kills it), which
  the runner states in the agent's system prompt: an agent told only "wait with a foreground command" slept toward
  a scheduled run past its own kill time, twice, and ended with no verdict (biffo-fleet#1329).
* A run the fleet retries after no verdict is noted again as `retried`, from no_verdict.after_no_verdict(), which
  runs after the run ended and may be outside the block: last_run_id() names the run it retries.

* A closer run is also tagged with what triggered it (biffo-fleet#1548): one of TRIGGERS, set by triggered_by()
  around the run and carried in the same way, so it reaches the usage record. A run tagged with none, or with a value
  outside the set, is counted as unknown.

The variables are not FLEET_* names: those are the fleet's bounded knobs (fleet-bounds.yml). Repo names and numbers only
-- the records are published to a public bucket. Nothing here raises.
"""
from __future__ import annotations

import contextlib
import threading
import time
import uuid
from collections.abc import Mapping
from contextvars import ContextVar

ENV_REPO = "BIFFO_RUN_REPO"
ENV_NUMBER = "BIFFO_RUN_NUMBER"
ENV_RUN_ID = "BIFFO_RUN_ID"
ENV_DEADLINE = "BIFFO_RUN_DEADLINE"  # epoch seconds at which run_bounded()'s timeout kills the run
ENV_TRIGGER = "BIFFO_RUN_TRIGGER"

# What a closer run was started by. Published in fleet-metrics.json, so only these fixed names are ever recorded.
MERGE = "after_merge"
LOOKS_DONE = "triage_looks_done"
ALREADY_DONE = "implementer_already_done"
MET_WAIT = "met_wait"
TIMED_RECHECK = "timed_recheck"
LATER_GREEN = "later_green_run"
VERIFIER = "verifier"
OWNER_COMMENT = "owner_comment"
EPIC_COMPLETION = "epic_completion"
OWNER_ONLY = "owner_only"
DEPLOY_DIAGNOSIS = "deploy_diagnosis"
BROKEN_REVIEW = "broken_verdict_review"  # the second opinion on a prosecutor BROKEN
TRIGGERS = frozenset({MERGE, LOOKS_DONE, ALREADY_DONE, MET_WAIT, TIMED_RECHECK, LATER_GREEN, VERIFIER, OWNER_COMMENT,
                      EPIC_COMPLETION, OWNER_ONLY, DEPLOY_DIAGNOSIS,
                      BROKEN_REVIEW})

_ITEM: ContextVar[tuple[str, int] | None] = ContextVar("run_item", default=None)
_TRIGGER: ContextVar[str | None] = ContextVar("run_trigger", default=None)

_LAST_LIMIT = 4096
_last: dict[tuple[str, int, str], str] = {}
_last_lock = threading.Lock()


def valid_number(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


@contextlib.contextmanager
def working_on(repo: str, number: int):
    """Agent runs started inside the block are for `repo`#`number` (an issue, PR or epic)."""
    token = _ITEM.set((repo, int(number)) if isinstance(repo, str) and repo and valid_number(number) else None)
    try:
        yield
    finally:
        _ITEM.reset(token)


def valid_trigger(value) -> str | None:
    """`value` when it is one of TRIGGERS, else None."""
    return value if isinstance(value, str) and value in TRIGGERS else None


@contextlib.contextmanager
def triggered_by(trigger: str | None):
    """Agent runs started inside the block were triggered by `trigger`."""
    token = _TRIGGER.set(valid_trigger(trigger))
    try:
        yield
    finally:
        _TRIGGER.reset(token)


def current_trigger() -> str | None:
    return _TRIGGER.get()


def current() -> tuple[str, int] | None:
    return _ITEM.get()


def new_run_id() -> str:
    return uuid.uuid4().hex[:16]


def tag_env(env: dict, item: tuple[str, int] | None, run_id: str) -> None:
    """Puts the run's item and id in `env` (and removes an item inherited from the process's own environment)."""
    for name in (ENV_REPO, ENV_NUMBER):
        env.pop(name, None)
    env[ENV_RUN_ID] = run_id
    env.pop(ENV_TRIGGER, None)
    if current_trigger():
        env[ENV_TRIGGER] = current_trigger()
    if item is not None:
        env[ENV_REPO], env[ENV_NUMBER] = item[0], str(item[1])


def tag_deadline(env: dict, timeout: float | None, now: float | None = None) -> None:
    """Puts the run's kill time in `env` when it has a timeout (and removes one inherited from the process's own
    environment otherwise: a stale deadline is worse than none)."""
    env.pop(ENV_DEADLINE, None)
    if isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and timeout > 0:
        env[ENV_DEADLINE] = str(int((time.time() if now is None else now) + timeout))


def deadline_from_env(environ: Mapping[str, str]) -> float | None:
    """The run's kill time as tag_deadline() set it, or None when absent or unreadable."""
    try:
        value = float(environ.get(ENV_DEADLINE) or "")
    except ValueError:
        return None
    return value if value > 0 else None


def from_env(environ: Mapping[str, str]) -> tuple[tuple[str, int] | None, str | None]:
    """(item, run id) as tag_env() set them: each None when absent or unreadable."""
    run_id = environ.get(ENV_RUN_ID) or None
    repo, number = environ.get(ENV_REPO), environ.get(ENV_NUMBER)
    try:
        item = (repo, int(number)) if repo and number and valid_number(int(number)) else None
    except ValueError:
        item = None
    return item, run_id


def note_run(item: tuple[str, int] | None, agent: str, run_id: str) -> None:
    """Remembers the latest run of `agent` on `item`, for last_run_id()."""
    if item is None:
        return
    with _last_lock:
        _last.pop((item[0], item[1], agent), None)
        _last[(item[0], item[1], agent)] = run_id
        while len(_last) > _LAST_LIMIT:
            del _last[next(iter(_last))]


def last_run_id(repo: str, number: int, agent: str) -> str | None:
    with _last_lock:
        return _last.get((repo, number, agent))
