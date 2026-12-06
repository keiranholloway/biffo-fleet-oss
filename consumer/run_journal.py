"""The run journal: which kinds of agent have ended a run, and on which fleet code. Read by consumer/checks.py's
agent_ran(), so a wait can name the event itself ("the next epic closer run on this change") instead of an item that
stands in for it.

A small JSON state file under FLEET_STATE_DIR, {"<kind>": {"<running commit>": <epoch of its latest run>}}: one entry
per kind and deployed commit. A kind is an agent type, plus `epic_closer` for a closer run on an epic.
dispatch.run_bounded() records every agent run that ended; a run cut short by a usage limit or never started is not
one. A process that does not know its running commit (not the poller) records nothing.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
from collections.abc import Callable
from contextvars import ContextVar
from pathlib import Path

from consumer import lease
from consumer.runner import AGENTS

JOURNAL_FILE = "agent-runs.json"
CLOSER = "closer"
EPIC_CLOSER = "epic_closer"
KINDS = (*AGENTS, EPIC_CLOSER)

_ON_EPIC: ContextVar[Callable[[], bool] | None] = ContextVar("closer_on_epic", default=None)


def log(msg: str) -> None:
    print(msg, flush=True)


def path() -> Path:
    return lease.state_dir() / JOURNAL_FILE


@contextlib.contextmanager
def closing(is_epic: Callable[[], bool]):
    """A closer run made inside the block is an epic closer run when `is_epic()`, asked only when the run is
    recorded."""
    token = _ON_EPIC.set(is_epic)
    try:
        yield
    finally:
        _ON_EPIC.reset(token)


def load() -> dict:
    """The journal; {} when none has been written. Raises OSError or ValueError when it cannot be read: unreadable is
    not "no runs"."""
    try:
        text = path().read_text()
    except FileNotFoundError:
        return {}
    data = json.loads(text)
    if not isinstance(data, dict) or not all(isinstance(v, dict) for v in data.values()):
        raise ValueError("the run journal is not a table of runs by kind")
    return data


def run_commits(kind: str) -> list[str]:
    """The fleet commits a run of `kind` has ended on. Raises as load() does."""
    return list(load().get(kind) or {})


def record(agent: str) -> None:
    """Notes that a run of `agent` ended on the running code. Never raises, and never replaces an unreadable
    journal."""
    from consumer import self_deploy

    try:
        sha = self_deploy.RUNNING_SHA
        if not sha or sha == "unknown":
            return
        kinds = [agent]
        on_epic = _ON_EPIC.get()
        if agent == CLOSER and on_epic is not None and on_epic():
            kinds.append(EPIC_CLOSER)
        path().parent.mkdir(parents=True, exist_ok=True)
        with lease.hold("agent-runs", wait=True):
            data = load()
            for kind in kinds:
                data.setdefault(kind, {})[sha] = time.time()
            tmp = path().with_suffix(".tmp")
            tmp.write_text(json.dumps(data, sort_keys=True))
            os.replace(tmp, path())
    except Exception as e:  # noqa: BLE001 -- must never change how the run itself is handled
        log(f"run-journal: could not record a {agent} run: {e!r}")
