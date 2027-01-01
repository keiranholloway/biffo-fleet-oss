"""Usage log: one record per agent run, appended by the runner and outliving the run's temporary directory.

A run killed at its wall-clock or memory cap takes the runner with it, so the runner appends the record before it
starts `claude` (record_start()) and again, complete, after it (record_usage()). Both lines carry one `launch_id` and
read_records() keeps the later one, so a killed run is left with the first: `has_usage` False, NO_VERDICT. The first
line alone carries `runner` (the runner's pid and process start time), which tells a run still going from a killed one.

Field names are those of a real `claude -p --output-format json` result (see
consumer/fixtures/claude_result_sonnet.json): `total_cost_usd`, `num_turns`, `duration_ms`, `is_error`, `usage`
(`input_tokens`, `output_tokens`, `cache_read_input_tokens`, `cache_creation_input_tokens`) and `modelUsage`
(keyed by the resolved model name). Every record also carries `verdict`: the agent's own token from the result, or
NO_VERDICT. A run the fleet started for an item also carries `repo`, `number` and `run_id`
(consumer/run_item.py), the id its `run` event repeats. Recording never raises and never waits on anything but small appends.
"""
from __future__ import annotations

import json
import math
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from consumer import config, run_item
from verdict import (
    build_tokens,
    closure_tokens,
    decider_tokens,
    implementer_tokens,
    planner_tokens,
    rebase_tokens,
    tokens,
    triage_tokens,
)

NO_VERDICT = "no verdict"

# The token vocabulary each agent ends its run on. The verifier has none (its verdict is its verification record), so
# its runs are NO_VERDICT.
VOCABULARIES = {
    "builder": build_tokens, "closer": closure_tokens, "decider": decider_tokens, "implementer": implementer_tokens,
    "planner": planner_tokens, "prosecutor": tokens, "rebaser": rebase_tokens, "triage": triage_tokens,
}


def usage_log_path(cfg: config.Config | None = None) -> Path:
    cfg = cfg or config.get()
    return cfg.usage_log_path or cfg.state_dir / "usage.jsonl"


def finite_number(value) -> bool:
    """True for a real int or float that is neither inf nor NaN (a bool is not a number here)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)  # raises OverflowError for an int too large for a float
    except OverflowError:
        return False


def _num(value, kind=float):
    """`value` as a `kind`, or None when it is not a finite number (so a record never holds inf or NaN)."""
    if not finite_number(value):
        return None
    try:
        return kind(value)
    except (OverflowError, ValueError):
        return None


EFFORT_LEVELS = ("low", "medium", "high", "xhigh")


def configured_effort(agent: str) -> str | None:
    """The `effortLevel` pinned in the agent's settings file, or None when it cannot be read."""
    try:
        from consumer import runner
        path = runner.agent_home() / ".claude" / "settings" / f"{agent}.settings.json"
        value = json.loads(path.read_text()).get("effortLevel")
    except (OSError, ValueError, AttributeError):
        return None
    return value if isinstance(value, str) else None


def verdict_in(agent: str, result) -> str:
    """The agent's verdict token in a run's `result` text, or NO_VERDICT when there is none to extract."""
    vocabulary = VOCABULARIES.get(agent)
    if vocabulary is None or not isinstance(result, str):
        return NO_VERDICT
    return vocabulary.extract(result) or NO_VERDICT


def _unmeasured_record(agent: str, output_path: str | Path, now: datetime | None = None) -> dict:
    """What is known of a run without reading its output: `has_usage` False and NO_VERDICT."""
    now = now or datetime.now(timezone.utc)
    record: dict = {"timestamp": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "agent": agent, "effort": configured_effort(agent),
                    "output_path": os.path.abspath(output_path), "has_usage": False, "verdict": NO_VERDICT}
    item, run_id = run_item.from_env(os.environ)  # set by dispatch.run_bounded() when it started the run
    if run_id:
        record["run_id"] = run_id
    if item:
        record["repo"], record["number"] = item
    trigger = run_item.valid_trigger(os.environ.get(run_item.ENV_TRIGGER))
    if trigger:
        record["trigger"] = trigger
    return record


def build_record(agent: str, output_path: str | Path, now: datetime | None = None) -> dict:
    """The usage record for one run, read from its output file. `has_usage` is False when there was no output or
    it was not a JSON result object."""
    record = _unmeasured_record(agent, output_path, now)
    try:
        data = json.loads(Path(output_path).read_text(errors="replace"))
    except (OSError, ValueError):
        return record
    if not isinstance(data, dict):
        return record
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    models = data.get("modelUsage") if isinstance(data.get("modelUsage"), dict) else {}
    record.update({
        "has_usage": True,
        "verdict": verdict_in(agent, data.get("result")),
        "models": sorted(models),
        "cost_usd": _num(data.get("total_cost_usd")),
        "input_tokens": _num(usage.get("input_tokens"), int),
        "output_tokens": _num(usage.get("output_tokens"), int),
        "cache_read_tokens": _num(usage.get("cache_read_input_tokens"), int),
        "cache_creation_tokens": _num(usage.get("cache_creation_input_tokens"), int),
        "turns": _num(data.get("num_turns"), int),
        "duration_ms": _num(data.get("duration_ms"), int),
        "is_error": bool(data.get("is_error")),
    })
    return record


def _process_start(pid: int) -> str | None:
    """When the live process `pid` started (/proc/<pid>/stat field 22), or None when there is no such process."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()  # from field 3, the state
        return None if fields[0] in ("Z", "X") else fields[19]
    except (OSError, IndexError):
        return None


def _still_running(record: dict) -> bool:
    runner = record.get("runner")
    if not (isinstance(runner, list) and len(runner) == 2 and isinstance(runner[0], int) and runner[1] is not None):
        return False
    return _process_start(runner[0]) == runner[1]


def _append(line: dict, log_path: Path | None) -> None:
    path = log_path or usage_log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(line, sort_keys=True) + "\n")


def record_start(agent: str, output_path: str | Path, log_path: Path | None = None,
                 now: datetime | None = None) -> str | None:
    """Append the run's record before `claude` starts, so a run killed with its runner still has one. Returns the
    `launch_id` for record_usage() to complete it, or None when it was not written; never raises."""
    try:
        launch_id, pid = uuid.uuid4().hex, os.getpid()
        _append({**_unmeasured_record(agent, output_path, now), "launch_id": launch_id,
                 "runner": [pid, _process_start(pid)]}, log_path)
        return launch_id
    except Exception as e:  # noqa: BLE001 -- recording must never fail the run
        try:
            print(f"usage: could not record the start of the run ({agent}): {e}", file=sys.stderr)
        except Exception:  # noqa: BLE001
            pass
        return None


def record_usage(agent: str, output_path: str | Path, log_path: Path | None = None,
                 now: datetime | None = None, launch_id: str | None = None) -> bool:
    """Append the finished run's record to the usage log, replacing the one record_start() gave `launch_id`. Returns
    whether it was written; never raises."""
    try:
        record = build_record(agent, output_path, now)
        if launch_id:
            record["launch_id"] = launch_id
        _append(record, log_path)
        return True
    except Exception as e:  # noqa: BLE001 -- recording must never fail the run
        try:
            print(f"usage: could not record the run ({agent}): {e}", file=sys.stderr)
        except Exception:  # noqa: BLE001
            pass
        return False


def record_verdict(output_path: str | Path, verdict: str | None, log_path: Path | None = None,
                   now: datetime | None = None) -> bool:
    """Add the run's verdict (or NO_VERDICT) to its usage record. The run is identified by its output file path.
    Appends one small `verdict_for` line, joined to the run's record by read_records(); never raises."""
    try:
        now = now or datetime.now(timezone.utc)
        line = {"timestamp": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "verdict_for": os.path.abspath(output_path),
                "verdict": verdict or NO_VERDICT}
        _append(line, log_path)
        return True
    except Exception as e:  # noqa: BLE001 -- recording must never fail the run
        try:
            print(f"usage: could not record the verdict: {e}", file=sys.stderr)
        except Exception:  # noqa: BLE001
            pass
        return False


def read_records(log_path: Path | None = None) -> list[dict]:
    """Run records from the usage log, one per run, each carrying its `verdict` (a later verdict line wins). A run
    still going is left out. Unreadable lines are skipped; a missing log gives []."""
    path = log_path or usage_log_path()
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    records: list[dict] = []
    latest: dict[str, dict] = {}
    launched: dict[str, int] = {}  # launch_id -> its place in `records`
    for raw in text.splitlines():
        try:
            item = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(item, dict):
            continue
        target = item.get("verdict_for")
        if target is not None:
            if target in latest:
                latest[target]["verdict"] = item.get("verdict")
            continue
        launch_id = item.get("launch_id")
        if isinstance(launch_id, str) and launch_id in launched:
            records[launched[launch_id]] = item
        else:
            if isinstance(launch_id, str):
                launched[launch_id] = len(records)
            records.append(item)
        if isinstance(item.get("output_path"), str):
            latest[item["output_path"]] = item
    return [r for r in records if not _still_running(r)]
