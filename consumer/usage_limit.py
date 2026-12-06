"""A Claude usage limit is a fleet-wide pause, not a result (ADR-0020 Amendment 2, B7).

A usage limit ends every agent run at once, in every repo, and has a known end time. So it is not a fault in any one
run: `end_of_run()` (called by dispatch.run_bounded() at the end of every agent run) recognises it with `detect()`,
sets the one fleet-wide pause and cuts the run short through pool.defer(), like a self-deploy drain: no attempt is
charged, nothing about the work is recorded and the message is left for redelivery. While the pause holds
(`holds()`), pool.Dispatcher.acquire_agent() starts no agent. RESUME_DELAY after the reset time the poller clears it
(`take_resume()`) and runs again what was deferred.

The one record is `<state dir>/usage-limit.json` (every time is ISO 8601, UTC):

    reset_at      the reset time while a pause is set, else absent
    given         the reset time was read from the limit message (else it is the 30-minute fallback)
    since         when the current pause began (an extension keeps it)
    resumed_at    when the poller last cleared the pause, until a run ends without hitting the limit
    hits          when the limit was hit: one entry per pause begun or extended, never one per run
    prs           PRs whose dispatch was cut short, run again on resume
    epics         epics whose planner was cut short and that no message or re-check would run: run again on resume
                  or at poller start (waiting.resume_unplanned_epics()); each stays until its planner has run
    answered      those of `epics` cut off in the startup release of an owner answer, so still `needs-human` (the
                  others have no state, or are `ready`)
    targets       per cut-off planner ("owner/repo#N"), the other repos its brief listed: some are named only in
                  triage's findings, so the run again cannot resolve them from the issue
    decision      the owner's decision issue in the fleet repo, once filed
    ask_pending   when filing or updating that issue last failed; retried

`summary()` gives the facts a dashboard shows: the current pause and the hits of the last 7 days. With `[aws]
dashboard_bucket` configured, `publish_status()` writes STATUS_FIELDS of them to STATUS_KEY in that bucket: at poller
start, when a pause is set or extended, on resume and on the 15-minute check pass. The bucket is public, so nothing
else goes in.

When the limit is hit on USAGE_LIMIT_DECISION_DAYS or more of the last 7 days, or one pause lasts longer than
USAGE_LIMIT_LONG_PAUSE_SECONDS (both in fleet-bounds.yml), the owner gets one decision issue in the fleet repo. It is
reused: its text is updated while it is open, and a closed one is reopened only for hits made after it was closed.
It is never triaged: the owner's reply choosing an option closes it (`close_answered()`).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from consumer import bounds, config, lease, pool
from consumer.branding import PRODUCT_NAME

RECORD_FILE = "usage-limit.json"
LOCK_NAME = "usage-limit"
STATUS_KEY = "fleet-status.json"  # deploy/terraform grants s3:PutObject on this key only
STATUS_FIELDS = ("paused", "reset_at", "hits_last_7_days")
S3_TIMEOUT_SECONDS = 5  # publishing runs in the receive loop: a slow S3 must not hold it up
DEFAULT_PAUSE = timedelta(minutes=30)
RESUME_DELAY = timedelta(minutes=2)
# A limit hit this soon after a resume is the first run after it hitting again: the same pause, extended.
EXTEND_WINDOW = timedelta(minutes=30)
# A stated reset time this recently past has just happened (the run was ending as it did): not tomorrow's.
JUST_PASSED = timedelta(minutes=10)
WEEK = timedelta(days=7)
ASK_RETRY = timedelta(minutes=15)

DECISION_TITLE = "Claude usage limit keeps pausing the fleet: upgrade, slow down, or accept?"

_MESSAGE = re.compile(r"You(?:['’]ve| have) hit your [^\n·]{0,60}?\blimit\b[^\n]*", re.IGNORECASE)
_API_ERROR = re.compile(
    r"\brate_limit_error\b|\boverloaded_error\b"
    r"|\bAPI Error\b[^\n]{0,80}?(?:\b429\b|\b529\b|\boverloaded\b|\brate[ _-]?limit)",
    re.IGNORECASE)
_API_ERROR_LINE = re.compile(r"^(?:Error:\s*)?API Error\b", re.IGNORECASE)
_API_STATUSES = (429, 529)
_SHORT_RESULT = 300  # a successful-looking result is the limit only when it is nothing but the message
_TAIL_LINES = 5
_RESETS = re.compile(
    r"\bresets?(?:\s+at)?\s+"
    r"(?:(?P<month>jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(?P<day>\d{1,2}),?\s*(?:at\s+)?)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<half>[ap]\.?m\.?)?"
    r"(?:\s*\((?P<zone>[^)\n]+)\))?",
    re.IGNORECASE)
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")


def log(msg: str) -> None:
    print(msg, flush=True)


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(when: datetime) -> str:
    return when.astimezone(UTC).isoformat(timespec="seconds")


def _time(value) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


# ------------------------------------------------------------------ recognising a limit end

@dataclass(frozen=True)
class Limit:
    """A run that ended on a usage limit: `message` is what said so, `reset_at` the stated reset time (or None)."""
    message: str
    reset_at: datetime | None


def reset_time(message: str, now: datetime | None = None) -> datetime | None:
    """The reset time `message` states ("resets 8:50pm (Europe/London)", "resets Dec 8 at 9am (...)"), in UTC; the
    next such time after `now` (just passed counts as now). Without a time zone, the host's. None when none is stated
    or it cannot be read."""
    now = (now or _now()).astimezone(UTC)
    match = _RESETS.search(message or "")
    if not match or not (match["half"] or match["minute"]):
        return None
    try:
        zone = ZoneInfo(match["zone"].strip()) if match["zone"] else None
        hour, minute = int(match["hour"]), int(match["minute"] or 0)
        if match["half"]:
            if not 1 <= hour <= 12:
                return None
            hour = hour % 12 + (12 if match["half"].lower().startswith("p") else 0)
        local_now = now.astimezone(zone)

        def instants(day):
            """The UTC instants of that wall-clock time on `day`: two when the clock goes back over it."""
            for fold in (0, 1):
                wall = datetime(day.year, day.month, day.day, hour, minute, fold=fold)
                aware = wall.replace(tzinfo=zone) if zone else wall.astimezone()
                yield aware.astimezone(UTC)

        if match["month"]:
            month, day = _MONTHS.index(match["month"].lower()) + 1, int(match["day"])
            days = [datetime(local_now.year + extra, month, day).date() for extra in (0, 1)]
        else:
            days = [local_now.date() + timedelta(days=extra) for extra in (-1, 0, 1)]
        for day in days:
            for instant in instants(day):
                if instant > now:
                    return instant
                if now - instant <= JUST_PASSED:
                    return now
    except (ValueError, KeyError, OSError):  # an unknown zone or an impossible date: no time is better than a wrong one
        return None
    return None


def _result_payload(output: str) -> tuple[dict | None, list[str]]:
    """The CLI's `--output-format json` result object in `output` (stderr shares the file), and the other lines."""
    try:
        whole = json.loads(output)
    except ValueError:
        whole = None
    if isinstance(whole, dict) and whole.get("type") == "result":
        return whole, []
    payload, others = None, []
    for line in output.splitlines():
        try:
            value = json.loads(line) if line.lstrip().startswith("{") else None
        except ValueError:
            value = None
        if isinstance(value, dict) and value.get("type") == "result":
            payload = value
        elif line.strip():
            others.append(line.strip())
    return payload, others


def detect(output: str | None, now: datetime | None = None) -> Limit | None:
    """Whether a `claude` run that wrote `output` ended on a usage limit: the CLI's limit message, or the API's
    rate-limit or overloaded error. An agent's own final message that only quotes either is not one: a result that
    did not end in error counts only when it is nothing but the message."""
    payload, others = _result_payload(output or "")
    found: str | None = None
    if payload is not None:
        result = str(payload.get("result") or "").strip()
        if payload.get("is_error") or str(payload.get("subtype") or "").startswith("error"):
            text = "\n".join([result, *[str(e) for e in payload.get("errors") or []], *others[-_TAIL_LINES:]])
            if payload.get("api_error_status") in _API_STATUSES or _MESSAGE.search(text) or _API_ERROR.search(text):
                found = text.strip() or f"API error {payload.get('api_error_status')}"
        elif len(result) <= _SHORT_RESULT and "VERDICT:" not in result and (
                _MESSAGE.match(result) or (_API_ERROR_LINE.match(result) and _API_ERROR.search(result))):
            found = result
    else:
        for line in others[-_TAIL_LINES:]:
            if _MESSAGE.match(line) or (_API_ERROR_LINE.match(line) and _API_ERROR.search(line)):
                found = line
    if found is None:
        return None
    message = _MESSAGE.search(found)
    shown = (message.group(0) if message else found.splitlines()[0])[:200]
    return Limit(shown, reset_time(shown, now))


# ------------------------------------------------------------------ the one record

def record_path() -> Path:
    return lease.state_dir() / RECORD_FILE


def load() -> dict:
    try:
        data = json.loads(record_path().read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(record: dict) -> None:
    path = record_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({k: v for k, v in record.items() if v not in (None, [], {})}, sort_keys=True))
    os.replace(tmp, path)


def resumes_at(record: dict | None = None) -> datetime | None:
    """When the set pause ends (RESUME_DELAY after its reset time), or None when none is set."""
    reset = _time((load() if record is None else record).get("reset_at"))
    return None if reset is None else reset + RESUME_DELAY


def holds(now: datetime | None = None) -> bool:
    """True while the pause holds: no agent may start."""
    until = resumes_at()
    return until is not None and (now or _now()) < until


def _recent_hits(record: dict, now: datetime) -> list[datetime]:
    return [t for t in map(_time, record.get("hits") or []) if t is not None and now - t < WEEK + timedelta(days=1)]


def summary(now: datetime | None = None) -> dict:
    """What the dashboard shows: the current pause and the number of limit hits in the last 7 days."""
    now, record = now or _now(), load()
    until = resumes_at(record)
    paused = until is not None and now < until
    return {"paused": paused, "reset_at": record.get("reset_at") if paused else None,
            "since": record.get("since") if paused else None,
            "hits_last_7_days": sum(1 for t in _recent_hits(record, now) if now - t < WEEK)}


def _s3_client():
    import boto3
    from botocore.config import Config

    # A session of its own: boto3's default session is not safe to create clients on from several threads.
    return boto3.session.Session().client("s3", config=Config(
        connect_timeout=S3_TIMEOUT_SECONDS, read_timeout=S3_TIMEOUT_SECONDS, retries={"total_max_attempts": 2}))


def publish_status(now: datetime | None = None) -> None:
    """Writes the public status object to the dashboard bucket; does nothing when none is configured. Never raises."""
    try:
        bucket = config.get().dashboard_bucket
        if not bucket:
            return
        with lease.hold(f"{LOCK_NAME}-publish", wait=True):  # an older status must never overwrite a newer one
            facts = summary(now)
            _s3_client().put_object(Bucket=bucket, Key=STATUS_KEY, ContentType="application/json",
                                    Body=json.dumps({k: facts[k] for k in STATUS_FIELDS}).encode())
    except Exception as e:  # noqa: BLE001 -- publishing must never break the pause or the poller
        log(f"usage-limit: could not publish {STATUS_KEY}: {e!r}")


def _set_pause(limit: Limit, now: datetime) -> tuple[datetime, bool, bool | None]:
    """Writes the hit to the record. Returns (the reset time the pause now holds, whether the pause changed, whether
    a new hit extended an earlier pause -- None when there was no new hit)."""
    reset = limit.reset_at or now + DEFAULT_PAUSE
    with lease.hold(LOCK_NAME, wait=True):
        record = load()
        held = _time(record.get("reset_at"))
        if held is not None and now < held + RESUME_DELAY:  # another run of the same moment: one hit, one pause
            moved = limit.reset_at is not None and (not record.get("given") or reset > held)
            if moved:
                record.update(reset_at=_iso(reset), given=True)
                _save(record)
                log(f"usage-limit: the pause now holds until the reset at {_iso(reset)}")
            return _time(record["reset_at"]), moved, None
        # When the last pause ended: when the poller cleared it, or (not cleared yet) when it was due to.
        ended = held + RESUME_DELAY if held is not None else _time(record.get("resumed_at"))
        extended = bool(record.get("since")) and ended is not None and now - ended <= EXTEND_WINDOW
        record.update(reset_at=_iso(reset), given=limit.reset_at is not None, resumed_at=None,
                      since=record["since"] if extended else _iso(now),
                      hits=[_iso(t) for t in _recent_hits(record, now)] + [_iso(now)])
        _save(record)
    return reset, True, extended


def record_hit(limit: Limit, now: datetime | None = None) -> datetime:
    """Sets (or extends) the pause for a run that hit the limit and, when the pause changed, publishes the status and
    asks the owner when that is due. Returns the reset time the pause now holds."""
    now = now or _now()
    reset, changed, extended = _set_pause(limit, now)
    if not changed:  # another run of the same moment, with nothing new to say
        return reset
    publish_status(now)
    if extended is not None:  # a new hit; else only the held pause's reset moved
        stated = "" if limit.reset_at else ", none given: 30 minutes"
        log(f"usage-limit: {'pause extended' if extended else 'PAUSE'}: no agent starts until "
            f"{_iso(reset + RESUME_DELAY)} (reset {_iso(reset)}{stated}): {limit.message}")
    ask_owner_if_due(now)  # a moved reset can be what makes the pause a long one
    return reset


def end_of_run(output_path: str | Path, now: datetime | None = None) -> None:
    """The end of every agent run (dispatch.run_bounded()). A run that ended on a usage limit sets the pause and is
    cut short by pool.defer() (raises pool.UsageLimited). Any other end closes the last resumed pause."""
    try:
        output = Path(output_path).read_text(errors="replace")
    except OSError:
        return
    limit = detect(output, now)
    if limit is None:
        if output and load().get("resumed_at"):
            with lease.hold(LOCK_NAME, wait=True):
                record = load()
                if record.get("resumed_at"):
                    record.update(resumed_at=None, since=None)
                    _save(record)
        return
    reset = record_hit(limit, now)
    pool.defer(f"Claude usage limit, resets {_iso(reset)}", pool.UsageLimited)


def defer_if_held() -> None:
    """For a dispatch that would change an item's state (or check out a repo) before its agent starts: while the
    pause holds it is deferred before it does either."""
    if holds():
        pool.defer("Claude usage limit pause", pool.UsageLimited)


def remember_pr(repo: str, number: int) -> None:
    """The PR's dispatch was cut short by the pause: it is run again on resume. Never raises."""
    try:
        with lease.hold(LOCK_NAME, wait=True):
            record = load()
            prs = record.get("prs") or []
            if record and [repo, int(number)] not in prs:
                record["prs"] = prs + [[repo, int(number)]]
                _save(record)
    except Exception as e:  # noqa: BLE001 -- the deferral must still happen
        log(f"usage-limit: could not remember {repo}#{number}: {e!r}")


def remember_epic(repo: str, number: int, answered: bool = False) -> None:
    """An epic's planner was cut short: it is run again on resume. `answered`: it was cut off in the startup release
    of an owner answer, so the epic is still `needs-human` (else it has no state, or is `ready`). Never raises."""
    try:
        with lease.hold(LOCK_NAME, wait=True):
            record = load()
            added = False
            for key in ("epics", "answered") if answered else ("epics",):
                entries = record.get(key) or []
                if [repo, int(number)] not in entries:
                    record[key] = entries + [[repo, int(number)]]
                    added = True
            if added:
                _save(record)
    except Exception as e:  # noqa: BLE001 -- the deferral must still happen
        log(f"usage-limit: could not remember the epic {repo}#{number}: {e!r}")


def remembered_epics() -> list[tuple[str, int]]:
    return [(r, int(n)) for r, n in load().get("epics") or []]


def is_answered_epic(repo: str, number: int) -> bool:
    return [repo, int(number)] in (load().get("answered") or [])


def remember_targets(repo: str, number: int, targets: list[str]) -> None:
    """The other repos listed in the brief of an epic's cut-off planner, for the run again. Never raises."""
    try:
        with lease.hold(LOCK_NAME, wait=True):
            record = load()
            kept = record.get("targets") or {}
            key = f"{repo}#{int(number)}"
            if kept.get(key, []) != list(targets):
                kept.pop(key, None)
                if targets:
                    kept[key] = list(targets)
                record["targets"] = kept
                _save(record)
    except Exception as e:  # noqa: BLE001 -- the deferral must still happen
        log(f"usage-limit: could not remember the target repos of the epic {repo}#{number}: {e!r}")


def remembered_targets(repo: str, number: int) -> list[str]:
    return list((load().get("targets") or {}).get(f"{repo}#{int(number)}") or [])


def forget_epic(repo: str, number: int) -> None:
    with lease.hold(LOCK_NAME, wait=True):
        record = load()
        for key in ("epics", "answered"):
            record[key] = [e for e in record.get(key) or [] if e != [repo, int(number)]]
        (record.get("targets") or {}).pop(f"{repo}#{int(number)}", None)
        _save(record)


def take_resume(now: datetime | None = None) -> dict | None:
    """Clears a pause whose end has passed and returns {"prs": [(repo, number)]} to run again, else None. Only one
    caller gets it."""
    now = now or _now()
    until = resumes_at()
    if until is None or now < until:
        return None
    with lease.hold(LOCK_NAME, wait=True):
        record = load()
        until = resumes_at(record)
        if until is None or now < until:
            return None
        prs = [(r, int(n)) for r, n in record.get("prs") or []]
        record.update(reset_at=None, given=None, prs=None, resumed_at=_iso(now))
        _save(record)
    log(f"usage-limit: RESUME: the pause since {record.get('since')} is over, running what was deferred")
    publish_status(now)
    return {"prs": prs}


# ------------------------------------------------------------------ the owner's decision

def _limits() -> tuple[int, int]:
    """(days in 7 with a hit, seconds one pause may last) before the owner is asked, from fleet-bounds.yml."""
    try:
        manifest = bounds.load_manifest(bounds.REPO_ROOT)
        return int(manifest["USAGE_LIMIT_DECISION_DAYS"]), int(manifest["USAGE_LIMIT_LONG_PAUSE_SECONDS"])
    except (OSError, ValueError, KeyError):
        return (bounds.DEFAULT_NUMERIC["USAGE_LIMIT_DECISION_DAYS"],
                bounds.DEFAULT_NUMERIC["USAGE_LIMIT_LONG_PAUSE_SECONDS"])


def ask_reasons(record: dict, now: datetime, after: datetime | None = None) -> list[str]:
    """Why the owner must be asked, from the hits (and pause) after `after`; empty when nothing is due."""
    days_needed, longest = _limits()
    hits = [t for t in _recent_hits(record, now) if after is None or t > after]
    days = {t.date() for t in hits if (now.date() - t.date()).days < WEEK.days}
    reasons = []
    if len(days) >= days_needed:
        reasons.append(f"The limit was hit on {len(days)} of the last 7 days.")
    since, reset = _time(record.get("since")), _time(record.get("reset_at"))
    if since is not None and (after is None or since > after):
        end = max(reset, now) if reset is not None else None
        if end is not None and (end - since).total_seconds() > longest:
            reasons.append(f"The pause that began at {_iso(since)} lasts until {_iso(end)}, longer than "
                           f"{longest / 3600:g} hours.")
    return reasons


def is_decision_issue(repo: str, title: str | None) -> bool:
    """True for the usage-limit decision issue itself: it is the owner's, never triaged."""
    from consumer.capability_gap import FLEET_REPO

    return repo == FLEET_REPO and (title or "").strip() == DECISION_TITLE


def close_answered(number: int, option: str) -> bool:
    """The owner chose `option` on the decision issue: there is nothing for an agent to build, so it is closed."""
    from consumer.capability_gap import FLEET_REPO
    from consumer.routes import CLOSED
    from consumer.transition import Item, transition

    said = _gh(["issue", "comment", str(number), "--body",
                f"Recorded: **{option}**. Closing this; it is reopened if the limit keeps being hit after this.\n\n"
                f"(via {PRODUCT_NAME})"])
    return said.returncode == 0 and transition(Item(FLEET_REPO, number), CLOSED)


def _issue_body(record: dict, now: datetime, reasons: list[str]) -> str:
    count = sum(1 for t in _recent_hits(record, now) if now - t < WEEK)
    return (
        "The Claude usage limit keeps stopping the fleet. While it is reached no agent runs in any repo, and the "
        "fleet shares the subscription with your own Claude Code sessions, so it stops you too.\n\n"
        + "\n".join(f"- {r}" for r in reasons)
        + f"\n- Limit hits in the last 7 days: {count} (as of {_iso(now)}).\n\n"
        "There is no code to build here: do not dispatch an implementer. Choose an option in a comment.\n\n"
        "### Done-when\n- [ ] The owner has chosen an option in a comment and it is in effect\n\n"
        f"(via {PRODUCT_NAME})")


def _decision_comment() -> str:
    from consumer.decision import format_decision_comment
    from consumer.decision_options import DecisionOption, DecisionOptions

    return format_decision_comment(DecisionOptions(
        "The fleet keeps hitting the Claude usage limit. What should change?",
        [
            DecisionOption(
                "Upgrade the plan",
                "Move the Claude subscription to a larger plan, then say so here. The fleet keeps its pace and your "
                "own sessions are stopped less often.", True),
            DecisionOption(
                "Lower `FLEET_MAX_CONCURRENCY`",
                "Run fewer agents at once: set the new value in the poller's environment and restart it, then say so "
                "here. Costs nothing more; work takes longer.", False),
            DecisionOption(
                "Accept the pauses",
                "Change nothing: the fleet keeps pausing until each reset and resumes by itself. Close this issue; "
                "it is reopened only if the limit keeps being hit after that.", False),
        ]))


def _gh(args: list[str]) -> subprocess.CompletedProcess:
    from consumer.capability_gap import FLEET_REPO
    from consumer.credentials import env_for

    return subprocess.run(["gh", *args, "--repo", FLEET_REPO], check=False, env=env_for(FLEET_REPO), capture_output=True,
                          text=True, timeout=120)


def _ask(number: int) -> bool:
    """Posts the question, with its fixed options, on the issue and puts it at `needs-human`. No decider runs: the
    options are set, and no agent may start now."""
    from consumer.capability_gap import FLEET_REPO
    from consumer.escalate import decide
    from consumer.transition import Item

    return bool(decide(Item(FLEET_REPO, number), reserved=DECISION_TITLE, fallback_comment=_decision_comment(),
                       propose=False))


def _file_or_reuse(record: dict, now: datetime) -> dict | None:
    """Opens, updates or reopens the one decision issue. Returns the record's new `decision` ({number, asked}), or
    None when GitHub could not be written."""
    from consumer import capability_gap

    known = record.get("decision") or {}
    number, asked = known.get("number"), bool(known.get("asked"))
    reasons = ask_reasons(record, now)
    if number:
        view = _gh(["issue", "view", str(number), "--json", "state,closedAt"])
        if view.returncode != 0:
            return None
        data = json.loads(view.stdout)
        if str(data.get("state")).upper() == "CLOSED":
            reasons = ask_reasons(record, now, after=_time(data.get("closedAt")) or now)
            if not reasons:
                return known  # the owner closed it, and what has happened since does not reach the numbers again
            if _gh(["issue", "reopen", str(number)]).returncode != 0:
                return None
            asked = False
        if _gh(["issue", "edit", str(number), "--body", _issue_body(record, now, reasons)]).returncode != 0:
            return None
    else:
        created: list[int] = []
        number = capability_gap.file_capability_gap(
            DECISION_TITLE, _issue_body(record, now, reasons), comment_existing=False, filed=created)
        if number is None:
            return None
    if not asked:
        asked = _ask(number)
    return {"number": number, "asked": True} if asked else None


def ask_owner_if_due(now: datetime | None = None) -> None:
    """Opens (or reuses) the owner's decision issue when the numbers are reached. A failed write is retried by
    retry_ask(). Never raises."""
    now = now or _now()
    try:
        with lease.hold(f"{LOCK_NAME}-ask", wait=True):
            record = load()
            if not ask_reasons(record, now):
                return
            try:
                decision = _file_or_reuse(record, now)
            except Exception as e:  # noqa: BLE001
                log(f"usage-limit: the owner decision could not be written: {e!r}")
                decision = None
            with lease.hold(LOCK_NAME, wait=True):
                latest = load()
                latest["ask_pending"] = None if decision else _iso(now)
                if decision:
                    latest["decision"] = decision
                _save(latest)
            if decision:
                log(f"usage-limit: owner decision in the fleet repo: #{decision['number']}")
    except Exception as e:  # noqa: BLE001 -- asking must never break the deferral or the poller
        log(f"usage-limit: could not ask the owner: {e!r}")


def retry_ask(now: datetime | None = None) -> None:
    """Retries a decision issue write that failed, at most every ASK_RETRY. Never raises."""
    now = now or _now()
    failed = _time(load().get("ask_pending"))
    if failed is not None and now - failed >= ASK_RETRY:
        ask_owner_if_due(now)
