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
    auth_since    since when Claude cannot authenticate, while it cannot; `auth_message` is what the run said and
                  `auth_probed_at` when that was last checked
    auth_issue    the lost-login notice in the fleet repo; `auth_notice_pending` when writing it last failed; retried

`summary()` gives the facts a dashboard shows: the current pause and the hits of the last 7 days. With `[aws]
dashboard_bucket` configured, `publish_status()` writes STATUS_FIELDS of them to STATUS_KEY in that bucket: at poller
start, when a pause is set or extended, on resume and on the 15-minute check pass. The bucket is public, so nothing
else goes in.

When the limit is hit on USAGE_LIMIT_DECISION_DAYS or more of the last 7 days, or one pause lasts longer than
USAGE_LIMIT_LONG_PAUSE_SECONDS (both in fleet-bounds.yml), the owner gets one decision issue in the fleet repo. It is
reused: its text is updated while it is open, and a closed one is reopened only for hits made after it was closed.
It is never triaged: the owner's reply choosing an option closes it (`close_answered()`).

A GitHub rate limit is the same pause (`github_reset_at` in the record): once the App installation's quota is spent,
every `gh` call fails until a known reset, so a failed read then says nothing about the item. `defer_for_github()`,
called by reads.read() before and after each try, recognises the limit in gh's error (primary or secondary), sets
the pause until the reset `gh api rate_limit` gives (free, and answered while limited; else GITHUB_DEFAULT_PAUSE,
never more than GITHUB_MAX_PAUSE) and cuts the work short through pool.defer(), as a Claude limit does. While it
holds (`github_holds()`) no read is tried, no message is handled, no check pass runs, the retry path charges nothing
and no fleet fault is filed; the resume runs again what was deferred. It is not a Claude hit: it adds no `hits` and
never asks the owner.

A lost Claude login (expired or missing, or a rejected API key) is the same pause with no known end (`auth_since` in
the record): `end_of_run()` recognises it with `detect_auth()`. While it holds, the poller's receive loop asks every
AUTH_PROBE_INTERVAL whether Claude authenticates again (`probe_login()`: one minimal run, free while it fails) and
`take_resume()` then runs again what was deferred. The owner gets one notice in the fleet repo (AUTH_TITLE), reused:
reopened for a later loss, closed when the login is back.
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

from consumer import bounds, config, fleet_events, lease, pool
from consumer.branding import PRODUCT_NAME
from consumer.reads import COULD_NOT_READ, error_line

RECORD_FILE = "usage-limit.json"
LOCK_NAME = "usage-limit"
STATUS_KEY = "fleet-status.json"  # deploy/terraform grants s3:PutObject on this key only
STATUS_FIELDS = ("paused", "reset_at", "hits_last_7_days", "login_lost")
S3_TIMEOUT_SECONDS = 5  # publishing runs in the receive loop: a slow S3 must not hold it up
DEFAULT_PAUSE = timedelta(minutes=30)
RESUME_DELAY = timedelta(minutes=2)
# A limit hit this soon after a resume is the first run after it hitting again: the same pause, extended.
EXTEND_WINDOW = timedelta(minutes=30)
# A stated reset time this recently past has just happened (the run was ending as it did): not tomorrow's.
JUST_PASSED = timedelta(minutes=10)
WEEK = timedelta(days=7)
ASK_RETRY = timedelta(minutes=15)
GITHUB_DEFAULT_PAUSE = timedelta(minutes=10)  # no exhausted quota read (a secondary limit, or rate_limit unread)
GITHUB_MAX_PAUSE = timedelta(hours=1)  # the primary quota is hourly
_GITHUB_LIMIT = re.compile(r"\bAPI rate limit exceeded\b|\bexceeded a secondary rate limit\b", re.IGNORECASE)

AUTH_PROBE_INTERVAL = timedelta(minutes=5)
AUTH_PROBE_TIMEOUT_SECONDS = 60
AUTH_PROBE_COMMAND = ("claude", "-p", "Reply with OK.", "--output-format", "json", "--model", "haiku", "--tools", "",
                      "--no-session-persistence")
AUTH_COMMAND = "claude auth login"
AUTH_TITLE = f"The fleet cannot authenticate to Claude: run `{AUTH_COMMAND}` on the fleet's machine"
# The CLI's own words for it, read only from a result that ended in error.
_AUTH_MESSAGE = re.compile(
    r"^(?:Not logged in\b|Invalid API key\b|Failed to authenticate\b|OAuth (?:token|session)\b[^\n]{0,40}?\b"
    r"(?:expired|revoked)\b|API Error:\s*401\b)|\bPlease run /login\b", re.IGNORECASE)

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


def detect_auth(output: str | None) -> str | None:
    """What said so, when a `claude` run that wrote `output` ended because Claude could not authenticate, else None.
    A result that did not end in error is never one, whatever it quotes."""
    payload, others = _result_payload(output or "")
    if payload is None:
        return next((line[:200] for line in others[-_TAIL_LINES:] if _AUTH_MESSAGE.match(line)), None)
    if not (payload.get("is_error") or str(payload.get("subtype") or "").startswith("error")):
        return None
    result = str(payload.get("result") or "").strip()
    if (payload.get("api_error") == "no_credential" or payload.get("api_error_type") == "authentication_error"
            or payload.get("api_error_status") == 401 or _AUTH_MESSAGE.search(result)):
        return (result.splitlines()[0] if result else "authentication error")[:200]
    return None


def probe_login() -> tuple[bool | None, str]:
    """Whether Claude authenticates now, from one minimal run: (True, "") when it does (a usage limit means it did),
    (False, what it said) when it does not, (None, why) when the run could not tell. Never raises."""
    try:
        state = lease.state_dir()
        state.mkdir(parents=True, exist_ok=True)
        result = subprocess.run(list(AUTH_PROBE_COMMAND), cwd=state, capture_output=True, text=True,
                                stdin=subprocess.DEVNULL, timeout=AUTH_PROBE_TIMEOUT_SECONDS)
    except Exception as e:  # noqa: BLE001 -- an unanswered probe says nothing either way
        return None, repr(e)
    output = f"{result.stdout}\n{result.stderr}"
    message = detect_auth(output)
    if message:
        return False, message
    payload, _ = _result_payload(output)
    if (payload is not None and not payload.get("is_error")) or detect(output) is not None:
        return True, ""
    return None, output.strip()[-200:]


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
    """When the set pause ends (RESUME_DELAY after its later reset time, Claude's or GitHub's), or None when none is
    set."""
    record = load() if record is None else record
    resets = [t for t in (_time(record.get("reset_at")), _time(record.get("github_reset_at"))) if t is not None]
    return max(resets) + RESUME_DELAY if resets else None


def holds(now: datetime | None = None) -> bool:
    """True while the pause holds: no agent may start."""
    if load().get("auth_since"):
        return True
    until = resumes_at()
    return until is not None and (now or _now()) < until


def _recent_hits(record: dict, now: datetime) -> list[datetime]:
    return [t for t in map(_time, record.get("hits") or []) if t is not None and now - t < WEEK + timedelta(days=1)]


def summary(now: datetime | None = None) -> dict:
    """What the dashboard shows: the current pause and the number of limit hits in the last 7 days."""
    now, record = now or _now(), load()
    until = resumes_at(record)
    timed = until is not None and now < until
    lost = bool(record.get("auth_since"))
    return {"paused": timed or lost, "reset_at": _iso(until - RESUME_DELAY) if timed else None,
            "since": record.get("since") if timed else record.get("auth_since"), "login_lost": lost,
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
        fleet_events.pause_started(fleet_events.CLAUDE_PAUSE)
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
    message = detect_auth(output)
    if message is not None:
        record_auth_failure(message, now)
        pool.defer("Claude cannot authenticate", pool.UsageLimited)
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
        why = "Claude login pause" if load().get("auth_since") else "Claude usage limit pause"
        pool.defer("GitHub rate-limit pause" if github_holds() else why, pool.UsageLimited)


# ------------------------------------------------------------------ a lost Claude login

def record_auth_failure(message: str, now: datetime | None = None) -> None:
    """Sets the pause for a run that could not authenticate. Only the run that begins it publishes and tells the
    owner."""
    now = now or _now()
    with lease.hold(LOCK_NAME, wait=True):
        record = load()
        if record.get("auth_since"):
            return
        record.update(auth_since=_iso(now), auth_message=message, auth_probed_at=_iso(now))
        _save(record)
    log(f"usage-limit: PAUSE: Claude cannot authenticate ({message}): no agent starts until it can; "
        f"run `{AUTH_COMMAND}` on this machine")
    publish_status(now)
    tell_owner(now)


def login_lost_line() -> str | None:
    """The liveness report's line while the login is lost, else None."""
    record = load()
    if not record.get("auth_since"):
        return None
    return (f"- fleet -- Claude cannot authenticate since {record['auth_since']} ({record.get('auth_message')}): no "
            f"agent runs; run `{AUTH_COMMAND}` on the fleet's machine")


def is_login_issue(repo: str, title: str | None) -> bool:
    """True for the lost-login notice itself: it is the owner's, never triaged."""
    from consumer import reports

    return reports.holds_reports(repo) and (title or "").strip() == AUTH_TITLE


def _mentions() -> str:
    return " ".join(f"@{login}" for login in sorted(config.get().owner_logins))


def _login_body(record: dict) -> str:
    return (
        f"{_mentions()} Claude on the fleet's machine could not authenticate, at {record.get('auth_since')}: "
        f"`{record.get('auth_message')}`. No agent runs in any repo until it can.\n\n"
        f"On the fleet's machine, run:\n\n```\n{AUTH_COMMAND}\n```\n\n"
        "If the fleet uses `ANTHROPIC_API_KEY`, set a valid key in the poller's environment and restart it. "
        "`biffo-fleet doctor` checks the result. Nothing else is needed: the fleet checks every "
        f"{AUTH_PROBE_INTERVAL.seconds // 60} minutes, runs the deferred work and closes this issue.\n\n"
        "There is no code to build here: do not dispatch an implementer.\n\n"
        f"(via {PRODUCT_NAME})")


def _write_notice(record: dict) -> int | None:
    """Files the one notice, or reopens it. Returns its number, or None when GitHub could not be read or written."""
    from consumer import capability_gap

    repo = record["auth_issue_repo"] = _notice_repo(record.get("auth_issue_repo"))
    number = record.get("auth_issue")
    allowed = _may_reuse(number, repo) if number else False
    if allowed is COULD_NOT_READ:
        return None
    if allowed:  # one without the intake label is left alone, and the notice filed afresh
        view = _gh(["issue", "view", str(number), "--json", "state"], repo=repo)
        if view.returncode != 0:
            return None
        closed = str(json.loads(view.stdout).get("state")).upper() == "CLOSED"
        if closed and _gh(["issue", "reopen", str(number)], repo=repo).returncode != 0:
            return None
        if _gh(["issue", "comment", str(number), "--body", _login_body(record)], repo=repo).returncode != 0:
            return None
        return number
    return capability_gap.file_capability_gap(AUTH_TITLE, _login_body(record), comment_existing=False,
                                             repo=repo or None)


def tell_owner(now: datetime | None = None) -> None:
    """Tells the owner once per loss. A failed write is retried by retry_ask(). Never raises."""
    now = now or _now()
    try:
        with lease.hold(f"{LOCK_NAME}-ask", wait=True):
            record = load()
            if not record.get("auth_since"):
                return
            try:
                number = _write_notice(record)
            except Exception as e:  # noqa: BLE001
                log(f"usage-limit: the lost-login notice could not be written: {e!r}")
                number = None
            with lease.hold(LOCK_NAME, wait=True):
                latest = load()
                latest["auth_notice_pending"] = None if number else _iso(now)
                if number:
                    latest["auth_issue"] = number
                    latest["auth_issue_repo"] = record.get("auth_issue_repo")
                _save(latest)
            if number:
                log(f"usage-limit: the owner is told of the lost login in {record.get('auth_issue_repo')}: #{number}")
            else:
                log(f"usage-limit: the lost-login notice is not written:\n{_login_body(record)}")
    except Exception as e:  # noqa: BLE001 -- telling must never break the deferral or the poller
        log(f"usage-limit: could not tell the owner of the lost login: {e!r}")


def _close_notice(number: int) -> None:
    """The login is back: the notice is closed. Never raises; one left open is reused by the next loss."""
    try:
        from consumer.routes import CLOSED
        from consumer.transition import Item, transition

        repo = _notice_repo(load().get("auth_issue_repo"))
        if _may_reuse(number, repo) is not True:  # no intake label, or unreadable
            log(f"usage-limit: the lost-login notice #{number} is left alone: not known to carry the intake label")
            return
        said = _gh(["issue", "comment", str(number), "--body",
                    f"Claude authenticates again; the deferred work is running.\n\n(via {PRODUCT_NAME})"], repo=repo)
        if said.returncode != 0 or not transition(Item(repo, number), CLOSED):
            log(f"usage-limit: the lost-login notice #{number} could not be closed")
    except Exception as e:  # noqa: BLE001
        log(f"usage-limit: the lost-login notice #{number} could not be closed: {e!r}")


def _login_returned(now: datetime) -> bool:
    """While the login is lost, probes it every AUTH_PROBE_INTERVAL; True when this call ended that pause."""
    record = load()
    if not record.get("auth_since"):
        return False
    probed = _time(record.get("auth_probed_at"))
    if probed is not None and now - probed < AUTH_PROBE_INTERVAL:
        return False
    works, _ = probe_login()
    with lease.hold(LOCK_NAME, wait=True):
        record = load()
        if not record.get("auth_since"):
            return False
        if not works:
            record["auth_probed_at"] = _iso(now)
            _save(record)
            return False
        since, number = record["auth_since"], record.get("auth_issue")
        record.update(auth_since=None, auth_message=None, auth_probed_at=None, auth_notice_pending=None)
        _save(record)
    log(f"usage-limit: RESUME: Claude authenticates again (lost since {since})")
    publish_status(now)
    if number:
        _close_notice(number)
    return True


# ------------------------------------------------------------------ a GitHub rate limit

def github_holds(now: datetime | None = None) -> bool:
    """True while a GitHub rate-limit pause holds: a failed gh call says nothing about the item."""
    reset = _time(load().get("github_reset_at"))
    return reset is not None and (now or _now()) < reset + RESUME_DELAY


def _github_reset() -> datetime | None:
    """When the exhausted GitHub quota resets: the latest reset of the `gh api rate_limit` resources with nothing
    remaining. None when none is exhausted (a secondary limit) or it cannot be read. The install-wide notices' repo
    stands for every repo's."""
    from consumer import reports
    from consumer.credentials import env_for

    try:
        repo = reports.install_repo()
        if not reports.named(repo, "reading the GitHub rate limit's reset"):
            return None
        result = subprocess.run(["gh", "api", "rate_limit", "--jq", ".resources"], env=env_for(repo),
                                capture_output=True, text=True, timeout=30)
        resources = json.loads(result.stdout) if result.returncode == 0 else {}
        resets = [int(r["reset"]) for r in resources.values() if isinstance(r, dict) and r.get("remaining") == 0]
    except Exception as e:  # noqa: BLE001 -- the default pause stands in
        log(f"github-rate-limit: the reset time could not be read: {e!r}")
        return None
    return datetime.fromtimestamp(max(resets), UTC) if resets else None


def github_limited(error, now: datetime | None = None) -> bool:
    """Whether `error` (a failed gh call's stderr) is a GitHub rate limit; if so the pause is set (or moved to a later
    reset). Never raises."""
    if not _GITHUB_LIMIT.search(str(error or "")):
        return False
    now = now or _now()
    try:
        if github_holds(now):
            return True
        reset = min(max(_github_reset() or now + GITHUB_DEFAULT_PAUSE, now), now + GITHUB_MAX_PAUSE)
        with lease.hold(LOCK_NAME, wait=True):
            record = load()
            held = _time(record.get("github_reset_at"))
            if held is not None and held >= reset:
                return True
            record["github_reset_at"] = _iso(reset)
            _save(record)
            if held is None or now >= held + RESUME_DELAY:  # not an extension of a pause that holds
                fleet_events.pause_started(fleet_events.GITHUB_PAUSE)
        log(f"github-rate-limit: PAUSE: no gh work and no agent until {_iso(reset + RESUME_DELAY)} "
            f"(reset {_iso(reset)}): {error_line(error)[:200]}")
        publish_status(now)
    except Exception as e:  # noqa: BLE001 -- the call still failed; the caller goes on as for any failure
        log(f"github-rate-limit: the pause could not be set: {e!r}")
    return True


def defer_for_github(error=None) -> None:
    """For a gh call about to be made (no `error`) or that failed with `error`: a GitHub rate limit in `error` sets
    the pause, and while the pause holds the work is cut short (raises pool.UsageLimited) and run again after it."""
    if (error is not None and github_limited(error)) or github_holds():
        pool.defer("GitHub rate-limit pause", pool.UsageLimited)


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
    """Clears a pause whose end has passed (or whose lost login is back) and returns {"prs": [(repo, number)]} to
    run again, else None. Only one caller gets it."""
    now = now or _now()
    login_back = _login_returned(now)
    if load().get("auth_since"):
        return None
    until = resumes_at()
    if (until is None and not login_back) or (until is not None and now < until):
        return None
    with lease.hold(LOCK_NAME, wait=True):
        record = load()
        until = resumes_at(record)
        if record.get("auth_since") or (until is None and not login_back) or (until is not None and now < until):
            return None
        prs = [(r, int(n)) for r, n in record.get("prs") or []]
        claude = bool(record.get("reset_at"))  # a GitHub-only pause is no Claude pause to extend or close
        if claude:
            fleet_events.pause_ended(fleet_events.CLAUDE_PAUSE)
        if record.get("github_reset_at"):
            fleet_events.pause_ended(fleet_events.GITHUB_PAUSE)
        record.update(reset_at=None, given=None, github_reset_at=None, prs=None,
                      resumed_at=_iso(now) if claude else record.get("resumed_at"))
        _save(record)
    if until is not None:
        began = f" since {record.get('since')}" if claude else " for the GitHub rate limit"
        log(f"usage-limit: RESUME: the pause{began} is over, running what was deferred")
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
    from consumer import reports

    return reports.holds_reports(repo) and (title or "").strip() == DECISION_TITLE


def close_answered(number: int, option: str) -> bool:
    """The owner chose `option` on the decision issue: there is nothing for an agent to build, so it is closed."""
    from consumer.routes import CLOSED
    from consumer.transition import Item, transition

    repo = _notice_repo((load().get("decision") or {}).get("repo"))
    said = _gh(["issue", "comment", str(number), "--body",
                f"Recorded: **{option}**. Closing this; it is reopened if the limit keeps being hit after this.\n\n"
                f"(via {PRODUCT_NAME})"], repo=repo)
    return said.returncode == 0 and transition(Item(repo, number), CLOSED)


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


def _notice_repo(recorded: str | None = None) -> str:
    """The repo of an install-wide notice: where it is recorded as filed while that can still hold one, else
    reports.install_repo()."""
    from consumer import reports

    return recorded if recorded and reports.holds_reports(recorded) else reports.install_repo()


def _gh(args: list[str], repo: str | None = None) -> subprocess.CompletedProcess:
    from consumer import reports
    from consumer.credentials import env_for

    repo = repo or _notice_repo()
    if not reports.named(repo, f"gh {' '.join(args[:2])}"):
        return subprocess.CompletedProcess(["gh", *args], 1, "", "no repo to write to")
    return subprocess.run(["gh", *args, "--repo", repo], check=False, env=env_for(repo), capture_output=True,
                          text=True, timeout=120)


def _may_reuse(number: int, repo: str | None = None):
    """intake.may_reuse() for an issue this module recorded: True, False or COULD_NOT_READ."""
    from consumer import intake

    return intake.may_reuse(repo or _notice_repo(), number)


def _ask(number: int, repo: str | None = None) -> bool:
    """Posts the question, with its fixed options, on the issue and puts it at `needs-human`. No decider runs: the
    options are set, and no agent may start now."""
    from consumer.escalate import decide
    from consumer.transition import Item

    return bool(decide(Item(repo or _notice_repo(), number), reserved=DECISION_TITLE, fallback_comment=_decision_comment(),
                       propose=False))


def _file_or_reuse(record: dict, now: datetime) -> dict | None:
    """Opens, updates or reopens the one decision issue. Returns the record's new `decision` ({number, asked}), or
    None when GitHub could not be written."""
    from consumer import capability_gap

    known = record.get("decision") or {}
    number, asked = known.get("number"), bool(known.get("asked"))
    repo = _notice_repo(known.get("repo"))
    if known.get("repo") and known["repo"] != repo:  # filed in a repo that can no longer hold it
        number, asked = None, False
    reasons = ask_reasons(record, now)
    if number:
        view = _gh(["issue", "view", str(number), "--json", "state,closedAt"], repo=repo)
        if view.returncode != 0:
            return None
        data = json.loads(view.stdout)
        closed = str(data.get("state")).upper() == "CLOSED"
        if closed:
            reasons = ask_reasons(record, now, after=_time(data.get("closedAt")) or now)
            if not reasons:
                return known  # the owner closed it, and what has happened since does not reach the numbers again
        allowed = _may_reuse(number, repo)
        if allowed is COULD_NOT_READ:
            return None
        if not allowed:  # no intake label: left alone, and the question filed afresh
            number, asked = None, False
        else:
            if closed:
                if _gh(["issue", "reopen", str(number)], repo=repo).returncode != 0:
                    return None
                asked = False
            if _gh(["issue", "edit", str(number), "--body", _issue_body(record, now, reasons)], repo=repo).returncode != 0:
                return None
    if not number:
        created: list[int] = []
        number = capability_gap.file_capability_gap(
            DECISION_TITLE, _issue_body(record, now, reasons), comment_existing=False, filed=created, repo=repo or None)
        if number is None:
            log(f"usage-limit: not written: {DECISION_TITLE}: {' '.join(reasons)}")
            return None
    if not asked:
        asked = _ask(number, repo)
    if not asked:
        return None
    from consumer import reports

    # The repo is recorded only with no fleet repo set: a fleet repo's record is as it was.
    return {"number": number, "asked": True, **({} if reports.fleet_repo() else {"repo": repo})}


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
    """Retries a decision issue or lost-login notice write that failed, at most every ASK_RETRY. Never raises."""
    now = now or _now()
    unsent = _time(load().get("auth_notice_pending"))
    if unsent is not None and now - unsent >= ASK_RETRY:
        tell_owner(now)
    failed = _time(load().get("ask_pending"))
    if failed is not None and now - failed >= ASK_RETRY:
        ask_owner_if_due(now)
