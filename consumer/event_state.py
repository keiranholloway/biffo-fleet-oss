"""Last-received time per (repo, event type), written by the poller on each delivery.

A small JSON state file ({"owner/repo": {"push": 1760000000.0}}) under FLEET_STATE_DIR
(or FLEET_EVENT_STATE_PATH). Read by consumer/checks.py's event_received(). Never raises.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from consumer import lease
from consumer.reads import COULD_NOT_READ


def state_path() -> Path:
    explicit = os.environ.get("FLEET_EVENT_STATE_PATH")
    if explicit:
        return Path(explicit)
    return lease.state_dir() / "events-received.json"


def read_state():
    """The state file's content. {} when there is no file yet (a real absence); COULD_NOT_READ when it exists and could
    not be read or is not a JSON object: never "nothing received"."""
    try:
        data = json.loads(state_path().read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return COULD_NOT_READ
    return data if isinstance(data, dict) else COULD_NOT_READ


def load() -> dict:
    data = read_state()
    return {} if data is COULD_NOT_READ else data


def record_event(repo_full_name: str | None, event_type: str | None, now: float | None = None) -> bool:
    if not repo_full_name or not event_type:
        return False
    path = state_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with lease.hold("events-received", wait=True):
            data = load()
            data.setdefault(repo_full_name, {})[event_type] = time.time() if now is None else now
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, sort_keys=True))
            os.replace(tmp, path)
        return True
    except Exception as e:  # noqa: BLE001 -- must never break delivery handling
        print(f"event_state: could not record {repo_full_name} {event_type}: {e}", flush=True)
        return False


def last_received(repo_full_name: str, event_type: str):
    """When the event was last received; None when it never was. COULD_NOT_READ when the state file could not be read
    (never "never received")."""
    state = read_state()
    if state is COULD_NOT_READ:
        return COULD_NOT_READ
    value = (state.get(repo_full_name) or {}).get(event_type)
    return float(value) if isinstance(value, (int, float)) else None
