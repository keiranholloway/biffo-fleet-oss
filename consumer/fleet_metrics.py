"""`fleet-metrics.json`: what only the fleet host knows, written to the state directory once an hour and, with a
dashboard bucket, published there beside the dashboard's own `metrics.json`.

publish_if_due() (called from the poller's 15-minute check pass, on a thread of its own) rebuilds the whole file from
the fleet's own records and writes it to LOCAL_FILE in the state directory. With `[aws] dashboard_bucket` configured it
also puts it at KEY; without one nothing imports boto3 or touches S3. The file is a pure function of those records and
the clock, never of an earlier file, so one failed write or upload costs nothing: the next hour's file is complete. A
failed one is tried again after RETRY_AFTER. The hour is counted from the last successful upload (PUBLISHED_FILE) with a
bucket, and from the last local write (WRITTEN_FILE) without one.

    generated_at  when the file was built (UTC, ISO 8601)
    window_days   WINDOW_DAYS
    skipped       records that could not be read and were left out (a line of a log, or a whole file)
    unreadable    the parts of the buckets that were not read in full, sorted: any of `runs`, `pauses`, `stages`,
                  `usage`, `item_usage` and `closer_triggers`; always present, `[]` when every part was. A figure from a part named here
                  is unknown, not zero. A failed event directory or day file names `runs`, `pauses`, `stages` and
                  `item_usage`; a failed usage log names `usage`, `item_usage` (item costs come from it) and
                  `closer_triggers`; a part
                  whose own calculation fails names itself. A single bad line only adds to `skipped`, and a log that
                  does not exist yet is not a failure.
    buckets       one per hour of the last WINDOW_DAYS days, oldest first, the last one the hour in progress:
      hour        the start of the hour
      runs        {agent: {verdict, no_verdict, interrupted, retried}} -- counts (fleet_events.RUN_OUTCOMES)
      usage       {agent: {model: {runs, cost_usd, input_tokens, output_tokens, cache_read_tokens,
                  cache_creation_tokens}}} from the usage log (consumer/usage.py); a run that used two models is
                  filed under both names joined by "+"
      item_usage  what each item's agent runs cost in the hour: {repo, number, agent, outcome, runs, cost_usd}, one row
                  per item, agent and outcome (fleet_events.RUN_OUTCOMES), sorted by those. `number` is the issue's,
                  or the PR's for a run on a PR. Each run's cost is its usage record joined to its `run` event by
                  `run_id` (consumer/run_item.py); a run the fleet retried is `retried`, not also `no_verdict`. A run
                  with no item or no run id (one from before they were recorded) is left out here and still counted
                  in `usage`. No titles: nothing is read from GitHub.
      closer_triggers
                  {trigger: {runs, cost_usd}}: the closer runs in `usage` by what started them (run_item.TRIGGERS), a run
                  of two models counted once. A run with no recorded trigger (one from before it was recorded) is
                  `unknown`.
      pauses      the pauses that began in the hour: {reason, start, end}; `end` is null while one holds
      stages      the steps items took in the hour: {repo, number, kind, stage, at} (and `pr` for pr_opened): stage is
                  triaged, waiting_started, waiting_ended, claimed, pr_opened, merged or closed

The bucket is public: nothing but repo names, issue and PR numbers goes in, and nothing is read from GitHub.
Writing and publishing never raise, and never wait more than S3_TIMEOUT_SECONDS on S3.
"""
from __future__ import annotations

import json
import math
import os
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

from consumer import config, fleet_events, lease, run_item, usage
from consumer.usage_limit import S3_TIMEOUT_SECONDS

KEY = "fleet-metrics.json"  # deploy/terraform grants s3:PutObject on this key
LOCAL_FILE = "fleet-metrics.json"  # in the state directory: the file as last built
PUBLISHED_FILE = "fleet-metrics.published"  # in the state directory: the epoch of the last upload that succeeded
WRITTEN_FILE = "fleet-metrics.written"  # in the state directory: the epoch of the last local write that succeeded
WINDOW_DAYS = 30
PUBLISH_EVERY = timedelta(hours=1)
RETRY_AFTER = timedelta(minutes=10)
USAGE_NUMBERS = ("cost_usd", "input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens")
EVENT_PARTS = ("runs", "pauses", "stages", "item_usage")  # the parts built from the event log
USAGE_PARTS = ("usage", "item_usage", "closer_triggers")  # the parts built from the usage log
WAITING = "waiting"
IN_PROGRESS = "fleet-in-progress"
CLOSED = "closed"

_lock = threading.Lock()  # one build, write and upload at a time in this process
_last_attempt: datetime | None = None


def log(msg: str) -> None:
    print(msg, flush=True)


def _now() -> datetime:
    return datetime.now(UTC)


def _hour(when: datetime) -> datetime:
    return when.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


# ------------------------------------------------------------------ building the file

def _empty_bucket(hour: datetime) -> dict:
    return {"hour": fleet_events.iso(hour), "runs": {}, "usage": {}, "item_usage": [], "closer_triggers": {}, "pauses": [], "stages": []}


def _buckets(now: datetime) -> dict[datetime, dict]:
    last = _hour(now)
    first = last - timedelta(days=WINDOW_DAYS)
    return {first + timedelta(hours=i): _empty_bucket(first + timedelta(hours=i))
            for i in range(WINDOW_DAYS * 24 + 1)}


def _runs(events: list[dict], buckets: dict[datetime, dict]) -> None:
    for e in events:
        bucket = buckets.get(_hour(e["_at"]))
        agent, outcome = e.get("agent"), e.get("outcome")
        if e["kind"] != "run" or bucket is None or not isinstance(agent, str) or outcome not in fleet_events.RUN_OUTCOMES:
            continue
        counts = bucket["runs"].setdefault(agent, dict.fromkeys(fleet_events.RUN_OUTCOMES, 0))
        counts[outcome] += 1


def _pauses(events: list[dict], buckets: dict[datetime, dict]) -> None:
    """Pairs each start with the next end of the same reason. A start that finds one still open means the earlier
    pause ended unrecorded: it ended as this one began."""
    open_pauses: dict[str, datetime] = {}
    spans: list[tuple[str, datetime, datetime | None]] = []
    for e in events:
        reason = e.get("reason")
        if reason not in fleet_events.PAUSE_REASONS:
            continue
        if e["kind"] == "pause_start":
            if reason in open_pauses:
                spans.append((reason, open_pauses[reason], e["_at"]))
            open_pauses[reason] = e["_at"]
        elif e["kind"] == "pause_end" and reason in open_pauses:
            spans.append((reason, open_pauses.pop(reason), e["_at"]))
    spans += [(reason, start, None) for reason, start in open_pauses.items()]
    for reason, start, end in sorted(spans, key=lambda s: s[1]):
        bucket = buckets.get(_hour(start))
        if bucket is not None:
            bucket["pauses"].append({"reason": reason, "start": fleet_events.iso(start),
                                     "end": fleet_events.iso(end) if end else None})


def _stages(events: list[dict], buckets: dict[datetime, dict]) -> None:
    """The steps each item took, from the state writer's moves (a move into `waiting`, out of it, into
    `fleet-in-progress`, to `closed`) and the explicit stage events (triaged, PR opened, merged)."""
    previous: dict[tuple[str, int, str], str | None] = {}

    def add(e: dict, stage: str, kind: str) -> None:
        bucket = buckets.get(_hour(e["_at"]))
        if bucket is not None:
            row = {"repo": e["repo"], "number": e["number"], "kind": kind, "stage": stage, "at": fleet_events.iso(e["_at"])}
            if isinstance(e.get("pr"), int) and not isinstance(e.get("pr"), bool):
                row["pr"] = e["pr"]
            bucket["stages"].append(row)

    for e in events:
        try:
            if not isinstance(e.get("repo"), str) or isinstance(e.get("number"), bool) or not isinstance(e.get("number"), int):
                continue
            if e["kind"] == "stage" and e.get("stage") in fleet_events.STAGES:
                add(e, e["stage"], str(e.get("item_kind") or "issue"))
            elif e["kind"] == "state":
                kind, now = str(e.get("item_kind") or "issue"), e.get("state")
                key = (e["repo"], e["number"], kind)
                before = previous.get(key)
                if now == WAITING and before != WAITING:
                    add(e, "waiting_started", kind)
                elif before == WAITING and now != WAITING:
                    add(e, "waiting_ended", kind)
                if now == IN_PROGRESS and before != IN_PROGRESS:
                    add(e, "claimed", kind)
                if now == CLOSED:
                    add(e, "closed", kind)
                previous[key] = now
        except (KeyError, TypeError):
            continue


def _timestamp(value) -> datetime | None:
    return fleet_events.parse_time(value) if isinstance(value, str) else None


def _usage(buckets: dict[datetime, dict], since: datetime, run_costs: dict[str, float] | None = None) -> int:
    """Adds the usage log's records to their hour. Returns how many lines could not be read; raises OSError when the
    log exists and cannot be read. `run_costs` is filled with each record's cost by its run id (for _item_usage())."""
    skipped = 0
    path = usage.usage_log_path()
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return 0
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
            if isinstance(rec, dict) and "verdict_for" in rec:
                continue  # a verdict line (usage.record_verdict), not a run record: nothing to count, not unreadable
            at = _timestamp(rec["timestamp"])
            if at is None or not isinstance(rec["agent"], str):
                raise ValueError("no time or agent")
        except (ValueError, KeyError, TypeError):
            skipped += 1
            continue
        if run_costs is not None and rec.get("has_usage") and isinstance(rec.get("run_id"), str) and rec["run_id"]:
            run_costs[rec["run_id"]] = rec["cost_usd"] if usage.finite_number(rec.get("cost_usd")) else 0.0
        bucket = buckets.get(_hour(at))
        if bucket is None or at < since or not rec.get("has_usage"):
            continue
        if rec["agent"] == "closer":
            _closer_trigger(bucket, rec)
        models = rec.get("models")
        model = "+".join(m for m in models if isinstance(m, str)) if isinstance(models, list) else ""
        total = bucket["usage"].setdefault(rec["agent"], {}).setdefault(
            model or "unknown", {"runs": 0, **dict.fromkeys(USAGE_NUMBERS, 0)})
        total["runs"] += 1
        for field in USAGE_NUMBERS:
            value = rec.get(field)
            if usage.finite_number(value) and math.isfinite(total[field] + value):
                total[field] += value
    return skipped


UNKNOWN_TRIGGER = "unknown"  # a run recorded without a trigger, or with a name outside run_item.TRIGGERS


def _closer_trigger(bucket: dict, rec: dict) -> None:
    """Adds one closer run and its cost to the bucket's total for the run's trigger."""
    trigger = run_item.valid_trigger(rec.get("trigger")) or UNKNOWN_TRIGGER
    total = bucket["closer_triggers"].setdefault(trigger, {"runs": 0, "cost_usd": 0})
    total["runs"] += 1
    cost = rec.get("cost_usd")
    if usage.finite_number(cost) and math.isfinite(total["cost_usd"] + cost):
        total["cost_usd"] += cost


def _item_usage(events: list[dict], run_costs: dict[str, float], buckets: dict[datetime, dict]) -> None:
    """Groups the runs by item: each `run` event with an item and a run id, in the hour it ended, costing what its
    usage record (same run id) says, or nothing when it has none. A `retried` event repeats the run id of the run it
    retried, so that run is `retried` and counted once."""
    runs: dict[str, tuple[dict, str]] = {}
    for e in events:
        run_id, agent, outcome = e.get("run_id"), e.get("agent"), e.get("outcome")
        if (e["kind"] != "run" or not isinstance(run_id, str) or not run_id or not isinstance(agent, str)
                or outcome not in fleet_events.RUN_OUTCOMES or not isinstance(e.get("repo"), str) or not e["repo"]
                or not run_item.valid_number(e.get("number"))):
            continue
        if run_id not in runs:
            runs[run_id] = (e, outcome)
        elif outcome == fleet_events.RETRIED:
            runs[run_id] = (runs[run_id][0], outcome)
    rows: dict[datetime, dict[tuple, dict]] = {}
    for run_id, (e, outcome) in runs.items():
        hour = _hour(e["_at"])
        if hour not in buckets:
            continue
        key = (e["repo"], e["number"], e["agent"], outcome)
        row = rows.setdefault(hour, {}).setdefault(
            key, {"repo": key[0], "number": key[1], "agent": key[2], "outcome": key[3], "runs": 0, "cost_usd": 0.0})
        row["runs"] += 1
        if math.isfinite(row["cost_usd"] + run_costs.get(run_id, 0.0)):
            row["cost_usd"] += run_costs.get(run_id, 0.0)
    for hour, by_key in rows.items():
        buckets[hour]["item_usage"] = [{**by_key[k], "cost_usd": round(by_key[k]["cost_usd"], 6)} for k in sorted(by_key)]


def build(now: datetime | None = None) -> dict:
    """The file's content. A source that cannot be read at all leaves its part of every bucket empty, is counted in
    `skipped` and names its parts in `unreadable`; it never stops the others."""
    now = now or _now()
    buckets = _buckets(now)
    since = min(buckets)
    skipped = 0
    unreadable: set[str] = set()
    events: list[dict] = []
    try:
        events, skipped_lines, failed_sources = fleet_events.read(since)
        skipped += skipped_lines + failed_sources
        if failed_sources:
            unreadable.update(EVENT_PARTS)
        for name, part in (("runs", _runs), ("pauses", _pauses), ("stages", _stages)):
            try:
                part(events, buckets)
            except Exception as e:  # noqa: BLE001 -- one part must not cost the others
                skipped += 1
                unreadable.add(name)
                log(f"fleet-metrics: _{name} left out: {e!r}")
    except Exception as e:  # noqa: BLE001
        skipped += 1
        unreadable.update(EVENT_PARTS)
        log(f"fleet-metrics: the event log could not be read: {e!r}")
    run_costs: dict[str, float] = {}
    try:
        skipped += _usage(buckets, since, run_costs)
    except Exception as e:  # noqa: BLE001
        skipped += 1
        unreadable.update(USAGE_PARTS)
        log(f"fleet-metrics: the usage log could not be read: {e!r}")
    try:
        _item_usage(events, run_costs, buckets)
    except Exception as e:  # noqa: BLE001
        skipped += 1
        unreadable.add("item_usage")
        log(f"fleet-metrics: _item_usage left out: {e!r}")
    for bucket in buckets.values():
        for rows in bucket["usage"].values():
            for row in rows.values():
                row["cost_usd"] = round(row["cost_usd"], 6)
        for total in bucket["closer_triggers"].values():
            total["cost_usd"] = round(total["cost_usd"], 6)
    return {"generated_at": fleet_events.iso(now), "window_days": WINDOW_DAYS, "skipped": skipped,
            "unreadable": sorted(unreadable), "buckets": [buckets[h] for h in sorted(buckets)]}


# ------------------------------------------------------------------ writing and uploading it

def _write_local(body: bytes) -> None:
    path = lease.state_dir() / LOCAL_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(body)
    os.replace(tmp, path)


def _s3_client():
    import boto3
    from botocore.config import Config

    # A session of its own: boto3's default session is not safe to create clients on from several threads.
    return boto3.session.Session().client("s3", config=Config(
        connect_timeout=S3_TIMEOUT_SECONDS, read_timeout=S3_TIMEOUT_SECONDS, retries={"total_max_attempts": 2}))


def _mark_path(name: str) -> Path:
    return lease.state_dir() / name


def _read_mark(name: str) -> datetime | None:
    """The time a mark holds; None when there is none or it cannot be read (then one is due)."""
    try:
        return datetime.fromtimestamp(float(_mark_path(name).read_text().strip()), UTC)
    except (OSError, ValueError, OverflowError):
        return None


def _write_mark(name: str, now: datetime) -> None:
    try:
        _mark_path(name).write_text(str(now.timestamp()))
    except OSError as e:
        log(f"fleet-metrics: could not note {name}: {e!r}")  # the next pass does it again: harmless


def last_published() -> datetime | None:
    """When the last upload succeeded."""
    return _read_mark(PUBLISHED_FILE)


def last_written() -> datetime | None:
    """When the last local write succeeded."""
    return _read_mark(WRITTEN_FILE)


def publish(now: datetime | None = None) -> bool:
    """Builds the file, writes it to the state directory and, when a dashboard bucket is configured, puts it there.
    Returns whether it was uploaded (so False without a bucket); never raises."""
    now = now or _now()
    try:
        bucket = config.get().dashboard_bucket
        fleet_events.prune(now)
        body = json.dumps(build(now), sort_keys=True, separators=(",", ":")).encode()
        try:
            _write_local(body)
            _write_mark(WRITTEN_FILE, now)
        except OSError as e:  # the upload does not need the copy
            log(f"fleet-metrics: could not keep a copy of {KEY}: {e!r}")
        if not bucket:
            return False
        _s3_client().put_object(Bucket=bucket, Key=KEY, ContentType="application/json", Body=body)
        _write_mark(PUBLISHED_FILE, now)
        log(f"fleet-metrics: published {KEY} ({len(body)} bytes)")
        return True
    except Exception as e:  # noqa: BLE001 -- publishing must never fail or delay the poller
        log(f"fleet-metrics: could not publish {KEY}: {e!r}")
        return False


def due(now: datetime | None = None) -> bool:
    now = now or _now()
    if _last_attempt is not None and now - _last_attempt < RETRY_AFTER:
        return False
    last = last_published() if config.get().dashboard_bucket else last_written()
    return last is None or now - last >= PUBLISH_EVERY


def publish_if_due(now: datetime | None = None) -> bool:
    """Runs publish() when the last upload (without a bucket: the last local write) is an hour old; a failed one is
    tried again after RETRY_AFTER. Meant to run on a thread of its own (start_publish_if_due()); one run at a time.
    Returns whether it was uploaded; never raises."""
    global _last_attempt
    try:
        now = now or _now()
        if not due(now):
            return False
        if not _lock.acquire(blocking=False):
            return False
        try:
            _last_attempt = now
            return publish(now)
        finally:
            _lock.release()
    except Exception as e:  # noqa: BLE001
        log(f"fleet-metrics: the hourly publish failed: {e!r}")
        return False


def start_publish_if_due() -> None:
    """The poller's call: the publish runs on its own thread, so the poller waits for nothing. Never raises."""
    try:
        threading.Thread(target=publish_if_due, name="fleet-metrics", daemon=True).start()
    except Exception as e:  # noqa: BLE001
        log(f"fleet-metrics: could not start the hourly publish: {e!r}")
