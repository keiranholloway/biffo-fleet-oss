"""The fleet's own event log: what only the fleet host knows, kept for the hourly `fleet-metrics.json`
(consumer/fleet_metrics.py).

One JSON line per event, appended to a file per UTC day under `<state dir>/fleet-events/`, so a file never needs a
rewrite and one unreadable line spoils only itself. Files older than RETENTION are deleted by prune(). Every event
carries `at` (UTC, ISO 8601) and `kind`:

    run          an agent run ended: `agent`, `outcome` (one of RUN_OUTCOMES) and, when the fleet knew them, `repo`
                 and `number` (the issue or PR the run was for) and `run_id` (shared with the run's usage record,
                 consumer/usage.py). `retried` repeats the `run_id` of the run that was retried.
    pause_start  a pause began: `reason` (one of PAUSE_REASONS)
    pause_end    that pause ended: `reason`
    state        the single state writer (consumer/transition.py) moved an item: `repo`, `number`, `item_kind` (issue,
                 pr or epic) and `state` (a state label, "closed", or null for none)
    stage        a step the state writer does not see: `repo`, `number`, `item_kind`, `stage` (one of STAGES) and, for
                 a PR opened for an issue, `pr`

Nothing here reads GitHub: every fact is one the fleet already holds as it acts. The record holds repo names and
issue and PR numbers only (the dashboard's bucket is public). Recording never raises and waits on nothing but one
small append.
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from consumer import lease

EVENTS_DIR = "fleet-events"
RETENTION = timedelta(days=31)  # the metrics' 30-day window, and the day before it that a state sequence starts from

VERDICT = "verdict"  # the run ended on a `VERDICT: <TOKEN>` line
NO_VERDICT = "no_verdict"  # the run ended with no output, or none with a verdict line
INTERRUPTED = "interrupted"  # cut short before it could judge: a usage limit or rate-limit pause, a time or memory kill
RETRIED = "retried"  # the fleet ran the agent again on the same input, after a run with no verdict
RUN_OUTCOMES = (VERDICT, NO_VERDICT, INTERRUPTED, RETRIED)

CLAUDE_PAUSE = "claude_usage_limit"
GITHUB_PAUSE = "github_rate_limit"
PAUSE_REASONS = (CLAUDE_PAUSE, GITHUB_PAUSE)

TRIAGED = "triaged"
PR_OPENED = "pr_opened"
MERGED = "merged"
STAGES = (TRIAGED, PR_OPENED, MERGED)

_VERDICT_LINE = re.compile(r"^VERDICT:\s*([A-Z][A-Z0-9_-]*)\s*$")


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def events_dir() -> Path:
    return lease.state_dir() / EVENTS_DIR


def _now() -> datetime:
    return datetime.now(UTC)


def iso(when: datetime) -> str:
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(value) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def record(kind: str, now: datetime | None = None, **fields) -> bool:
    """Appends one event to today's file. Returns whether it was written; never raises."""
    try:
        now = now or _now()
        directory = events_dir()
        directory.mkdir(parents=True, exist_ok=True)
        line = json.dumps({**fields, "at": iso(now), "kind": kind}, sort_keys=True) + "\n"
        with open(directory / f"{now.astimezone(UTC):%Y-%m-%d}.jsonl", "a", encoding="utf-8") as f:
            f.write(line)  # one write: a line this small is appended whole even beside another process
        return True
    except Exception as e:  # noqa: BLE001 -- recording must never change what the fleet does
        try:
            log(f"fleet-events: could not record a {kind} event: {e!r}")
        except Exception:  # noqa: BLE001
            pass
        return False


def run(agent: str, outcome: str, repo: str | None = None, number: int | None = None,
        run_id: str | None = None) -> bool:
    """`repo`, `number`: the item the run was for, by default the current one (consumer/run_item.py); `run_id`: the
    run's id, shared with its usage record. Each is left out of the event when unknown."""
    from consumer import run_item  # lazy: keeps this module free of what it is imported by

    if repo is None and number is None:
        item = run_item.current()
        repo, number = item if item else (None, None)
    extra: dict = {}
    if isinstance(repo, str) and repo and run_item.valid_number(number):
        extra.update(repo=repo, number=int(number))
    if run_id:
        extra["run_id"] = run_id
    return record("run", agent=agent, outcome=outcome, **extra)


def pause_started(reason: str) -> bool:
    return record("pause_start", reason=reason)


def pause_ended(reason: str) -> bool:
    return record("pause_end", reason=reason)


def state(repo: str, number: int, kind: str, to: str | None) -> bool:
    return record("state", repo=repo, number=int(number), item_kind=kind, state=to)


def stage(repo: str, number: int, name: str, item_kind: str = "issue", pr: int | None = None) -> bool:
    """`pr`: for a PR opened for an issue, the PR's number."""
    extra = {} if pr is None else {"pr": int(pr)}
    return record("stage", repo=repo, number=int(number), item_kind=item_kind, stage=name, **extra)


def verdict_outcome(output_path: str | Path) -> str:
    """VERDICT when the run's captured output ends its result on a `VERDICT: <TOKEN>` line, else NO_VERDICT. Never
    raises: output that cannot be read has no verdict."""
    try:
        result = json.loads(Path(output_path).read_text(errors="replace")).get("result")
        lines = result.splitlines() if isinstance(result, str) else []
        return VERDICT if any(_VERDICT_LINE.match(line.strip()) for line in lines) else NO_VERDICT
    except Exception:  # noqa: BLE001 -- a run whose output cannot be read judged nothing
        return NO_VERDICT


def read(since: datetime) -> tuple[list[dict], int, int]:
    """(the events at or after `since` minus a day, in time order; the number of single lines that could not be read;
    the number of failed sources: the event directory, or a whole day file). One unreadable line, or file, never
    hides the others. A directory that does not exist yet is not a failure."""
    events: list[dict] = []
    skipped = 0
    failed = 0
    directory = events_dir()
    try:
        # not Path.glob: it returns nothing for a directory it cannot list, as if there were no events
        files = sorted(directory / name for name in os.listdir(directory) if name.endswith(".jsonl"))
    except FileNotFoundError:
        return [], 0, 0
    except OSError as e:
        log(f"fleet-events: could not list the events: {e!r}")
        return [], 0, 1
    first_day = (since - timedelta(days=1)).astimezone(UTC).date()
    for path in files:
        try:
            if datetime.strptime(path.stem, "%Y-%m-%d").date() < first_day:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError) as e:
            log(f"fleet-events: could not read {path.name}: {e!r}")
            failed += 1
            continue
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                event = json.loads(line)
                at = parse_time(event["at"])
                if at is None or not isinstance(event["kind"], str):
                    raise ValueError("no time or kind")
            except (ValueError, KeyError, TypeError):
                skipped += 1
                continue
            event["_at"] = at
            events.append(event)
    events.sort(key=lambda e: e["_at"])
    return events, skipped, failed


def prune(now: datetime | None = None) -> None:
    """Deletes the day files older than RETENTION. Never raises."""
    try:
        cutoff = ((now or _now()) - RETENTION).astimezone(UTC).date()
        for path in events_dir().glob("*.jsonl"):
            try:
                if datetime.strptime(path.stem, "%Y-%m-%d").date() < cutoff:
                    path.unlink()
            except (OSError, ValueError):
                continue
    except Exception as e:  # noqa: BLE001
        log(f"fleet-events: could not prune the old events: {e!r}")
