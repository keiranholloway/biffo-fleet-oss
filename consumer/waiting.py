"""The WAITING record and item waits (ADR-0020 path 3, replacing `depends-on:` labels).

An item that cannot proceed until other items change is at state `waiting`. Why it waits is one
fleet comment on the item, edited in place, that starts with a hidden `fleet-record` marker:

    <!-- fleet-record {"conditions": ["item(owner/repo#N)"], "reason": "..."} -->
    **Waiting on**
    - owner/repo#N

A condition `item(owner/repo#N)` is met when the target is closed, or when the target is an
issue still waiting for its post-merge step (POST_MERGE_REASON) whose PR has merged (for
a template repo the merge must also be in a published core-v* release). A target in the fleet's own repo
is met only once the running poller also has the commits that deliver it (self_deploy.running_includes()).
A PR (ADR-0020 path 6) can also wait on an event condition `event(check_suite, <head sha>)`: met when a
completed check suite for that sha is delivered (`recheck_check_suite()`), or, at poller startup, when no
check suite on it is pending. A met PR wait releases the PR through poll.dispatch_pr().
A PR whose diff could not be read waits on a timer instead (`recheck_at`, wait_for_diff_retry()), and is released
only once the timer is due and the diff reads. A PR the CodeQL gate could not judge waits the same way
(wait_for_code_scanning_retry()), and is also released before the timer is due, by a completed check suite on its
head, once the gate can judge it.

`wait_on()` is the one entry point and the only writer of record conditions: it validates
(target exists in an enabled repo, no cycle; chain depth is never refused), writes the
record, then transitions the item. An invalid wait puts the item at `needs-human` with the reason (escalate.fail),
or goes back to the agent that named it when the caller asks (`on_refusal`). Re-checks are driven by the target's change, not by a timer: `recheck_waiters()` runs
when a target closes (from transition() and the `issues`/`pull_request` closed webhooks), and
`recheck_all_waiting()` runs once at poller startup so a missed event cannot strand an item. A closed issue waits on
nothing: transition() drops its record's conditions as it closes it (drop_closed_waits()). A record or target that
cannot be read (reads.COULD_NOT_READ) is neither "absent" nor "open": the item is left as it is and goes to the one
retry path (consumer/retry.py), which past its cap makes it wait on a fleet gap.

The record's `reason` names the next step when the wait is met (recheck()): the post-merge step for an
issue waiting on its own PR (POST_MERGE_REASON), the verifier after a deploy, the closer after its pending
items; otherwise a release to `ready`, whose dispatch goes through claim_ready_issue() and so through
budget.allow(). A next step runs with the item still `waiting` (_next_step()).

An epic (ADR-0020 path 7) is an item like any other: it waits on one `item(milestone)` condition per
milestone, and when every one is met the re-check hands it to epic.check_epic_completion(), where the
closer checks the epic's own criteria (an epic is never released to `ready`). An epic whose record names no item,
only what its closer waits on, has no milestone to check: its closer wait is met like an issue's (_only_closer_wait()).
"""
from __future__ import annotations
from consumer import run_item
from consumer.branding import PRODUCT_NAME

import functools
import inspect
import json
import re
import subprocess
import threading
import time

from consumer import bounds, extensions, intake, lease, pool, reads, retry
from consumer.credentials import env_for, gh_env
from consumer.owner_comments import trusted_comments, with_comments
from consumer.reads import COULD_NOT_READ
from consumer.issue_state import (
    RECOGNISED_STATE_LABELS, STATE_NEEDS_HUMAN, STATE_READY, STATE_WAITING,
    current_issue_labels,
    current_issue_view,
)
from consumer.epic_state import STATE_EPIC
from consumer.repos import load_enabled_repos
from consumer.transition import KIND_EPIC, Item, retire_labels, transition

RECORD_MARKER = "fleet-record"
_RECORD_RE = re.compile(r"<!--\s*fleet-record\s+(\{.*?\})\s*-->", re.DOTALL)
_RECORD_MARK_RE = re.compile(r"<!--\s*fleet-record\b")
# ANSI escape sequences, including the caret-notation form `\^[` seen in a stored record, then other control characters.
_ANSI_RE = re.compile(r"(?:\x1b|\\\^\[)(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


class _Unknown(dict):
    """A record that exists but cannot be parsed (ADR-0020 section 5: unreadable is UNKNOWN, never absent). Empty
    and falsy, so reads treat it as carrying nothing; writers refuse to replace it."""

    def __repr__(self) -> str:
        return "UNKNOWN"


RECORD_UNKNOWN = _Unknown()
_UNREADABLE_IDS: set = set()  # comment ids last read as unparseable; _write_record never overwrites them
# (repo, number) of each item whose next step is running (_next_step()) -> (comment id, record) as last written since it
# started, or None: what the restore of a deferred step merges into when the record cannot be read.
_step_writes: dict[tuple[str, int], tuple | None] = {}


def unknown(rec) -> bool:
    """True when what the item's record holds is unknown: it could not be read, or cannot be parsed."""
    return rec is RECORD_UNKNOWN or rec is COULD_NOT_READ


def as_unknown(rec):
    """find_record()'s record, with a failed read as the empty RECORD_UNKNOWN: for a caller that goes on with no
    fields and whose writes are refused anyway."""
    return RECORD_UNKNOWN if rec is COULD_NOT_READ else rec


def sanitize_text(text):
    """`text` without ANSI escape codes and other control characters (newline and tab stay)."""
    if not isinstance(text, str):
        return text
    return _CONTROL_RE.sub("", _ANSI_RE.sub("", text))


def _sanitize(value):
    if isinstance(value, str):
        return sanitize_text(value)
    if isinstance(value, dict):
        return {k: _sanitize(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize(v) for v in value]
    return value


def is_record_comment(body) -> bool:
    """The body is the record comment itself (it starts with the marker), readable or not."""
    return bool(_RECORD_MARK_RE.match((body or "").lstrip()))


def is_unreadable(body) -> bool:
    """The body carries the record marker but parse_record() cannot read it."""
    return bool(_RECORD_MARK_RE.search(body or "")) and parse_record(body) is None
_CONDITION_RE = re.compile(r"^item\(([\w.-]+/[\w.-]+)#(\d+)\)$")
_EVENT_RE = re.compile(r"^event\((\w+), ([^()]*)\)$")
_CHECK_RE = re.compile(r"^check\((\w+)((?:, [^,()]*)*)\)$")
EVENT_CHECK_SUITE = "check_suite"
EVENT_TYPES = (EVENT_CHECK_SUITE,)
_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
_TARGET_RE = re.compile(r"^(?:(?:([\w.-]+)/)?([\w.-]+))?#(\d+)$")
_LEGACY_LABEL_RE = re.compile(r"^depends-on:(?:(?:([\w.-]+)/)?([\w.-]+))?#(\d+)$")
_CLOSING_REF = r"(?:refs?|fix(?:es|ed)?|close[sd]?|resolve[sd]?)\s*:?\s+(?:[\w.-]+/[\w.-]+)?#{n}\b"
CLOSER_PENDING_REASON = "Waiting on what the closer's pending result names"  # must match closure.CLOSER_PENDING_REASON
UPSTREAM_WAIT_REASON = "Waiting on an upstream template change"  # must match the biffo extension's template_routing.link_dependency
OPEN_PR_REASON = "Waiting on an open PR"  # open_pr_dependency.depend_on_open_pr, on a PR that is not the item's own
POST_MERGE_REASON = "Waiting on its PR to merge, then the post-merge step"  # the implementer opened the PR
DISPATCH_WAIT_REASON = "Waiting on a dev workflow run the fleet dispatched, then the closer"  # dev_dispatch
STATELESS_RETRY_REASON = "A stateless issue other items wait on, which could not be read"  # retry.py's gap wait
OPENED_RETRY_REASON = "An opened issue whose author's write access could not be read"  # retry.py's gap wait

NOT_FOUND = "NOT_FOUND"  # definitively absent (vs None: a transient failure)
_HTTP_404_RE = re.compile(r"\bHTTP 404\b")  # gh's status report; a bare "404" can be part of a quoted URL
Target = tuple[str, int]


def log(msg: str) -> None:
    print(msg, flush=True)


def _run(args: list[str], env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, env=env, capture_output=True, text=True)


def _fmt(target: Target) -> str:
    return f"{target[0]}#{target[1]}"


# ------------------------------------------------------------------ targets and conditions

def resolve_target(carrier_repo: str, target) -> Target | None:
    """(owner/repo, N) for an int, "#N", "repo#N" or "owner/repo#N" relative to the carrier."""
    if isinstance(target, tuple) and len(target) == 2:
        return str(target[0]), int(target[1])
    t = str(target).strip()
    if t.isdigit():
        t = f"#{t}"
    m = _TARGET_RE.match(t)
    if not m:
        return None
    owner, repo, number = m.groups()
    if repo is None:
        return carrier_repo, int(number)
    return f"{owner or carrier_repo.split('/', 1)[0]}/{repo}", int(number)


def _condition(target: Target) -> str:
    return f"item({_fmt(target)})"


def _parse_condition(text) -> Target | None:
    m = _CONDITION_RE.match(text) if isinstance(text, str) else None
    return (m.group(1), int(m.group(2))) if m else None


_EXTRA_KEYS = ("attempts", "events", "checks", "choice", "unknown", "failure", "core_wait", "recheck_at", "timed_rechecks", "stall",
               "evidence", "rerouted", "rerouted_at_sha", "no_verdict", "depends", "retry_gap", "human_end",
               "review_sent", "review_wait", "closer_check")
Event = tuple[str, str]  # (type, match): a PR's wait on `event(check_suite, <head sha>)`
Check = tuple[str, tuple[str, ...]]  # (primitive, args): a wait on `check(release_published, <repo>, <tag>)`
class _Unwritten:
    """wait_on()'s "the wait could not be written": falsy like a refusal, and not one."""

    def __bool__(self) -> bool:
        return False

    def __repr__(self) -> str:
        return "UNWRITTEN"


UNWRITTEN = _Unwritten()
UNKNOWN = "UNKNOWN"  # a check that errored or returned something unreadable: never counts as met
FAILED = "FAILED"  # a check that can never be met (its run failed, checks.workflow_succeeded): recheck() routes on


def _attempt_summary(attempts: list) -> str:
    """"N of M": the attempts the budget charges (budget._since_release()) against its limit. Every entry in the
    record is not a charge: a release, a deferral, a run that never returned or a resolved blocker is not one,
    and counting them showed "4 of 3" and "5 of 3" when such entries were counted."""
    from consumer import budget  # lazy: budget reads and writes this record

    return f"{len(budget._since_release(list(attempts)))} of {budget.limit()}"


def _event_condition(event: Event) -> str:
    return f"event({event[0]}, {event[1]})"


def _parse_event(text) -> Event | None:
    m = _EVENT_RE.match(text) if isinstance(text, str) else None
    return (m.group(1), m.group(2)) if m else None


def _check_condition(check: Check) -> str:
    return f"check({', '.join([check[0], *check[1]])})"


def _parse_check(text) -> Check | None:
    m = _CHECK_RE.match(text) if isinstance(text, str) else None
    if not m:
        return None
    return m.group(1), tuple(a for a in m.group(2).split(", ")[1:])


def format_record(targets: list[Target], reason: str, *, attempts=(), events=(), checks=(), choice=None,
                  unknown=None, failure=None, core_wait=None, recheck_at=None, timed_rechecks=None, stall=None, evidence=None,
                  rerouted=None, rerouted_at_sha=None, no_verdict=None, depends=None, retry_gap=None,
                  human_end=None, review_sent=None,
                  review_wait=None, closer_check=None) -> str:
    """The record comment. Besides the wait (`conditions`, `reason`) its data carries the loop
    budget's `attempts` ([{at, agent, outcome}]) and the latest `failure` (escalate.fail())."""
    events = [tuple(e) for e in events or []]
    checks = [(c[0], tuple(c[1])) for c in checks or []]
    payload: dict = {"conditions": [_condition(t) for t in targets] + [_event_condition(e) for e in events]
                     + [_check_condition(c) for c in checks], "reason": reason}
    attempts = [a for a in attempts or [] if isinstance(a, dict)]
    if attempts:
        payload["attempts"] = attempts
    if isinstance(choice, dict) and choice:
        payload["choice"] = choice
    if isinstance(unknown, dict) and unknown:
        payload["unknown"] = unknown  # {since, error}: when a check first came back UNKNOWN, and why
    if isinstance(failure, dict) and failure:
        payload["failure"] = _sanitize(failure)  # {agent, outcome, cause, at, detail}: escalate.fail()
    if isinstance(core_wait, str) and core_wait:
        payload["core_wait"] = core_wait  # why a closed template change is not met yet: the core release it needs
    if isinstance(recheck_at, (int, float)) and recheck_at:
        payload["recheck_at"] = float(recheck_at)  # epoch seconds: a timed wait, re-checked by check_pass()
    if isinstance(timed_rechecks, int) and timed_rechecks:
        payload["timed_rechecks"] = timed_rechecks  # how many timed waits this item has had (MAX_TIMED_RECHECKS)
    if isinstance(stall, dict) and stall:
        payload["stall"] = stall  # stall.py: {evidence, changed_at, kept_at, kept, escalated_at}
    if isinstance(evidence, dict) and evidence:
        payload["evidence"] = evidence  # precondition.fingerprint() of the last failed attempt: {agent, fingerprint, at}
    if rerouted:
        payload["rerouted"] = True  # precondition.reroute_needs_human() has already re-routed this item
    if isinstance(rerouted_at_sha, str) and rerouted_at_sha:
        payload["rerouted_at_sha"] = rerouted_at_sha  # the fleet revision that re-route ran under (a later routing fix re-routes again)
    if isinstance(no_verdict, dict) and no_verdict:
        payload["no_verdict"] = no_verdict  # no_verdict.py: {agent: {input, runs, gap, seen}}, runs without a verdict
    if depends:
        payload["depends"] = list(depends)  # owner/repo#N of waits dropped unmet (_clear()): never a condition
    if isinstance(retry_gap, int) and retry_gap:
        payload["retry_gap"] = retry_gap  # retry.py: the fleet gap among the targets, which is not the item's own work
    if isinstance(human_end, dict) and human_end:
        payload["human_end"] = human_end  # {target: [owner/repo#N]}: where its chain of waits needs a person
    if isinstance(review_sent, dict) and review_sent:
        payload["review_sent"] = review_sent  # decide.record_review_sent(): {reviews: [id], at: epoch seconds}
    if isinstance(review_wait, dict) and review_wait:
        payload["review_wait"] = review_wait  # decide.await_review(): {head: sha, since: epoch seconds}
    if isinstance(closer_check, dict) and closer_check:
        payload["closer_check"] = closer_check  # close_by_code.py: what the closer's pending verdict checked
    data = json.dumps(payload, separators=(", ", ": "))
    data = data.replace("--", "-\\u002d")  # never close the HTML comment from inside the data
    lines = [f"<!-- {RECORD_MARKER} {data} -->"]
    timed = isinstance(recheck_at, (int, float)) and bool(recheck_at)
    if targets or events or checks or timed:
        lines += ["**Waiting on**"] + [f"- {_fmt(t)}" for t in targets]
        lines += [f"- a completed {e[0]} for {e[1]}" for e in events]
        lines += [f"- {_check_condition(c)}" for c in checks]
        if timed:
            from datetime import datetime, timezone

            lines.append(f"- a re-check after {datetime.fromtimestamp(recheck_at, timezone.utc).strftime('%Y-%m-%d %H:%M')} UTC")
        if reason:
            lines += ["", f"Reason: {reason}"]
        waited = {_fmt(t) for t in targets} | {c[1][0] for c in checks if c[0] == "issue_closed"}
        ends = [f"{target} ends at {end}, which needs a person."
                for target, found in (human_end or {}).items() if target in waited for end in found]
        if ends:
            lines += ["", *ends]
    else:
        lines.append("Not waiting on anything.")
    if isinstance(choice, dict) and choice.get("option"):
        lines += ["", f"Owner's chosen option: {choice['option']}"]
    if attempts:
        lines += ["", f"Automatic attempts since the last progress: {_attempt_summary(attempts)}"]
    if isinstance(core_wait, str) and core_wait:
        lines += ["", f"Core: {core_wait}"]
    if isinstance(failure, dict) and failure.get("agent"):
        lines += ["", f"Failed: {failure['agent']} {failure.get('outcome', '')} -- {failure.get('cause', '')}"]
    return "\n".join(lines + ["", f"(via {PRODUCT_NAME})"])


def parse_record(body) -> dict | None:
    """{'targets': [...], 'reason': str} from a comment body carrying the marker, else None.
    'events', 'checks', 'attempts', 'choice', 'unknown' and 'failure' are present only when set."""
    m = _RECORD_RE.search(body or "")
    if not m:
        return None
    try:
        data = json.loads(m.group(1))
    except json.JSONDecodeError:
        # A record written before the escape fix may hold caret-notation escapes (`\^[`), invalid in JSON.
        # Retry once with them removed; the next write stores it clean through format_record.
        try:
            data = json.loads(sanitize_text(m.group(1)))
        except json.JSONDecodeError:
            return None
    if not isinstance(data, dict):
        return None
    targets = [t for t in (_parse_condition(c) for c in data.get("conditions") or []) if t]
    rec: dict = {"targets": targets, "reason": str(data.get("reason") or "")}
    events = [e for e in (_parse_event(c) for c in data.get("conditions") or []) if e]
    if events:
        rec["events"] = events
    checks = [c for c in (_parse_check(c) for c in data.get("conditions") or []) if c]
    if checks:
        rec["checks"] = checks
    attempts = data.get("attempts")
    if isinstance(attempts, list) and any(isinstance(a, dict) for a in attempts):
        rec["attempts"] = [a for a in attempts if isinstance(a, dict)]
    if isinstance(data.get("choice"), dict) and data["choice"]:
        rec["choice"] = data["choice"]
    if isinstance(data.get("unknown"), dict) and data["unknown"]:
        rec["unknown"] = data["unknown"]
    if isinstance(data.get("failure"), dict) and data["failure"]:
        rec["failure"] = data["failure"]
    if isinstance(data.get("core_wait"), str) and data["core_wait"]:
        rec["core_wait"] = data["core_wait"]
    if isinstance(data.get("recheck_at"), (int, float)) and not isinstance(data["recheck_at"], bool) and data["recheck_at"]:
        rec["recheck_at"] = float(data["recheck_at"])
    if isinstance(data.get("timed_rechecks"), int) and not isinstance(data["timed_rechecks"], bool) and data["timed_rechecks"]:
        rec["timed_rechecks"] = data["timed_rechecks"]
    if isinstance(data.get("review_sent"), dict) and data["review_sent"]:
        rec["review_sent"] = data["review_sent"]
    if isinstance(data.get("review_wait"), dict) and data["review_wait"]:
        rec["review_wait"] = data["review_wait"]
    if isinstance(data.get("closer_check"), dict) and data["closer_check"]:
        rec["closer_check"] = data["closer_check"]
    if isinstance(data.get("stall"), dict) and data["stall"]:
        rec["stall"] = data["stall"]
    if isinstance(data.get("evidence"), dict) and data["evidence"]:
        rec["evidence"] = data["evidence"]
    if isinstance(data.get("no_verdict"), dict) and data["no_verdict"]:
        rec["no_verdict"] = data["no_verdict"]
    if isinstance(data.get("human_end"), dict) and data["human_end"]:
        rec["human_end"] = data["human_end"]
    if isinstance(data.get("depends"), list):
        depends = [d for d in data["depends"] if isinstance(d, str)]
        if depends:
            rec["depends"] = depends
    if isinstance(data.get("retry_gap"), int) and not isinstance(data["retry_gap"], bool) and data["retry_gap"]:
        rec["retry_gap"] = data["retry_gap"]
    if data.get("rerouted") is True:
        rec["rerouted"] = True  # a legacy record (no revision) counts as re-routed under an unknown revision
    if isinstance(data.get("rerouted_at_sha"), str) and data["rerouted_at_sha"]:
        rec["rerouted_at_sha"] = data["rerouted_at_sha"]
    return rec


def _extras(rec: dict | None) -> dict:
    """The non-wait fields of a parsed record, to carry through a write that changes the wait."""
    rec = as_unknown(rec)
    return {k: v for k, v in (rec or {}).items() if k in _EXTRA_KEYS and v}


def record_from_comments(comments) -> dict | None:
    """The latest fleet-written record among comments (dicts with a body and an author), or None."""
    found = None
    for c in trusted_comments(comments):
        body = c.get("body")
        rec = parse_record(body)
        if rec is not None:
            found = rec
        elif is_unreadable(body):
            log(f"waiting: fleet record comment {(c or {}).get('id')} is unparseable: UNKNOWN")
            found = RECORD_UNKNOWN
    return found


# ------------------------------------------------------------------ GitHub reads and the record comment

_no_token = threading.local()  # why this thread's last _gh() could not run: no token for the owner


def _gh(repo: str, args: list[str]) -> subprocess.CompletedProcess | None:
    try:
        env = gh_env(repo, args, env_for)
    except RuntimeError as e:
        _no_token.error = str(e)
        return None
    return reads.conditional_get(_run, ["gh", *args], env)  # a bare GET of something unchanged is a free 304


def _gh_json(repo: str, args: list[str]):
    result = _gh(repo, args)
    if result is None or result.returncode != 0:
        return None
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return None


def _read(reader: str, repo: str, number: int, args: list[str], parse):
    """reads.read() for one gh call about `repo`#`number`."""
    _no_token.error = ""
    return reads.read(f"waiting.{reader}", f"{repo}#{number}", lambda: _gh(repo, args), parse,
                      lambda: getattr(_no_token, "error", "") or "no token for its owner")


def _listing(reader: str, repo: str, args: list[str]):
    """The rows of one `gh ... list --json` call about `repo`. [] when the listing could not be read: it is logged as
    "could not read" (never silently taken for "none"), and the next pass lists again. The callers' return types are
    unchanged."""
    rows = _gh_json(repo, args)
    if isinstance(rows, list):
        return rows
    log(f"waiting: {reader}: the listing of {repo} could not be read: nothing is checked this pass, the next pass lists again")
    return []


def _target_answer(result: subprocess.CompletedProcess):
    if result.returncode != 0:
        return NOT_FOUND if _HTTP_404_RE.search(result.stderr or "") else COULD_NOT_READ
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        return COULD_NOT_READ
    return {"state": str(data.get("state") or "").lower(),
            "labels": [l.get("name") for l in data.get("labels") or [] if isinstance(l, dict) and l.get("name")],
            "is_pr": bool(data.get("pull_request"))}


def json_answer(result: subprocess.CompletedProcess):
    """reads.read()'s parse for a gh call answering JSON: the data; NOT_FOUND on a real HTTP 404; else COULD_NOT_READ
    (any other failure, or output that is not JSON)."""
    if result.returncode != 0:
        return NOT_FOUND if _HTTP_404_RE.search(result.stderr or "") else COULD_NOT_READ
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return COULD_NOT_READ


def read_target(target: Target):
    """{'state', 'labels', 'is_pr'} for an issue or PR; NOT_FOUND only on a real HTTP 404; COULD_NOT_READ when it
    could not be read (any other failure, including no token for its owner: a mint failure can be temporary)."""
    return _read("read_target", target[0], target[1], ["api", f"repos/{target[0]}/issues/{target[1]}"],
                 _target_answer)


def _comments_args(item: Item) -> list[str]:
    """The one read of an item's comments, the same argv as owner_comments.fetch_raw_comments(): a bare GET, so a
    re-read of unchanged comments is a 304 (reads.conditional_get())."""
    return ["api", "--paginate", f"repos/{item.repo}/issues/{item.number}/comments?per_page=100"]


def find_record(item: Item) -> tuple:
    """(comment id, record) of the item's latest fleet-record comment; (None, None) if absent. A newest record
    that cannot be parsed is (comment id, RECORD_UNKNOWN), and comments that could not be read are
    (COULD_NOT_READ, COULD_NOT_READ): neither is ever absent."""
    rows = _read("find_record", item.repo, item.number, _comments_args(item),
                 lambda result: reads.json_rows(result.stdout) if result.returncode == 0 else COULD_NOT_READ)
    if rows is COULD_NOT_READ:
        return COULD_NOT_READ, COULD_NOT_READ
    found: tuple[int | None, dict | None] = (None, None)
    for comment in rows:
        if not isinstance(comment, dict) or not trusted_comments([comment]):
            continue
        rec = parse_record(comment.get("body"))
        if rec is not None:
            _UNREADABLE_IDS.discard(comment.get("id"))
            found = (comment.get("id"), rec)
        elif is_unreadable(comment.get("body")):
            log(f"waiting: fleet record comment {comment.get('id')} on {item.repo}#{item.number} is unparseable: UNKNOWN")
            _UNREADABLE_IDS.add(comment.get("id"))
            found = (comment.get("id"), RECORD_UNKNOWN)
    return found


def _write_record(item: Item, comment_id, targets: list[Target], reason: str, **extras) -> bool:
    if comment_id is COULD_NOT_READ:  # what is recorded is unknown: a new comment would replace it
        log(f"waiting: not writing the fleet record of {item.repo}#{item.number}: it could not be read")
        return False
    if comment_id is not None and comment_id in _UNREADABLE_IDS:
        log(f"waiting: not replacing unparseable fleet record {comment_id} on {item.repo}#{item.number}")
        return False
    body = format_record(targets, reason, **extras)
    if comment_id is not None:
        args = ["api", "-X", "PATCH", f"repos/{item.repo}/issues/comments/{comment_id}", "-f", f"body={body}"]
    else:
        args = ["api", f"repos/{item.repo}/issues/{item.number}/comments", "-f", f"body={body}"]
    result = _gh(item.repo, args)
    ok = result is not None and result.returncode == 0
    key = (item.repo.lower(), item.number)
    if ok and comment_id is not None and key in _step_writes:
        _step_writes[key] = (comment_id, parse_record(body))
    return ok


def update_record(item: Item, **changes) -> bool:
    """Read-modify-write of the item's one record: sets the given extra fields (a falsy value removes the
    field) and keeps the conditions and every other field as they are."""
    comment_id, rec = find_record(item)
    if unknown(rec):
        return False
    merged = {**_extras(rec), **changes}
    return _write_record(item, comment_id, list((rec or {}).get("targets", [])),
                         (rec or {}).get("reason", ""), **{k: v for k, v in merged.items() if v})


def record_choice(item: Item, option: str, decision: str, owner_action: str | None = None) -> bool:
    """Records the option the owner chose in the item's fleet record. A write that fails is kept (keep_record())."""
    choice = {"option": option, "decision": decision}
    if owner_action:
        choice["owner_action"] = owner_action
    retry.drop_kept(item, lambda w: "choice" in (w.get("changes") or {}))  # the newest answer is the one
    return keep_record(item, choice=choice)


# ------------------------------------------------------------------ writes kept for the retry path

def keep_record(item: Item, expect: dict | None = None, **changes) -> bool:
    """update_record() for a field nothing else would write again: a write that fails is kept for the retry path
    (retry.keep()). `expect`: the values fields hold if nothing has written them meanwhile; kept, the write is
    dropped when they differ. True when written now."""
    if update_record(item, **changes):
        return True
    retry.keep(item, {"kind": "fields", "changes": changes, "expect": expect or {}},
               f"its record's {', '.join(sorted(changes))} could not be written")
    return False


def wait_or_keep(item: Item, targets, reason: str = "", **kw) -> bool:
    """wait_on(), with a wait that could not be written kept for the retry path: never taken for a refusal. True when
    recorded or kept (retry.holds_wait() says which), else wait_on()'s False."""
    ok = wait_on(item, targets, reason, **kw)
    if ok is not UNWRITTEN:
        return ok
    single = isinstance(targets, (str, int)) or (isinstance(targets, tuple) and len(targets) == 2
                                                 and isinstance(targets[1], int))
    named = [resolve_target(item.repo, t) for t in ([targets] if single else list(targets))]
    kept = {k: v for k, v in kw.items() if k != "on_refusal"}
    retry.keep(item, {"kind": "wait", "targets": [_fmt(t) for t in named if t], "reason": reason, "kw": kept},
               "its wait could not be written")
    return True


def _keep_restore(item: Item, targets, reason: str, extras: dict) -> None:
    """Keeps a wait that was to be written back as it is: restore_waits() puts it back."""
    retry.keep(item, {"kind": "restore", "body": format_record(list(targets), reason, **extras)},
               "its wait could not be put back")


def write_kept(item: Item, write: dict) -> bool:
    """Makes one write retry.keep() holds. True when it is made, or no longer applies; False when it still cannot
    be made."""
    kind = write.get("kind")
    if kind == "attempts":
        from consumer import budget  # lazy: budget reads and writes this record

        return budget.write_kept(item, write)
    if kind in ("forget", "resume"):
        from consumer import no_verdict  # lazy: no_verdict imports this module's callers

        return no_verdict.write_kept(item, write)
    if kind == "fields":
        comment_id, rec = find_record(item)
        if unknown(rec):
            return False
        if any(((rec or {}).get(k) or None) != (v or None) for k, v in write["expect"].items()):
            return True  # written since: that stands
        return update_record(item, **write["changes"])
    seen = read_target((item.repo, item.number))
    if seen is COULD_NOT_READ:
        return False
    if seen == NOT_FOUND or seen["state"] != "open":
        return True  # a closed item waits on nothing
    if kind == "clear":  # an item `waiting` again has a newer wait, which stands
        return STATE_WAITING in seen["labels"] or _clear(item, met=write["met"], keep=False)
    if kind == "restore":
        return restore_waits(item, parse_record(write["body"]), keep=False)
    return wait_on(item, write["targets"], write["reason"], replay=True, **write["kw"]) is not UNWRITTEN


def unacted_answer(item: Item):
    """The owner's newest answer to a decision proposal on the item (decision_reply.answers()) when no agent
    other than triage has been dispatched since it (per the record's `attempts`), else None. COULD_NOT_READ when the
    answers or the item's record could not be read: never "no unacted answer", which posts a new proposal or asks
    again over an answer that may be there. Callers defer (pool.RecordUnread). Never raises."""
    try:
        from consumer.budget import _parse
        from consumer.owner_comments import item_answers

        given = item_answers(item.repo, item.number, strict=True)
        if given is COULD_NOT_READ:
            return COULD_NOT_READ
        if not given:
            return None
        newest = max(given, key=lambda a: a["at"])
        at = _parse(newest["at"])
        _, rec = find_record(item)
        if unknown(rec):
            return COULD_NOT_READ
        for a in (rec or {}).get("attempts") or []:
            when = _parse(a.get("at"))
            if a.get("agent") != "triage" and (at is None or when is None or when > at):
                return None
        return newest
    except Exception:  # noqa: BLE001
        return COULD_NOT_READ


def _is_retry_gap(rec: dict, target: Target) -> bool:
    return target[1] == rec.get("retry_gap") and _is_fleet_repo(target[0])


def _keep_dropped(extras: dict, rec: dict) -> None:
    """Keeps what an unmet wait being dropped waited on (item targets, `issue_closed` checks) in `extras`'
    `depends`, which is no condition but is still read by owner_only.dependencies()."""
    dropped = [_fmt(t) for t in rec.get("targets") or [] if not _is_retry_gap(rec, t)]
    dropped += [c[1][0] for c in rec.get("checks") or [] if c[0] == "issue_closed"]
    if dropped:
        extras["depends"] = list(dict.fromkeys([*extras.get("depends", []), *dropped]))


def clear_waits(item: Item) -> bool:
    """Drops the item's recorded wait conditions (items, events, checks): an owner's answer supersedes
    them. What they depended on is kept in `depends` (_keep_dropped()), and every other field of the record
    stays. True when nothing was recorded or the write succeeded."""
    comment_id, rec = find_record(item)
    if comment_id is COULD_NOT_READ:
        return False
    if not rec or not (rec.get("targets") or rec.get("events") or rec.get("checks")):
        return True
    extras = {k: v for k, v in _extras(rec).items()
              if k not in ("events", "checks", "unknown", "retry_gap", "human_end")}
    _keep_dropped(extras, rec)
    return _write_record(item, comment_id, [], "", **extras)


def drop_target_wait(item: Item, target: Target, reason: str) -> bool:
    """Removes one `item(...)` condition, and the `issue_closed` hold wait_on(until_closed=True) put on it.
    Every other condition and field stays; `reason` replaces the record's. True when it is not recorded (any more)."""
    comment_id, rec = find_record(item)
    if unknown(rec):
        return False
    if target not in (rec or {}).get("targets", []):
        return True
    extras = _extras(rec)
    checks = [c for c in extras.pop("checks", []) if c != ("issue_closed", (_fmt(target),))]
    if checks:
        extras["checks"] = checks
    return _write_record(item, comment_id, [t for t in rec["targets"] if t != target], reason, **extras)


def wait_on_option_action(item: Item, action, option: str, decision: str) -> bool:
    """The owner chose an option no agent can carry out (`action`: decision_options.OptionAction). The item
    waits on the observable result (`item(...)` / `check(...)` conditions), so it resumes by itself; with no
    observable result it goes to needs-human naming the owner action (nothing could release a wait)."""
    targets, checks = [], []
    for cond in action.conditions:
        t, c = _parse_condition(cond), _parse_check(cond)
        if t:
            targets.append(t)
        elif c:
            checks.append(c)
    record_choice(item, option, decision, action.note)
    if targets or checks:
        return wait_or_keep(item, targets, action.note, checks=checks)
    return _park(item, "The option the owner chose needs an owner action with no observable result, so nothing "
                       f"can release this item by itself. Pending owner action: {action.note}")


def _holds_wait(rec) -> bool:
    return bool(rec and any(rec.get(k) for k in ("targets", "events", "checks", "recheck_at")))


def drop_closed_waits(item: Item) -> bool | None:
    """A closed issue waits on nothing: drops every wait condition from its record, with the notes about the wait.
    The attempts, the failure and the owner's choice stay. True when it dropped them, None when none is recorded,
    False when the record could not be read or written."""
    comment_id, rec = find_record(item)
    if unknown(rec):
        return False
    if not _holds_wait(rec):
        return None
    gone = ("events", "checks", "unknown", "recheck_at", "timed_rechecks", "core_wait", "stall", "retry_gap",
            "human_end")
    if not _write_record(item, comment_id, [], "", **{k: v for k, v in _extras(rec).items() if k not in gone}):
        log(f"waiting: {item.repo}#{item.number} is closed, its recorded wait could not be dropped")
        return False
    log(f"waiting: {item.repo}#{item.number} is closed, its recorded wait is dropped")
    return True


def restore_waits(item: Item, before: dict | None, keep: bool = True) -> bool:
    """Puts back the conditions clear_waits() dropped from `before`, when what superseded them never ran. Fields
    written since stay, a newer `recheck_at` included. One that cannot be written is kept for the retry path
    (`keep`). True when nothing is left to write."""
    if not before or not (before.get("targets") or before.get("events") or before.get("checks")
                          or before.get("recheck_at")):
        return True
    targets, reason = list(before.get("targets", [])), before.get("reason", "")
    comment_id, rec = find_record(item)
    if unknown(rec):
        if keep:
            _keep_restore(item, targets, reason, _extras(before))
        return False
    timer_only = not (before.get("targets") or before.get("events") or before.get("checks"))
    if timer_only and (rec or {}).get("recheck_at"):
        return True  # a newer timed wait stands as it was written, its targets and reason too
    old = _extras(before)
    current = _extras(rec)
    extras = {**current, **{k: old[k] for k in ("events", "checks", "unknown", "human_end") if k in old}}
    if "recheck_at" in old and "recheck_at" not in current:
        extras["recheck_at"] = old["recheck_at"]
    if _write_record(item, comment_id, targets, reason, **extras):
        return True
    if keep:
        _keep_restore(item, targets, reason, _extras(before))
    return False


# ------------------------------------------------------------------ is a condition met?

def _referencing_prs(repo: str, number: int) -> list[tuple[str, str]] | None:
    """(merge commit, base branch) of every merged PR that references `repo`#`number`; None when unreadable."""
    prs = _gh_json(repo, ["pr", "list", "--repo", repo, "--state", "merged", "--search", f"#{number}",
                          "--limit", "50", "--json", "number,title,body,mergeCommit,baseRefName"])
    if not isinstance(prs, list):
        return None
    pattern = re.compile(_CLOSING_REF.format(n=number), re.IGNORECASE)
    found = []
    for pr in prs:
        sha = (pr.get("mergeCommit") or {}).get("oid")
        if sha and pattern.search(f"{pr.get('title') or ''}\n{pr.get('body') or ''}"):
            found.append((sha, str(pr.get("baseRefName") or "")))
    return found


def _merged_referencing_pr_commits(repo: str, number: int):
    """The merge commits of the merged PRs that reference the issue. COULD_NOT_READ when the search could not be read:
    never "no delivery" (callers hold or leave the item unmet)."""
    prs = _referencing_prs(repo, number)
    if prs is None:
        return COULD_NOT_READ
    return [sha for sha, _ in prs]


def _closing_commit(repo: str, number: int) -> str | None:
    """The commit of `repo` that closed the issue, "" when none did, None when unreadable. Unlike the PR search,
    the events are current as soon as the merge closes the issue."""
    events = _gh_json(repo, ["api", "--paginate", f"repos/{repo}/issues/{number}/events"])
    if not isinstance(events, list):
        return None
    closed = [str(e["commit_id"]) for e in events if isinstance(e, dict) and e.get("event") == "closed"
              and e.get("commit_id") and f"/repos/{repo}/".lower() in str(e.get("commit_url") or "").lower()]
    return closed[-1] if closed else ""


def _fleet_issue_delivery(target: Target) -> list[str] | None:
    """The commits that deliver a closed issue of the fleet's own repo: the merge commits of the PRs into the deploy
    branch that reference it, else the commit that closed it. [] when no commit delivers it (closed with no change);
    None when unreadable."""
    from consumer import self_deploy

    prs = _referencing_prs(*target)
    if prs is None:
        return None
    if prs:
        branch = self_deploy._deploy_branch()
        # A PR merged into another branch (a stacked PR) never reaches the poller as that commit.
        return [sha for sha, base in prs if base in ("", branch)]
    closing = _closing_commit(*target)
    return None if closing is None else [closing] if closing else []


def _running_all(shas: list[str]):
    """True when the running poller contains every commit, False when it lacks one; COULD_NOT_READ when none is known
    to be lacking and one could not be read."""
    from consumer import self_deploy

    answers = [self_deploy.running_includes(sha) for sha in shas]
    if any(a is False for a in answers):
        return False
    return COULD_NOT_READ if any(a is COULD_NOT_READ for a in answers) else True


def _is_fleet_repo(repo: str) -> bool:
    from consumer.self_deploy import FLEET_REPO  # lazy: self_deploy is the poller's, not needed for other targets

    return repo.lower() == FLEET_REPO.lower()


def fleet_fix_pending(target: Target):
    """True for a closed target in the fleet's own repo that is not met: its change is not running yet (or cannot be
    read), so an item blocked by it still waits on it although it is closed. COULD_NOT_READ when the target itself
    could not be read: never "not pending". A caller that cannot defer treats it as pending (still blocked)."""
    if not _is_fleet_repo(target[0]):
        return False
    info = read_target(target)
    if info is COULD_NOT_READ:
        return COULD_NOT_READ
    return isinstance(info, dict) and info["state"] == "closed" and not is_met(target)


def _fleet_change_running(target: Target):
    """A closed PR in the fleet's own repo: met only once the running poller has its merge. The merge event re-checks
    its waiters before the self-deploy restart, so a waiter released then ran on the old code. Pending until then; the startup re-check finds
    it met on the new code. A PR closed unmerged is met as any closed target is. COULD_NOT_READ when the PR or the
    running poller's commits could not be read."""
    from consumer import self_deploy  # lazy: self_deploy is the poller's, not needed for other targets

    pr = _gh_json(target[0], ["api", f"repos/{target[0]}/pulls/{target[1]}"])
    if not isinstance(pr, dict):
        return COULD_NOT_READ
    if not pr.get("merged_at"):
        return True
    return self_deploy.running_includes(str(pr.get("merge_commit_sha") or ""))


_unreadable_targets: set[Target] = set()  # targets is_met() last could not read (a failed read or NOT_FOUND)


def _unreadable_wait(item: Item, unmet: list[Target]) -> str | None:
    """Called with the item's unmet targets. An item with a target that could not be read is not "still waiting": no
    event would ever re-check it, so the failure goes to the one retry path (retry.failed()), which past the cap makes
    the item wait on a fleet gap. Returns that outcome, or None when the item may keep waiting."""
    stuck = [t for t in unmet if t in _unreadable_targets]
    if not stuck:
        return None
    names = ", ".join(_fmt(t) for t in stuck)
    if not retry.failed(item, f"a target it waits on could not be read ({names})").spent:
        return None
    return f"retries spent: {names} could not be read, so the item goes to a fleet gap wait"


def _fail_or_retry(item: Item, outcome: str, cause: str, detail: str = "", *, fleet_side: bool = False) -> bool:
    """escalate.fail() for a step a re-check of a `waiting` item could not take; `fleet_side`: the fleet's own failure
    (escalate.step_fault()), which offers no options. When it defers (pool.AgentDeferred),
    no message redelivers the re-check, so the retry path runs it again; a failure that could not be recorded counts
    against the item's cap."""
    # lazy: escalate imports this module's callers
    from consumer.escalate import fail, fail_on_fault, step_fault


    try:
        if fleet_side:
            return fail_on_fault(item, "waiting", outcome, step_fault(cause, detail))
        return fail(item, "waiting", outcome, cause, detail)
    except pool.RecordUnread:
        retry.failed(item, f"its failure ({outcome}) could not be recorded")
        raise
    except pool.AgentDeferred:
        retry.schedule(item, f"its failure ({outcome}) was deferred")
        raise


def _known(target: Target, answer) -> bool:
    """`answer` about whether a target's change is running; one that could not be read is not met, and is noted for
    recheck()'s retry (no event may be left to re-check it)."""
    if answer is COULD_NOT_READ:
        _unreadable_targets.add(target)
        return False
    return answer


def is_met(target: Target, waiter: str | None = None) -> bool:
    """Fails closed: an unreadable target is not met. `waiter` is the repo of the item that waits: a closed
    template target is met for an instance only once the instance's core contains it (an extension's wait_reason).
    A target in the fleet's own repo that a commit delivers is met only once the running poller has that commit."""
    info = read_target(target)
    if not isinstance(info, dict):
        _unreadable_targets.add(target)  # recheck() tells this from "open" and schedules a retry
        return False
    _unreadable_targets.discard(target)
    if info["state"] == "closed":
        if _is_fleet_repo(target[0]):
            if info["is_pr"]:
                return _known(target, _fleet_change_running(target))
            shas = _fleet_issue_delivery(target)
            if shas is None:
                _unreadable_targets.add(target)  # no event is left to re-check this: check_pass retries it
                return False
            if not _known(target, _running_all(shas)):
                return False
        if waiter:
            return extensions.wait_reason(waiter, target, info) is None
        return True
    if info["is_pr"] or STATE_WAITING not in info["labels"]:
        return False
    _, rec = find_record(Item(*target))
    if rec is COULD_NOT_READ:  # whether it is in its post-merge wait is unknown: not "it is not"
        _unreadable_targets.add(target)
        return False
    if (rec or {}).get("reason") != POST_MERGE_REASON:
        return False
    shas = _merged_referencing_pr_commits(*target)
    if shas is COULD_NOT_READ:  # whether its fix is merged is unknown: not met, read again by the check pass
        _unreadable_targets.add(target)
        return False
    if not shas:
        return False
    if _is_fleet_repo(target[0]) and not _known(target, _running_all(shas)):
        return False  # merged, but the poller still lacks it: released then, the waiter hits the same gap again
    met = extensions.post_merge_met(waiter, target, info, shas)
    return True if met is None else met


def open_waits(item: Item):
    """`owner/repo#N` for every recorded condition of the item that still holds it (_unmet_targets()). COULD_NOT_READ
    when its record could not be read: never "nothing open" (a caller would release or re-triage an item still
    waiting)."""
    _, rec = find_record(item)
    if unknown(rec):
        return COULD_NOT_READ
    return [_fmt(t) for t in _unmet_targets(item, rec or {})]


# ------------------------------------------------------------------ wait_on

class _Invalid(Exception):
    pass


class _Cycle(_Invalid):
    def __init__(self, message: str, back: Target, reason: str):
        super().__init__(message)
        self.back, self.reason = back, reason  # the item whose record closes the cycle, and that record's reason


class _Unread(Exception):
    """The wait graph could not be followed to its end: whether the wait closes a cycle is unknown."""


def _read_edges(node: Target) -> tuple[list[Target], str] | None:
    """(item conditions, reason) `node` waits on; none for a closed or absent item. None when it could not be read,
    or the record cannot be parsed: unknown, never "no edges"."""
    info = read_target(node)
    if info is COULD_NOT_READ:
        return None
    if not isinstance(info, dict) or info["state"] != "open":
        return [], ""
    _, rec = find_record(Item(*node))
    if unknown(rec):
        return None
    return list((rec or {}).get("targets", [])), (rec or {}).get("reason", "")


def _chain(node: Target, root: Target, seen: tuple[Target, ...], unread: list[Target]) -> int:
    """Length of the longest wait chain starting at `node` (an open item), following records.
    Raises _Cycle on a cycle back to `root`. Depth is never a fault: a chain of any length is allowed.
    A node whose waits cannot be read is added to `unread`; the other branches are still followed."""
    edges = _read_edges(node)
    if edges is None:
        unread.append(node)
        return 0
    targets, reason = edges
    longest = 0
    for nxt in targets:
        if nxt == root:
            raise _Cycle("it would create a cycle: " + " -> ".join(_fmt(n) for n in (root, *seen, node, root)),
                         node, reason)
        if nxt in seen or nxt == node:
            continue
        longest = max(longest, 1 + _chain(nxt, root, (*seen, node), unread))
    return longest


def _validate(item: Item, targets: list[Target]) -> None:
    """Chain depth is never refused (no cap, so a closer's pending wait needs no exemption); cycles still are.
    Raises _Unread when no cycle was found but part of a chain could not be read."""
    enabled = {r.lower() for r in load_enabled_repos()}
    me = (item.repo, item.number)
    unread: list[Target] = []
    for target in targets:
        if target == me:
            raise _Invalid("an item cannot wait on itself (a cycle)")
        if target[0].lower() not in enabled:
            raise _Invalid(f"{_fmt(target)} is in a repo that is not enabled")
        if read_target(target) == NOT_FOUND:
            raise _Invalid(f"{_fmt(target)} does not exist (or cannot be read)")
        _chain(target, me, (), unread)  # raises _Cycle when the wait would close a loop
    if unread:
        raise _Unread(", ".join(dict.fromkeys(_fmt(n) for n in unread)))


def reaches(start: Target, goal: Target) -> bool:
    """True when `start`'s recorded waits lead, through open items, to `goal` (`start` cannot finish before `goal`).
    False when no readable chain does: a wait recorded afterwards is validated again by wait_on()."""
    try:
        _chain(start, goal, (), [])
    except _Cycle:
        return True
    return False


def _human_ends(start: Target) -> list[Target]:
    """The open items at `needs-human` where the chain of waits from `start` (itself included) ends: its record's item
    conditions and `issue_closed` holds, followed through open items. A part that cannot be read names nothing."""
    ends: list[Target] = []
    seen: set[Target] = set()
    queue = [start]
    while queue:
        node = queue.pop(0)
        if node in seen:
            continue
        seen.add(node)
        info = read_target(node)
        if info is COULD_NOT_READ:
            log(f"waiting: the chain of {_fmt(start)} could not be followed past {_fmt(node)}: it could not be read")
            continue
        if not isinstance(info, dict) or info["state"] != "open":
            continue
        if STATE_NEEDS_HUMAN in info["labels"]:
            ends.append(node)
            continue
        _, rec = find_record(Item(*node))
        if unknown(rec):
            log(f"waiting: the chain of {_fmt(start)} could not be followed past {_fmt(node)}: its record is unknown")
            continue
        queue += (rec or {}).get("targets", [])
        held = [resolve_target(node[0], c[1][0]) for c in (rec or {}).get("checks", []) if c[0] == "issue_closed" and c[1]]
        queue += [t for t in held if t is not None]
    return ends


def _note_human_ends(extras: dict, named: list[Target], by_closer: bool) -> None:
    """Rewrites `extras["human_end"]` for the targets this wait names: where a closer's pending wait on each ends at
    a person, so the record shows who acts next."""
    noted = {k: v for k, v in (extras.pop("human_end", None) or {}).items() if k not in {_fmt(t) for t in named}}
    if by_closer:
        for target in named:
            ends = _human_ends(target)
            if ends:
                noted[_fmt(target)] = [_fmt(e) for e in ends]
    if noted:
        extras["human_end"] = noted


def _drop_closer_edge(cycle: _Cycle, me: Target) -> bool:
    """A cycle closed by a closer's pending wait on `me` drops that edge: the closer waits to observe what `me`
    delivers, while `me`'s wait is a prerequisite (otherwise the owner's wait on it is refused as a cycle). True when the edge was dropped."""
    if cycle.reason != CLOSER_PENDING_REASON:
        return False
    back = Item(*cycle.back)
    comment_id, rec = find_record(back)
    if unknown(rec) or not rec or me not in rec.get("targets", []):
        return False
    log(f"waiting: {back.repo}#{back.number} closer wait on {_fmt(me)} dropped: {_fmt(me)} waits on it")
    extras = _extras(rec)
    if "checks" in extras:  # its hold until `me` closes (until_closed) goes with the edge, or both would wait for ever
        extras["checks"] = [c for c in extras["checks"] if c != ("issue_closed", (_fmt(me),))]
        if not extras["checks"]:
            del extras["checks"]
    return _write_record(back, comment_id, [t for t in rec["targets"] if t != me], rec.get("reason", ""), **extras)


def _refuse(item: Item, problem: str) -> bool:
    """A wait the fleet cannot record (no caller to hand it back to, or a second refusal after the hand-back):
    the fleet's own fault, which recording it again cannot change, so the item waits on the fault gap
    (retry.fault()): never `needs-human`, and no decider runs."""
    log(f"waiting: {item.repo}#{item.number} refused wait: {problem}")
    retry.fault(item, f"its wait could not be recorded: {problem}")
    return False


def _hand_back(item: Item, problem: str, on_refusal) -> bool:
    log(f"waiting: {item.repo}#{item.number} wait not recorded, handed back: {problem}")
    on_refusal(problem)
    return False


_label_ready: set[str] = set()


def _ensure_waiting_label(repo: str) -> None:
    if repo in _label_ready:
        return
    _gh(repo, ["label", "create", STATE_WAITING, "--repo", repo, "--force", "--color", "d4c5f9",
               "--description", "Waiting on other items (see the fleet-record comment)"])
    _label_ready.add(repo)


def _validate_events(item: Item, events: list[Event]) -> None:
    for etype, match in events:
        if etype not in EVENT_TYPES:
            raise _Invalid(f"`{etype}` is not an event condition type (expected one of {', '.join(EVENT_TYPES)})")
        if item.kind != "pr":
            raise _Invalid(f"an event({etype}, ...) condition applies to a PR, and this is an issue")
        if not isinstance(match, str) or not _SHA_RE.match(match):
            raise _Invalid(f"`{match}` is not a head sha (event({etype}, ...) matches on a PR's head sha)")


_ARG_RE = {"repo": re.compile(r"^[\w.-]+/[\w.-]+$"), "ref": re.compile(r"^[\w.-]+/[\w.-]+#\d+$"), "sha": _SHA_RE}


def _validate_checks(checks: list[Check]) -> None:
    """A check names a function in consumer/checks.py that fleet-bounds.yml lists under check_primitives, and its
    arguments fit that function: the right count, `repo` an existing owner/repo (never `unknown`), `ref` an
    owner/repo#N, `sha` hex, and none a `<placeholder>`."""
    from consumer import checks as checks_module  # lazy: checks imports credentials

    for primitive, args in checks:
        if primitive.startswith("_") or not callable(getattr(checks_module, primitive, None)):
            raise _Invalid(f"`{primitive}` is not a function in consumer/checks.py")
        if not bounds.is_allowed("check_primitives", primitive):
            raise _Invalid(f"`{primitive}` is not listed under check_primitives in fleet-bounds.yml")
        params = list(inspect.signature(getattr(checks_module, primitive)).parameters.values())
        shown = _check_condition((primitive, args))
        if not sum(p.default is p.empty for p in params) <= len(args) <= len(params):
            raise _Invalid(f"`{shown}` has {len(args)} argument(s); `{primitive}` takes {', '.join(p.name for p in params)}")
        for param, arg in zip(params, args):
            pattern = _ARG_RE.get(param.name)
            if "<" in arg or ">" in arg or (pattern and not pattern.match(arg)) or arg.split("#")[0].lower() == "unknown":
                raise _Invalid(f"`{arg}` is not a valid `{param.name}` in `{shown}` (a placeholder, `unknown`, or the wrong shape)")
            probe = _gh(arg, ["api", f"repos/{arg.split('#')[0]}"]) if param.name in ("repo", "ref") else None
            if probe is not None and probe.returncode != 0 and _HTTP_404_RE.search(probe.stderr or ""):
                raise _Invalid(f"`{arg}` is in a repo that does not exist")
        if primitive == "workflow_succeeded" and checks_module.workflow_lookup(args[0], args[1])[0] == "missing":
            raise _Invalid(f"`{args[1]}` is not a workflow of {args[0]} (give its file name or display name)")


UNKNOWN_LIMIT_SECONDS = 2 * 60 * 60  # a check UNKNOWN on every pass this long sends its item to needs-human
_last_error: dict[Check, str] = {}


def _park(item: Item, body: str) -> bool:
    """Routes the item to needs-human as a DECISION: the comment says why, then asks a question with options. Only
    for a wait that can never be met because of the item's own targets, or the owner's chosen option: a wait the
    fleet failed to evaluate is its own failure (_fail_or_retry(fleet_side=True)), which offers none."""
    from consumer.decision import format_decision_comment
    from consumer.escalate import failure_decision

    from consumer.decision import with_action

    ask = format_decision_comment(failure_decision("this wait, which nothing can release by itself"))
    ok = transition(item, STATE_NEEDS_HUMAN)
    if ok:  # a failed write is retried every pass, and must not add a comment each time
        _run(["gh", "issue", "comment", str(item.number), "--repo", item.repo, "--body",
              with_action(f"{body}\n\n{ask}\n\n(via {PRODUCT_NAME})", item.kind)], env=env_for(item.repo))
    return ok


def _unknown_expired(item: Item, rec: dict | None, unknown: list[Check]) -> bool:
    """Tracks how long the item's checks have been UNKNOWN (record field `unknown`: {since, error}); past the
    limit routes it to needs-human naming the check and the last error. UNKNOWN is the fleet failing to evaluate the
    check, never the item's targets failing it (that is FAILED), so no options are offered and no decider runs. True
    when the limit passed."""
    seen = (rec or {}).get("unknown") or {}
    if not unknown:
        if seen:
            update_record(item, unknown=None)
        return False
    error = _last_error.get(unknown[0]) or seen.get("error") or "unreadable"
    if not seen:
        update_record(item, unknown={"since": time.time(), "error": error})
        return False
    if time.time() - float(seen.get("since") or 0) <= UNKNOWN_LIMIT_SECONDS:
        return False
    named = _check_condition(unknown[0])
    if _fail_or_retry(item, "CHECK_UNKNOWN", f"`{named}` could not be evaluated for over 2 hours",
                      f"`{named}` could not be evaluated on any check pass for over 2 hours, so it cannot release "
                      f"this item. Last error: {error}", fleet_side=True):
        _clear(item)
    return True


def check_met(check: Check) -> bool | str:
    """True (met), False (not met), FAILED (can never be met) or UNKNOWN. Fails closed: an error, an unreadable result or a
    primitive no longer listed is UNKNOWN, which never counts as met."""
    primitive, args = check
    try:
        from consumer import checks as checks_module

        if not bounds.is_allowed("check_primitives", primitive):
            return UNKNOWN
        result = getattr(checks_module, primitive)(*args)
        if not isinstance(result, dict) or not isinstance(result.get("ok"), bool):
            _last_error[check] = "unreadable result"
            return UNKNOWN
        if str(result.get("evidence", "")).startswith("error:"):  # the primitive could not evaluate its arguments
            _last_error[check] = result["evidence"]
            return UNKNOWN
        if result.get("failed") or result.get("unevaluable"):  # a nonexistent commit or workflow never becomes met
            return FAILED
        return result["ok"]
    except Exception as e:  # noqa: BLE001
        log(f"waiting: check {_check_condition(check)} errored, counted as not met: {e!r}")
        _last_error[check] = repr(e)
        return UNKNOWN


def _never_met(item: Item, checks: list[Check]) -> str:
    """Why no wait is recorded on `checks`, or "": a check that already reports it can never be met (FAILED: its
    workflow is disabled, its run failed, its commit or workflow does not exist), or one that differs only in sha
    from a recorded check that FAILED, for the same primitive and workflow. Each check is evaluated once."""
    from consumer import checks as checks_module  # lazy: checks imports credentials

    def shown(check: Check) -> str:
        try:
            ev = str(getattr(checks_module, check[0])(*check[1]).get("evidence", ""))
        except Exception:  # noqa: BLE001
            ev = ""
        return f"{_check_condition(check)} can never be met" + (f": {ev}" if ev else "")

    recorded = (as_unknown(find_record(item)[1]) or {}).get("checks") or []
    for check in checks:
        if check_met(check) == FAILED:
            return shown(check)
        try:
            names = [p.name for p in inspect.signature(getattr(checks_module, check[0])).parameters.values()]
        except Exception:  # noqa: BLE001
            continue
        if "sha" not in names:
            continue
        def rest(c: Check) -> tuple:
            return tuple(a for n, a in zip(names, c[1]) if n != "sha")
        for old in recorded:
            if old != check and old[0] == check[0] and len(old[1]) == len(check[1]) and rest(old) == rest(check) \
                    and check_met(old) == FAILED:
                return (f"{_check_condition(check)} differs only in sha from {_check_condition(old)}, which already "
                        f"failed and can never be met: {shown(old).split(': ', 1)[-1]}")
    return ""


_CLOSER_REASONS = (CLOSER_PENDING_REASON, UPSTREAM_WAIT_REASON, DISPATCH_WAIT_REASON)


def _already_met(checks: list[Check]) -> str:
    """Why a closer's wait on `checks` is refused, or "": a condition already met when written flips at once and
    runs the closer again on unchanged inputs (ADR-0020 A5). The closer reads the met condition as evidence."""
    for check in checks:
        if check_met(check) is True:
            return (f"{_check_condition(check)} is already met, so a wait on it would flip at once and run the "
                    "closer again unchanged; use it as evidence, or wait on something that has not happened yet")
    return ""


def _runnable_checks(checks: list[Check]) -> tuple[list[Check], bool, str]:
    """(checks, moved, refused): each `workflow_succeeded` check whose workflow will not run for its sha is moved to
    a run the fleet dispatched on dev (dev_dispatch.runnable); `refused` names one that will never run and cannot be
    dispatched, so no wait is recorded on it. A `release_published` check that nothing will publish is cut by the fleet
    (release_cut.ensure); one it must not cut is refused the same way."""
    from consumer import dev_dispatch, release_cut  # lazy: both read the enabled repos

    out, moved = [], False
    for check in checks:
        cut, why = release_cut.ensure(check)
        if cut == release_cut.REFUSED:
            return checks, False, why
        outcome, new, why = dev_dispatch.runnable(check)
        if outcome == dev_dispatch.REFUSED:
            return checks, False, why
        moved = moved or outcome == dev_dispatch.MOVED
        out.append(new)
    return out, moved, ""


def wait_on(item: Item, targets, reason: str = "", *, keep_state: bool = False, events=None, checks=None,
            on_refusal=None, until_closed: bool = False, replay: bool = False, failed_ok: bool = False) -> bool:
    """The one way the fleet makes an item wait; the only writer of record conditions.
    `targets` is one target or several (int, "#N", "repo#N" or "owner/repo#N", relative to the
    item's repo). Conditions already recorded stay. `events` ([(type, match)], PRs only: today
    `("check_suite", <head sha>)`) replaces the item's recorded event conditions. Validates first;
    an invalid wait puts the item at `needs-human` with the reason and returns False. Otherwise
    writes the record and transitions the item to `waiting` (an issue to `ready`, a PR with no
    state, when every item condition is already met and there is no event condition), then
    returns True. `checks` ([(primitive, args)], e.g. `("release_published", ("owner/repo", "core-v1"))`) replaces the
    item's recorded `check(primitive, args)` conditions; the primitive must be a function in
    consumer/checks.py listed under `check_primitives` in fleet-bounds.yml, and the bounded check
    pass (check_pass()) releases the item when every check is met. `keep_state=True` (the migration, for items that carry another state label)
    records the conditions and leaves the item's state alone. When a chain of waits behind a target cannot be read
    (_read_edges), the wait is neither recorded nor refused: nothing is written. That, a record that cannot be read or
    written and a state label that cannot be applied return UNWRITTEN (falsy; wait_or_keep() keeps such a wait),
    where a refusal returns False. `on_refusal(problem)`, when given, takes a refusal
    instead of `needs-human`: the caller hands it back to the agent that named the wait. A cycle closed by
    a closer's pending wait drops that wait (_drop_closer_edge) and records this one; that closer then runs again.
    `until_closed=True`, for a caller that read the targets as open and says it waits on them: a target is_met()
    already counts as met (a post-merge wait whose PR merged) also gets `check(issue_closed, <ref>)`, so the item
    waits until it closes, and this call never releases the item or runs its next step. `replay=True` (write_kept())
    makes a wait kept after it was accepted: a closer's wait whose check is met by now is recorded, not refused as
    already met (it flips at the next check pass, as the written wait would have), so it never takes the fault gap.
    `failed_ok=True` records a check that already FAILED: the next re-check routes it (a deploy wait)."""
    refuse = _refuse if on_refusal is None else lambda _item, problem: _hand_back(_item, problem, on_refusal)
    single = isinstance(targets, (str, int)) or (isinstance(targets, tuple) and len(targets) == 2
                                                 and isinstance(targets[1], int))
    targets = [targets] if single else list(targets)
    events = [(str(t), str(m).lower()) for t, m in events] if events else []
    checks = [(str(p), tuple(str(a) for a in args)) for p, args in checks] if checks else []
    resolved: list[Target] = []
    for t in targets:
        r = resolve_target(item.repo, t)
        if r is None:
            return refuse(item, f"`{t}` is not a valid target (expected #N or owner/repo#N)")
        if r not in resolved:
            resolved.append(r)
    # A target in a repo the fleet does not run is read-only: it waits on `check(issue_closed, <ref>)`.
    enabled = {r.lower() for r in load_enabled_repos()}
    foreign = [t for t in resolved if t != (item.repo, item.number) and t[0].lower() not in enabled]
    for t in foreign:
        if read_target(t) == NOT_FOUND:
            return refuse(item, f"{_fmt(t)} does not exist (or cannot be read)")
        if ("issue_closed", (_fmt(t),)) not in checks:
            checks.append(("issue_closed", (_fmt(t),)))
    resolved = [t for t in resolved if t not in foreign]
    by_closer = reason == CLOSER_PENDING_REASON
    checks, moved, refused = _runnable_checks(checks)
    if refused:
        return refuse(item, refused)
    if moved and reason == CLOSER_PENDING_REASON:
        reason = DISPATCH_WAIT_REASON  # the closer waits on a run the fleet dispatched for it
    if not resolved and not events and not checks:
        return False
    released = None
    try:
        _validate_events(item, events)
        _validate_checks(checks)
        try:
            _validate(item, resolved)
        except _Cycle as cycle:
            if not _drop_closer_edge(cycle, (item.repo, item.number)):
                raise
            released = Item(*cycle.back)
            _validate(item, resolved)
        never = _never_met(item, checks) if checks and not failed_ok else ""
        if never:
            raise _Invalid(never)
        met_now = _already_met(checks) if checks and reason in _CLOSER_REASONS and not replay else ""
        if met_now:
            raise _Invalid(met_now)
    except _Invalid as e:
        return refuse(item, str(e))
    except _Unread as e:  # neither accepted nor refused: nothing is written
        log(f"waiting: {item.repo}#{item.number} wait deferred, not recorded: the waits of {e} could not be read, "
            "so a cycle cannot be ruled out")
        if released is not None:  # its edge is already dropped: it must still run again
            pool.submit_background(_recheck_one, released, f"{item.repo}#{item.number}")
        return UNWRITTEN
    comment_id, existing = find_record(item)
    if comment_id is COULD_NOT_READ:
        log(f"waiting: {item.repo}#{item.number} could not write the record: it could not be read")
        return UNWRITTEN
    conditions = list((existing or {}).get("targets", []))
    conditions += [t for t in resolved if t not in conditions]
    extras = _extras(existing)
    extras.pop("recheck_at", None)  # a wait on something that will change supersedes a timed re-check
    if events:
        extras["events"] = events
    if checks:
        extras["checks"] = checks
    reason = reason or (existing or {}).get("reason", "")
    _note_human_ends(extras, resolved + foreign, by_closer)
    if until_closed:
        held = [("issue_closed", (_fmt(t),)) for t in resolved if is_met(t, item.repo)]
        if held:
            kept = list(extras.get("checks") or [])
            extras["checks"] = kept + [c for c in held if c not in kept]
    if not _write_record(item, comment_id, conditions, reason, **extras):
        log(f"waiting: {item.repo}#{item.number} could not write the record")
        return UNWRITTEN
    waits = ([_fmt(t) for t in conditions] + [_event_condition(e) for e in extras.get("events", [])]
             + [_check_condition(c) for c in extras.get("checks", [])])
    log(f"waiting: {item.repo}#{item.number} waits on {', '.join(waits)}")
    if released is not None:  # after this wait is written, so the closer it re-runs sees it
        pool.submit_background(_recheck_one, released, f"{item.repo}#{item.number}")
    if keep_state:
        return True
    all_met = not (until_closed and resolved) and not extras.get("events") and not extras.get("checks") \
        and all(is_met(t, item.repo) for t in conditions)
    if all_met and item.kind != KIND_EPIC and (
            item.kind == "pr" or _has_next_step({"reason": reason, "targets": conditions}, item)):
        # Every condition is already met: the step the wait names runs now (recheck(): the closer, the post-merge
        # step, the live verifier, a PR's re-dispatch), never `ready` or no state. An issue whose closer only waited
        # on this went straight back to the implementer (a wait on an already-deployed change), and a released PR with no state is a dead end. It stays
        # `waiting` until that step runs, so a re-check deferred by a self-deploy drain is picked up at startup.
        _ensure_waiting_label(item.repo)
        ok = transition(item, STATE_WAITING)
        if ok:
            pool.submit_background(_recheck_one, item, "its already-met wait")
        return ok or UNWRITTEN
    if all_met and item.kind != KIND_EPIC:  # a generic issue wait names no step: the issue is work again
        ok = transition(item, STATE_READY)
        _clear(item)
        return ok or UNWRITTEN
    _ensure_waiting_label(item.repo)
    ok = transition(item, STATE_WAITING)
    if ok and item.kind == "pr" and extras.get("events") and not extras.get("checks") \
            and all(is_met(t, item.repo) for t in conditions) and _events_met(item, extras["events"]):
        # The suite completed before (or just as) the wait was recorded: no event is left to come.
        _release_pr(item, "wait recorded after the suite completed")
        return ok
    if ok and all_met:  # an epic whose every milestone is already closed goes straight to its closure check
        recheck(item)
    return ok or UNWRITTEN


TIMED_RECHECK_SECONDS = 6 * 60 * 60  # a timed wait: the check pass runs the closer again after this long
MAX_TIMED_RECHECKS = 8  # timed waits an item gets (two days) before the closer's own outcome stands


def wait_until(item: Item, reason: str = CLOSER_PENDING_REASON, seconds: float = TIMED_RECHECK_SECONDS) -> bool:
    """A bounded time-based wait, for a result nothing observable names yet: the record carries `recheck_at`, the
    item is `waiting`, and the 15-minute check pass (check_pass()) runs its next step (the closer, which runs the
    verifier again) once the time has passed. Returns False, writing nothing, once the item has had
    MAX_TIMED_RECHECKS of them (the caller routes as it would without a wait) or when the record cannot be written."""
    comment_id, existing = find_record(item)
    if comment_id is COULD_NOT_READ:
        log(f"waiting: {item.repo}#{item.number} could not write the timed record: it could not be read")
        return False
    count = int((existing or {}).get("timed_rechecks") or 0)
    if count >= MAX_TIMED_RECHECKS:
        return False
    extras = _extras(existing)
    extras["recheck_at"] = time.time() + seconds
    extras["timed_rechecks"] = count + 1
    reason = reason or (existing or {}).get("reason", "")
    if not _write_record(item, comment_id, list((existing or {}).get("targets", [])), reason, **extras):
        log(f"waiting: {item.repo}#{item.number} could not write the timed record")
        return False
    log(f"waiting: {item.repo}#{item.number} waits for a timed re-check ({count + 1} of {MAX_TIMED_RECHECKS})")
    _ensure_waiting_label(item.repo)
    return bool(transition(item, STATE_WAITING))


def hold_spent_timed_wait(item: Item) -> bool:
    """The timed re-check budget is spent (ADR-0020 A4). Running the closer again on unchanged inputs breaks A5 and
    a bare `needs-human` is not a decision, so the item stays `waiting` and is marked for the dashboard's
    stalled-chain view (`stall.shown_at`, `stall.timed_exhausted`). It runs its closer again when the fleet next
    dispatches in its repo (wake_spent_waits): the event that produces a fleet-owned live result."""
    comment_id, existing = find_record(item)
    if unknown(existing):
        return False
    extras = _extras(existing)
    extras.pop("recheck_at", None)
    stall = dict(extras.get("stall") or {})
    stall.setdefault("shown_at", time.time())
    stall["timed_exhausted"] = True
    extras["stall"] = stall
    if not _write_record(item, comment_id, list((existing or {}).get("targets", [])),
                         (existing or {}).get("reason", ""), **extras):
        return False
    log(f"waiting: {item.repo}#{item.number} timed re-checks spent: stays waiting for the next dispatch in "
        f"{item.repo}, shown on the dashboard")
    _ensure_waiting_label(item.repo)
    return bool(transition(item, STATE_WAITING))


def _write_spent_mark(item: Item, mark: dict) -> bool:
    """The spent-wait marker (`mark`) written back; a newer timed wait stands instead. False when it could not be."""
    comment_id, rec = find_record(item)
    if unknown(rec):
        return False
    if (rec or {}).get("recheck_at"):
        return True
    extras = _extras(rec)
    extras["stall"] = {**(extras.get("stall") or {}), **mark}
    return _write_record(item, comment_id, list((rec or {}).get("targets", [])), (rec or {}).get("reason", ""),
                         **extras)


def _remark_spent(item: Item, mark: dict) -> bool:
    """A woken spent timed wait whose closer was deferred, its failure unrecorded, gets its marker (`mark`) back, so
    the next dispatch wakes it again: without it the item is left `waiting` on nothing. False when it could not be
    written: the retry path puts it back (recheck())."""
    if _write_spent_mark(item, mark):
        retry.done(item)
        return True
    log(f"waiting: {item.repo}#{item.number} spent timed wait could not be put back")
    retry.failed(item, "its spent timed wait could not be put back", spent_mark=mark)
    return False


def _woken_step(item: Item, mark: dict, step) -> str:
    try:
        return step()
    except pool.RecordUnread:  # _next_step() swallows it, and no message redelivers a woken wait
        _remark_spent(item, mark)
        raise


def wake_spent_waits(repo: str, exclude: int | None = None) -> list[str]:
    """A dispatch ran in `repo`: every item there holding a spent timed wait runs its closer again, once. A closer
    deferred because its failure could not be recorded has not had that run: the item holds the spent wait again."""
    out = []
    for n, _ in _open_waiting(repo):
        if n == exclude:
            continue
        item = Item(repo, n)
        comment_id, rec = find_record(item)
        stall = (as_unknown(rec) or {}).get("stall") or {}
        if not stall.get("timed_exhausted"):
            continue
        labels = current_issue_labels(repo, n)
        if labels is None:
            continue  # it may be an epic, whose closer run is counted: the next dispatch comes back to it
        mark = {k: stall[k] for k in ("timed_exhausted", "shown_at") if k in stall}
        stall = {k: v for k, v in stall.items() if k not in ("timed_exhausted", "shown_at")}
        extras = _extras(rec)
        extras.pop("stall", None)
        if stall:
            extras["stall"] = stall
        if not _write_record(item, comment_id, list(rec.get("targets") or []), rec.get("reason", ""), **extras):
            log(f"waiting: {item.repo}#{item.number} not woken: its spent timed wait's marker could not be removed")
            continue  # run with the marker left there, its closer would run again on every dispatch
        if STATE_EPIC in labels:
            from consumer import epic  # lazy: epic imports this module

            outcome = epic.run_counted_epic_closure(repo, n, trigger=run_item.TIMED_RECHECK)
            if outcome in (epic.CLOSURE_DEFERRED, epic.CLOSURE_UNREAD, epic.CLOSURE_UNRECORDED):  # it swallows the deferral itself
                _remark_spent(item, mark)
            out.append(f"{repo}#{n}: {outcome}")
            continue
        from consumer.closure import recheck_closure  # lazy: closure imports this module

        step = functools.partial(_woken_step, item, mark, functools.partial(recheck_closure, repo, n,
                                                                          trigger=run_item.TIMED_RECHECK))
        out.append(f"{repo}#{n}: {_next_step(item, as_unknown(find_record(item)[1]) or {}, step)}")
    return out


def _clear(item: Item, met: bool = False, keep: bool = True) -> bool:
    """Drops the item's wait. `met`: its conditions are met and it is being released, so a blocker it waited on
    (a target) closed or was fixed: recorded in its attempts as progress (consumer/budget.py), like an owner
    comment. A PR waiting on its out-of-scope blocker would otherwise, once it closed, still be charged the attempt that
    found the blocker and be parked "budget spent" two runs later.
    Not `met` (e.g. a park): what it waited on is kept in the record's `depends` (_keep_dropped()).
    A clear that cannot be made is kept for the retry path (`keep`). True when nothing is left to write."""
    comment_id, rec = find_record(item)
    if comment_id is COULD_NOT_READ:
        log(f"waiting: {item.repo}#{item.number} wait not cleared: its record could not be read")
        if keep:
            retry.keep(item, {"kind": "clear", "met": met}, "its wait could not be cleared")
        return False
    if comment_id is not None and ((rec or {}).get("targets") or (rec or {}).get("events")
                                   or (rec or {}).get("checks") or (rec or {}).get("recheck_at")):
        extras = _extras(rec)
        extras.pop("recheck_at", None)
        extras.pop("timed_rechecks", None)
        extras.pop("events", None)
        extras.pop("checks", None)
        extras.pop("unknown", None)
        extras.pop("core_wait", None)
        extras.pop("stall", None)
        extras.pop("retry_gap", None)
        extras.pop("human_end", None)
        if not met:
            _keep_dropped(extras, rec)
        if met and rec.get("targets"):
            from datetime import datetime, timezone

            extras["attempts"] = list(extras.get("attempts") or []) + [{
                "at": datetime.now(timezone.utc).isoformat(), "agent": "wait", "progress": True,
                "outcome": "blocker resolved: " + ", ".join(_fmt(t) for t in rec["targets"])}]
        if not _write_record(item, comment_id, [], (rec or {}).get("reason", ""), **extras):
            if keep:
                retry.keep(item, {"kind": "clear", "met": met}, "its wait could not be cleared")
            return False
    return True


# ------------------------------------------------------------------ re-check on the target's change

def _intake_rows(repo: str, rows: list) -> list:
    """The listed issues the fleet may work (intake.may_work_issue()), from the labels the listing carries."""
    return [r for r in rows if intake.may_work_issue(repo, int(r["number"]), r.get("labels") or []) is True]


def _intake_pr_rows(repo: str, rows: list) -> list:
    """The listed pull requests the fleet may work (intake.may_work_pr()), from what the listing carries."""
    return [r for r in rows
            if intake.may_work_pr(repo, int(r["number"]), r.get("author"), r.get("labels")) is True]


def _open_waiting(repo: str) -> list[tuple[int, list[Target]]]:
    rows = _listing("open_waiting", repo, ["issue", "list", "--repo", repo, "--state", "open", "--label",
                                           STATE_WAITING, "--limit", "200", "--json", "number,labels"])
    out = []
    for row in with_comments(repo, _intake_rows(repo, rows)):
        rec = record_from_comments(row.get("comments"))
        out.append((int(row["number"]), (rec or {}).get("targets", [])))
    return out


def _open_escalated(repo: str) -> list[tuple[int, list[Target]]]:
    """(number, item conditions) of every open `needs-human` issue whose record carries `stall.escalated_at`
    and conditions: a stalled wait the fleet escalated, not a real decision."""
    rows = _listing("open_escalated", repo, ["issue", "list", "--repo", repo, "--state", "open", "--label",
                                             STATE_NEEDS_HUMAN, "--limit", "200", "--json", "number,labels"])
    out = []
    for row in with_comments(repo, _intake_rows(repo, rows)):
        rec = record_from_comments(row.get("comments")) or {}
        if not ((rec.get("stall") or {}).get("escalated_at")):
            continue
        if not (rec.get("targets") or rec.get("checks")):
            continue
        out.append((int(row["number"]), rec.get("targets", [])))
    return out


def _stall_is_current(item: Item) -> bool:
    """True when the item's latest decision comment is the stall escalation's (stall._comment): the stall is why it
    is at `needs-human` now. A second check behind supersede_stall(), for a record whose marker outlived a later
    marked decision. Unreadable comments read as not current: a decision is never withdrawn."""
    from consumer.decision import DECISION_COMMENT_MARKER

    result = _gh(item.repo, _comments_args(item))
    if result is None or result.returncode != 0:
        return False
    rows = reads.json_rows(result.stdout)
    if rows is COULD_NOT_READ:
        return False
    latest = None
    for comment in trusted_comments(rows):
        body = comment.get("body") or ""
        if DECISION_COMMENT_MARKER in body:
            latest = body
    return latest is not None and "**Stalled**" in latest


def supersede_stall(item: Item) -> bool:
    """Drops the record's `stall.escalated_at`: the stall escalation is no longer why the item is where it is.
    transition() calls this before every `needs-human` write, so any later route there (a closer's, decider's or
    failure's, with or without a comment) is never withdrawn by _release_escalated(); stall.py sets the marker
    again after its own park. Every other field stays. True when there was no marker or it was removed."""
    comment_id, rec = find_record(item)
    if comment_id is COULD_NOT_READ:
        log(f"waiting: {item.repo}#{item.number} could not remove the stall marker: the record could not be read")
        return False
    if rec is None or rec is RECORD_UNKNOWN or not (rec.get("stall") or {}).get("escalated_at"):
        return True
    extras = _extras(rec)
    stall = {k: v for k, v in extras.pop("stall").items() if k != "escalated_at"}
    if stall:
        extras["stall"] = stall
    ok = _write_record(item, comment_id, list(rec.get("targets") or []), rec.get("reason", ""), **extras)
    if not ok:
        log(f"waiting: {item.repo}#{item.number} could not remove the stall marker")
    return ok


def _is_fault(item: Item) -> bool | None:
    """Whether the issue is held for the owner (a fleet fault or unapproved finding); None when it cannot be read. Only the fleet
    repo's issues are read: elsewhere every dispatch reads the body and skips a held one."""
    from consumer import capability_gap

    if item.repo != capability_gap.FLEET_REPO:
        return False
    data = _gh_json(item.repo, ["api", f"repos/{item.repo}/issues/{item.number}"])
    if not isinstance(data, dict):
        return None
    return capability_gap.is_fault_row(item.repo, data)


def _hold_met_fault(item: Item, rec: dict) -> str | None:
    """A fleet fault whose wait is over (met, or failed and never to be met) goes back to the owner: no agent runs and
    it is never `ready`. A deploy wait is held at once, as its step can run while a check is still pending. None when
    the item is no fault, or still waits on a check."""
    held = _is_fault(item)
    if held is None:  # cannot tell whether it is held: it is
        retry.failed(item, "it could not be read to tell whether it is a fleet fault")
        return "could not be read: left waiting, retried by the check pass"
    if not held:
        return None
    from consumer import capability_gap, deploy_gate  # lazy: import cycle

    if not deploy_gate.parse_wait_reason(rec.get("reason")) and any(
            check_met(c) not in (True, FAILED) for c in rec.get("checks") or []):
        return None
    ok = capability_gap.hold_fault(item.number)
    if ok:
        _clear(item, met=True)
    log(f"waiting: {item.repo}#{item.number} wait over, a fleet fault: held for the owner (ok: {ok})")
    return "held for the owner" if ok else "release FAILED"


def _release_escalated(item: Item) -> str:
    """Releases a stalled item escalated to `needs-human` once all its recorded conditions are met. A
    `needs-human` item without `stall.escalated_at` is a real decision and is left alone."""
    _, found = find_record(item)
    if found is COULD_NOT_READ:
        return "escalated, its record could not be read: retried on the next pass"
    rec = found or {}
    if not (rec.get("stall") or {}).get("escalated_at"):
        return "not waiting"
    held = _is_fault(item)
    if held is None:  # cannot tell whether it is held: it is
        return "escalated, the issue could not be read: retried on the next pass"
    if held:
        return "a fleet fault issue is held for the owner: not released"
    targets = rec.get("targets") or []
    checks = rec.get("checks") or []
    if not (targets or checks) or rec.get("events"):
        return "not waiting"
    if _unmet_targets(item, rec):
        return "escalated, still waiting on its targets"
    if any(check_met(c) is not True for c in checks):
        return "escalated, still waiting on its checks"
    if not _stall_is_current(item):
        return "not waiting"  # a later decision (closer, decider, reserved choice) supersedes the stall marker
    from consumer.epic_state import current_issue_labels

    labels = current_issue_labels(item.repo, item.number)
    if labels is None:
        return "escalated, labels unreadable: retried on the next pass"  # it may be an epic: never guessed `ready`
    if STATE_EPIC in labels:
        # An epic is never released to `ready` (claim_next_ready skips it): its closer checks the milestones and
        # then its own Done-when. The stall marker goes only once the closer has run: until then it is what keeps
        # the epic in _open_escalated(), so the next check pass tries again.
        from consumer.epic import closer_judged, run_counted_epic_closure  # lazy: epic imports this module

        log(f"waiting: {item.repo}#{item.number} escalated epic wait cleared, passed to the epic closer")
        try:
            outcome = run_counted_epic_closure(item.repo, item.number, trigger=run_item.MET_WAIT)
        except Exception as e:  # noqa: BLE001 -- still escalated: retried on the next pass
            outcome = None
            log(f"waiting: {item.repo}#{item.number} epic closer raised: {e!r}")
        if outcome is None or not closer_judged(outcome):  # a run with no verdict judged nothing: marker kept
            return f"escalated, epic closer not run yet, retried on the next pass: {outcome or 'it raised'}"
        supersede_stall(item)  # the record keeps its milestones; only the stall marker goes
        return "released to the epic closer (stalled decision withdrawn): " + outcome
    ok = transition(item, STATE_READY)
    if not ok:
        return "release FAILED"
    _clear(item, met=True)
    _run(["gh", "issue", "comment", str(item.number), "--repo", item.repo, "--body",
          "The stalled decision is withdrawn: the wait cleared, so this item is released to `ready`.\n\n"
          f"(via {PRODUCT_NAME})"], env=env_for(item.repo))
    log(f"waiting: {item.repo}#{item.number} escalated wait cleared, released to ready")
    return "released to ready (stalled decision withdrawn)"


def _open_waiting_prs(repo: str) -> list[tuple[int, list[Target], list[Event]]]:
    """(number, item conditions, event conditions) of every open `waiting` PR in the repo."""
    rows = _listing("open_waiting_prs", repo, ["pr", "list", "--repo", repo, "--state", "open", "--label",
                                               STATE_WAITING, "--limit", "200", "--json",
                                               "number,author,labels"])
    out = []
    for row in with_comments(repo, _intake_pr_rows(repo, rows)):
        rec = record_from_comments(row.get("comments"))
        out.append((int(row["number"]), (rec or {}).get("targets", []), (rec or {}).get("events", [])))
    return out


def _open_prs_at_head(repo: str, sha: str) -> list[tuple[int, list[str], dict]]:
    """(number, label names, fleet record) of every open PR in `repo` whose head is `sha`. Reads the open PRs
    and their records directly, not a `waiting` label search, which lags a fresh label write."""
    rows = _gh_json(repo, ["pr", "list", "--repo", repo, "--state", "open", "--limit", "200",
                           "--json", "number,headRefOid,author,labels"])
    if not isinstance(rows, list):
        # An unreadable list is not "no PR waits here": it was logged as `none` and the delivery was deleted.
        # check_pass() re-checks every open waiting PR, so it is released there.
        log(f"waiting: open PRs of {repo} could not be read for check_suite at {sha}; the check pass re-checks them")
    out = []
    at_head = [r for r in (rows if isinstance(rows, list) else []) if str(r.get("headRefOid") or "").lower() == sha]
    for row in with_comments(repo, _intake_pr_rows(repo, at_head)):
        rec = record_from_comments(row.get("comments"))
        labels = [label.get("name") for label in row.get("labels") or []]
        out.append((int(row["number"]), labels, rec or {}))
    return out


def _pr_head_sha(item: Item) -> str | None:
    data = _gh_json(item.repo, ["pr", "view", str(item.number), "--repo", item.repo, "--json", "headRefOid"])
    return str((data or {}).get("headRefOid") or "").lower() or None


def _suite_pending(repo: str, sha: str) -> bool:
    """True unless every check suite on `sha` that has check runs has completed (an unreadable list counts as
    pending). A suite with 0 check runs is not counted: a runner app leaves one
    `queued` on every commit, and nothing runs in it."""
    data = _gh_json(repo, ["api", f"repos/{repo}/commits/{sha}/check-suites"])
    if not isinstance(data, dict) or not isinstance(data.get("check_suites"), list):
        return True
    return any(str(suite.get("status") or "").lower() != "completed"
               for suite in data["check_suites"] if suite.get("latest_check_runs_count") != 0)


def _events_met(item: Item, events: list[Event]) -> bool:
    """Startup re-check of a PR's event conditions: a head that moved on is met (the new head has
    its own event), a check suite with nothing pending is met."""
    head = _pr_head_sha(item)
    if head is None:
        return False
    for etype, match in events:
        if etype == EVENT_CHECK_SUITE and head == match.lower() and _suite_pending(item.repo, head):
            return False
    return True


def _release_pr(item: Item, context: str) -> str:
    """A PR's wait is met: drop its conditions and its `waiting` state, then re-dispatch it through
    dispatch_pr() (the same pipeline a fresh `synchronize` would take). While the PR's lease is held, the state is
    left alone and the re-dispatch is only recorded for the holder (poll.dispatch_pr), which runs it once it finishes
    (a recorded re-check whose wait is met is never dropped). Clearing here raced the holder, whose own wait_on then
    re-applied `waiting` over the cleared record: the PR was left waiting on nothing and refused to needs-human at
    the next startup."""
    from consumer import lease, poll  # lazy: poll imports this module

    if intake.may_work_pr(item.repo, item.number) is not True:  # unreadable: left waiting, the check pass reads again
        return "not released: not a pull request the fleet is known to handle"
    if lease.held_since(lease.pr_lease(item.repo, item.number)) is not None:
        outcome = poll.redispatch_pr(item.repo, item.number, context)
        if outcome is COULD_NOT_READ:  # nothing was recorded for the holder: the check pass reads it again
            retry.failed(item, "its wait was met but the PR could not be read")
            log(f"waiting: {item.repo}#{item.number} wait met while its lease is held but the PR could not be read "
                f"({context}); retried by the check pass")
            return "release failed, retried by the check pass"
        log(f"waiting: {item.repo}#{item.number} wait met while its lease is held, re-dispatch left to the holder "
            f"({context}): {outcome}")
        return f"re-dispatched: {outcome}"
    comment_id, rec = find_record(item)
    if comment_id is COULD_NOT_READ:  # waits cleared without this read could not be put back
        log(f"waiting: {item.repo}#{item.number} wait met but its record could not be read ({context})")
        return _retry_unread(item)
    if not transition(item, None):  # the label first: `waiting` is never left with no condition
        # The label write failed: the record and `waiting` stay, and the next check pass re-tries the release.
        retry.failed(item, "its wait was met but the label write failed")
        log(f"waiting: {item.repo}#{item.number} wait met but the label write failed ({context}); "
            "kept waiting for the next check pass")
        return "release failed, retried by the check pass"
    _clear(item, met=True)
    try:
        outcome = poll.redispatch_pr(item.repo, item.number, context)
    except pool.UsageLimited:  # no agent ran: the PR goes back to `waiting`, to be re-checked again
        pool.clear_deferred()
        if comment_id is not None and rec is not None:
            _rewrite_wait(item, comment_id, rec)
        transition(item, STATE_WAITING)
        if retry.get(item) is not None:  # already on the retry path: it stays there
            retry.schedule(item, "its re-dispatch was deferred by the usage limit")
        log(f"waiting: {item.repo}#{item.number} wait met but the usage limit is reached ({context}); wait restored")
        return "deferred (usage limit), wait restored"
    except pool.RecordUnread:  # a failure of the run could not be recorded: no message redelivers it
        pool.clear_deferred()
        lost = None if _put_back_wait(item, rec) else rec  # no `waiting` label yet: recheck_pr() puts it back
        retry.failed(item, "its wait was met but the run's failure could not be recorded", lost_wait=lost)
        log(f"waiting: {item.repo}#{item.number} wait met but its failure could not be recorded ({context}); "
            "wait restored for the next check pass")
        return "release failed, retried by the check pass"
    if outcome is None or outcome is COULD_NOT_READ:
        try:
            unreadable = outcome is COULD_NOT_READ or poll.fetch_pr(item.repo, item.number) is None
        except Exception:  # noqa: BLE001
            unreadable = True
        if unreadable:  # the PR could not be read, so nothing ran: restore the wait for the next check pass.
            # A record missing at the start is read again; if it is still unknown the label alone is
            # restored and the retry registered, so the next check pass re-checks the PR whatever the record read said.
            if comment_id is None or rec is None:
                comment_id, rec = find_record(item)
            if comment_id is not COULD_NOT_READ and comment_id is not None and rec is not None:
                _rewrite_wait(item, comment_id, rec)
            transition(item, STATE_WAITING)
            retry.failed(item, "its wait was met but the PR could not be read")
            log(f"waiting: {item.repo}#{item.number} wait met but the PR could not be read ({context}); "
                "wait restored for the next check pass")
            return "release failed, retried by the check pass"
    retry.done(item)
    log(f"waiting: {item.repo}#{item.number} wait met, re-dispatched ({context}): {outcome}")
    return f"re-dispatched: {outcome}"


def _rewrite_wait(item: Item, comment_id, rec: dict) -> None:
    """Writes the released PR's record back as it was read; kept for the retry path when that fails."""
    if not _write_record(item, comment_id, rec.get("targets", []), rec.get("reason", ""), **_extras(rec)):
        _keep_restore(item, rec.get("targets", []), rec.get("reason", ""), _extras(rec))


def _put_back_wait(item: Item, before: dict | None) -> bool:
    """Restores a released item's wait and its `waiting` state. False when either could not be written: the caller
    holds on to `before` (retry's `lost_wait`) and calls again."""
    restored = restore_waits(item, before, keep=False)
    return bool(transition(item, STATE_WAITING)) and restored


MERGE_RETRY_MARK = "merge retry pending"  # in the record's reason: the PR already failed one merge at CLEAN
MERGE_RETRY_DELAY_SECONDS = 30


def wait_for_merge_retry(item: Item, head_sha: str, reason: str) -> bool:
    """A merge failed on a CLEAN, passing PR: record it `waiting` on its next check_suite for the head.
    Unlike wait_on() it never releases at once (the caller still holds the PR's lease, so an
    immediate re-dispatch would find it busy and leave the PR stateless); release_merge_retry()
    re-dispatches it after a short delay."""
    comment_id, existing = find_record(item)
    if comment_id is COULD_NOT_READ:
        log(f"waiting: {item.repo}#{item.number} could not write the merge-retry record: it could not be read")
        return False
    extras = _extras(existing)
    extras.pop("recheck_at", None)
    extras["events"] = [(EVENT_CHECK_SUITE, head_sha.lower())]
    conditions = list((existing or {}).get("targets", []))
    if not _write_record(item, comment_id, conditions, f"{reason} -- {MERGE_RETRY_MARK}", **extras):
        log(f"waiting: {item.repo}#{item.number} could not write the merge-retry record")
        return False
    _ensure_waiting_label(item.repo)
    return transition(item, STATE_WAITING)


DIFF_RETRY_SECONDS = 30 * 60  # a PR whose diff could not be read has it read again after this long
DIFF_RETRY_MARK = "diff read retry pending"  # in the record's reason: the PR is released only once its diff reads


def wait_for_timer(item: Item, reason: str, seconds: float) -> bool:
    """A PR `waiting` on a timed re-check: once due, check_pass() re-dispatches it. Not counted against
    MAX_TIMED_RECHECKS (wait_until()), so it never ends at a person."""
    comment_id, existing = find_record(item)
    if comment_id is COULD_NOT_READ:
        log(f"waiting: {item.repo}#{item.number} could not write the timed record: it could not be read")
        return False
    extras = _extras(existing)
    extras["recheck_at"] = time.time() + seconds
    if not _write_record(item, comment_id, list((existing or {}).get("targets", [])), reason, **extras):
        log(f"waiting: {item.repo}#{item.number} could not write the timed record")
        return False
    _ensure_waiting_label(item.repo)
    return bool(transition(item, STATE_WAITING))


def wait_for_diff_retry(item: Item, reason: str) -> bool:
    """A PR's diff could not be read: it is `waiting` on a timed re-check. Once due, each check_pass() reads the diff
    and re-dispatches the PR only when that works (_diff_still_unreadable()). A timer, because a check suite that
    already completed would release it at once. Not counted against MAX_TIMED_RECHECKS: no number of failed reads
    makes this a person's decision: each failed re-read is counted on the retry path, which past its cap makes the
    PR wait on a fleet gap (_diff_still_unreadable())."""
    return wait_for_timer(item, f"{reason} -- {DIFF_RETRY_MARK}", DIFF_RETRY_SECONDS)


def _diff_still_unreadable(item: Item, rec: dict, count: bool = True) -> bool:
    """True for a diff-retry wait whose diff still cannot be read, though a later read may: the PR is held, nothing
    is dispatched, and (`count`) the failed read counts on the retry path, which past its cap makes the PR wait on a
    fleet gap (retry.failed()). A PR is never merged on a diff that was not read. A diff that can never be served is
    not held here: the release runs the PR, which routes it (decide.unreadable_diff())."""
    if not rec.get("recheck_at") or DIFF_RETRY_MARK not in rec.get("reason", ""):
        return False
    from consumer import decide  # lazy: decide imports transition, which imports this module

    unreadable = decide.pr_diff(item.repo, item.number) is None \
        and decide.take_unservable_diff(item.repo, item.number) is None
    if unreadable and count:
        retry.failed(item, "its diff could not be read")
    return unreadable


CODE_SCANNING_RETRY_SECONDS = 10 * 60  # a PR the CodeQL gate could not judge has it read again after this long
CODE_SCANNING_RETRY_MARK = "code scanning retry pending"  # in the record's reason, as DIFF_RETRY_MARK


def wait_for_code_scanning_retry(item: Item, reason: str) -> bool:
    """A PR whose code-scanning results could not be read, or whose head is not analysed yet: `waiting` on a timed
    re-check, bounded as a diff-retry wait is (_code_scanning_still_unread())."""
    return wait_for_timer(item, f"{reason} -- {CODE_SCANNING_RETRY_MARK}", CODE_SCANNING_RETRY_SECONDS)


def _is_code_scanning_wait(rec: dict) -> bool:
    """True while the record is a wait_for_code_scanning_retry() wait (a released one keeps its reason, not its
    timer)."""
    return bool(rec.get("recheck_at")) and CODE_SCANNING_RETRY_MARK in rec.get("reason", "")


def _code_scanning_still_unread(item: Item, rec: dict, count: bool = True) -> bool:
    """True for a code-scanning wait whose gate still cannot judge the PR's head: the PR is held, nothing is
    dispatched, and (`count`) a failed read counts on the retry path, which past its cap makes the PR wait on a fleet
    gap (retry.failed()). A head CodeQL has not finished on is not a failed read: it stays held, uncounted, for
    TIMED_RECHECK_SECONDS after the timer was due (`recheck_at`, which this does not move), then counts as any other."""
    if not _is_code_scanning_wait(rec):
        return False
    from consumer import decide  # lazy: decide imports transition, which imports this module

    head = decide.current_head_sha(item.repo, item.number)
    result = None if head is None else decide.open_high_severity_codeql_alerts(item.repo, item.number, head)
    why = "its head could not be read" if head is None else decide.code_scanning_hold(result)
    if result is decide.NOT_ANALYSED and time.time() - rec["recheck_at"] < TIMED_RECHECK_SECONDS:
        return True
    if why and count:
        retry.failed(item, why)
    return bool(why)


def release_merge_retry(repo: str, pr_number: int, delay: float | None = None) -> str:
    """Runs in the pool (submit_background): after a short delay, re-dispatches a PR recorded by
    wait_for_merge_retry() once, reusing its verdict. A PR that has since moved on (no longer
    `waiting` with the merge-retry record) is left alone. Never raises."""
    import time

    try:
        time.sleep(MERGE_RETRY_DELAY_SECONDS if delay is None else delay)
        item = Item(repo, pr_number, "pr")
        from consumer.decide import current_labels

        labels = current_labels(repo, pr_number)
        _, rec = find_record(item)
        if rec is COULD_NOT_READ:
            return _retry_unread(item)
        if labels is None or STATE_WAITING not in labels or MERGE_RETRY_MARK not in (rec or {}).get("reason", ""):
            return "not waiting for a merge retry"
        return _release_pr(item, "merge retry")
    except Exception as e:  # noqa: BLE001
        log(f"waiting: merge retry of {repo}#{pr_number} failed: {e!r}")
        return f"failed: {e!r}"


STATELESS_ENTRY_SECONDS = 60 * 60  # a stateless target is sent into the flow at most once an hour, however many waiters
_entered: dict[Target, float] = {}
_to_triage: set[Target] = set()  # stateless targets handed to _recheck_one, which triages them (enter_stateless)


def enter_stateless(targets: list[Target]) -> list[Target]:
    """Open issues among `targets`, in a repo the fleet runs, that carry no fleet state label (and are not epics)
    enter the flow, so the items waiting on them have a path: each is triaged as a new issue would be
    (poll.dispatch_issue_triage), or, if triage would skip it (a fleet fault issue, which nothing works), it goes
    to `needs-human` so it is shown. The waiters keep waiting on it. Items can wait on such targets (legacy out-of-scope filings that skipped triage, or issues whose
    state label was retired); nothing would ever pick them up otherwise.
    Each target at most once per STATELESS_ENTRY_SECONDS. Returns the targets sent; never raises."""
    sent: list[Target] = []
    try:
        enabled = {r.lower() for r in load_enabled_repos()}
        now = time.time()
        for target in targets:
            if target[0].lower() not in enabled or now - _entered.get(target, 0.0) < STATELESS_ENTRY_SECONDS:
                continue
            info = read_target(target)
            if (not isinstance(info, dict) or info["is_pr"] or info["state"] != "open"
                    or set(info["labels"]) & (RECOGNISED_STATE_LABELS | {STATE_EPIC})
                    or intake.may_work_issue(*target, info["labels"]) is not True):
                continue
            _entered[target] = now
            sent.append(target)
            if pool.get_dispatcher() is None:  # outside the poller: nothing runs triage; it is logged only
                log(f"waiting: {_fmt(target)} has no state and items wait on it (no poller here to triage it)")
                continue
            with _rechecking_lock:
                _to_triage.add((target[0].lower(), target[1]))
            pool.submit_background(_recheck_one, Item(*target), "a missing state")
    except Exception as e:  # noqa: BLE001 -- a re-check must never fail over this
        log(f"waiting: could not check targets for a missing state: {e!r}")
    return sent


def forget_entries() -> None:
    """Lets every stateless target be sent into the flow again at once (after a pause deferred what was sent)."""
    _entered.clear()


def _triage_stateless(target: Target) -> str:
    from consumer import poll  # lazy: poll imports this module
    from consumer.capability_gap import is_fault_row
    from consumer.escalate import fail_on_fault, step_fault

    repo, number = target
    data = _gh_json(repo, ["api", f"repos/{repo}/issues/{number}"])
    info = _gh_json(repo, ["api", f"repos/{repo}"])
    if not isinstance(data, dict) or not isinstance(info, dict):
        _entered.pop(target, None)
        # A failed read may be transient, and nothing else re-checks the waiters of this target on a schedule.
        if _retry_stateless_failed(target).spent:
            return "could not be read: retries spent, it goes to a fleet gap wait"
        return "could not be read; retried at the next check pass"
    if not intake.require(repo, number, data.get("labels") or []):
        return "not triaged: no intake label"
    title, body = data.get("title") or "", data.get("body") or ""
    if is_fault_row(repo, data):
        fail_on_fault(Item(repo, number), "waiting", "STATELESS_BLOCKER", step_fault(
            "a fleet fault issue other items wait on, which triage never takes and nothing works",
            "Other items wait on this issue, but it carries no state, so nothing would ever move it."))
        return "a stateless fleet fault issue others wait on: needs-human"
    trusted, reason = poll.issue_author_trusted(repo, data)
    if trusted is COULD_NOT_READ:
        _entered.pop(target, None)
        if retry.failed(Item(*target), reason, stateless=True, intake={"event": retry.OPENED}).spent:
            return f"{reason}: retries spent, it goes to a fleet gap wait"
        return f"{reason}: retried at the next check pass"
    if not trusted:
        log(f"waiting: {_fmt(target)} carries no state and items wait on it: not triaged, {reason}; "
            "a maintainer adopts it with the `ready` label")
        return f"not triaged, {reason}"
    try:
        outcome = poll.dispatch_issue_triage(repo, number, title, body, info.get("default_branch") or "",
                                             context=f"stateless blocker {_fmt(target)}")
    except pool.UsageLimited:
        _entered.pop(target, None)  # it never entered: it is sent again
        remember_if_epic(target)
        raise
    return f"had no state and items wait on it; triage: {outcome}"


def _retry_stateless_failed(target: Target) -> retry.Retry:
    return retry.failed(Item(*target), "a stateless issue other items wait on could not be read", stateless=True)


def _retry_stateless(item: Item) -> None:
    """The check pass's turn for a stateless target whose triage read failed: it is sent into the flow again once it
    reads, and forgotten once it no longer is stateless."""
    target = (item.repo, item.number)
    info = read_target(target)
    if info is COULD_NOT_READ:
        _retry_stateless_failed(target)
    elif (info == NOT_FOUND or info["is_pr"] or info["state"] != "open"
          or set(info["labels"]) & (RECOGNISED_STATE_LABELS | {STATE_EPIC})):
        retry.done(item)
    else:
        enter_stateless([target])


def remember_if_epic(target: Target, answered: bool = False) -> None:
    """The usage limit cut off a dispatch after triage marked its target `epic`: a stateless target, which
    enter_stateless() never sends again, a `ready` one in the pre-claim re-triage, which claim_next_ready() skips,
    or (`answered`) a `needs-human` one in the startup release of an owner answer, which later release passes skip.
    No message need exist for any, so its planner is remembered in the pause record (resume_unplanned_epics()).
    Unreadable labels are remembered too: the run re-reads them."""
    from consumer import usage_limit  # lazy: only this path needs it

    try:
        labels = current_issue_labels(*target)
    except Exception:  # noqa: BLE001
        labels = None
    if labels is None or STATE_EPIC in labels:
        usage_limit.remember_epic(*target, answered=answered)


def resume_unplanned_epics() -> None:
    """Poller startup and usage-limit resume: runs each planner a usage limit cut off (remember_if_epic()). Never
    raises over one epic: it stays remembered and the others are still run."""
    from consumer import usage_limit

    for target in usage_limit.remembered_epics():
        try:
            _plan_remembered(target)
        except pool.AgentDeferred:  # the pause again, or a drain
            pool.clear_deferred()
            log(f"waiting: {_fmt(target)} planner deferred, still remembered")
        except Exception as e:  # noqa: BLE001
            log(f"waiting: {_fmt(target)} planner after the usage limit failed: {e!r}")


def _plan_remembered(target: Target) -> None:
    """One remembered epic's planner. It is forgotten once the planner has run, or the issue is no longer an open
    epic in the state it was cut off in: no state or `ready`, or `needs-human` for one cut off in the startup release
    of an owner answer (that release is then finished). A pause, a deferral, an unreadable issue or a missing intake
    label keeps it for the next startup or resume."""
    from consumer import budget, poll, usage_limit
    from consumer.epic import dispatch_planner  # lazy: epic imports this module

    if usage_limit.holds():
        return
    repo, number = target
    with lease.hold(lease.issue_lease(repo, number)) as held:
        if not held or target not in usage_limit.remembered_epics():
            return
        seen = read_target(target)
        if seen is COULD_NOT_READ:
            return
        answered = usage_limit.is_answered_epic(repo, number)
        cut_off_in = {STATE_READY, STATE_NEEDS_HUMAN} if answered else {STATE_READY}
        if (seen != NOT_FOUND and seen["state"] == "open" and STATE_EPIC in seen["labels"]
                and not set(seen["labels"]) & (RECOGNISED_STATE_LABELS - cut_off_in)):
            if intake.may_work_issue(repo, number, seen["labels"]) is not True:
                return
            data = _gh_json(repo, ["api", f"repos/{repo}/issues/{number}"])
            info = _gh_json(repo, ["api", f"repos/{repo}"])
            if not isinstance(data, dict) or not isinstance(info, dict):
                return
            if answered and not clear_waits(Item(repo, number)):  # put back when the cut-off release unwound
                log(f"waiting: {_fmt(target)} could not clear the waits the owner's answer superseded")
            outcome = dispatch_planner(repo, number, data.get("title") or "", data.get("body") or "",
                                       info.get("default_branch") or "",
                                       target_repos=usage_limit.remembered_targets(repo, number))
            log(f"waiting: {_fmt(target)} planner after the usage limit: {outcome}")
            if answered:
                budget.finish_release(Item(repo, number), poll.ANSWER_RELEASE_KEY)
        usage_limit.forget_epic(repo, number)


def _unmet_targets(item: Item, rec: dict) -> list[Target]:
    """The record's item conditions that still hold it: not met, and not a no-verdict gap that a changed input has
    released (no_verdict.is_released())."""
    from consumer import no_verdict  # lazy: no_verdict imports this module's callers

    return [t for t in rec.get("targets", []) if not no_verdict.is_released(rec, t) and not is_met(t, item.repo)]


def recheck_pr(item: Item) -> str:
    """Releases a `waiting` PR whose conditions are all met."""
    if not intake.require_pr(item.repo, item.number):
        return "not worked: not a pull request the fleet handles"
    return retry.attempt(item, lambda: _recheck_pr(item))


def _recheck_pr(item: Item) -> str:
    from consumer.decide import current_labels

    entry = retry.get(item)
    labels = current_labels(item.repo, item.number)
    if labels is None:
        if entry is not None:
            retry.failed(item, "its labels could not be read")
        return "not waiting"
    before = entry.lost_wait if entry else None
    if STATE_WAITING not in labels and (before is None or STATE_NEEDS_HUMAN in labels):
        retry.done(item)  # no longer waiting: nothing to retry
        return "not waiting"
    if before is not None:
        if not _put_back_wait(item, before):
            retry.failed(item, "its wait could not be put back")
            return "its wait could not be put back: retried by the check pass"
    if entry is not None:
        entry.lost_wait = None
    context, message = _pr_wait(item)
    return message if context is None else _release_pr(item, context)


def _pr_wait(item: Item, count: bool = True, early: bool = False) -> tuple[str | None, str]:
    """(release context, "") when the `waiting` PR's wait is met (a failed check included: the pipeline decides what
    the failure means), else (None, why it still waits). `count`: a diff that still cannot be read counts as a
    failure on the retry path (False for a look that is not a re-check of the PR). `early`: an event woke the PR, so a
    code-scanning wait is judged now instead of when its timer is due (every other timed wait keeps its timer)."""
    comment_id, rec = find_record(item)
    if unknown(rec):
        return None, _retry_unread(item)
    held, rec = _retry_gap_wait(item, comment_id, rec)
    if held:
        return None, held
    if (rec or {}).get("no_verdict"):
        from consumer import no_verdict  # lazy: no_verdict imports this module's callers

        rec = no_verdict.reopen_changed(item, rec)
    unmet = _unmet_targets(item, rec or {})
    if unmet:
        enter_stateless(unmet)
        note = extensions.wait_note(item, rec or {}, unmet)
        exhausted = _unreadable_wait(item, unmet)
        if exhausted:
            return None, exhausted
        return None, "still waiting on " + ", ".join(_fmt(t) for t in unmet) + (f" ({note})" if note else "")
    due = (rec or {}).get("recheck_at")
    if due and time.time() < due and not (early and _is_code_scanning_wait(rec)):
        return None, "still waiting until its timed re-check"
    states = [(c, check_met(c)) for c in (rec or {}).get("checks") or []]
    if _unknown_expired(item, rec, [c for c, st in states if st == UNKNOWN]):
        return None, "needs-human: a check could not be evaluated"
    pending = [c for c, st in states if st is not True]
    if any(st == FAILED for _, st in states):
        return "a check it waited on failed", ""
    if pending:
        return None, "still waiting on " + ", ".join(_check_condition(c) for c in pending)
    events = (rec or {}).get("events", [])
    if events and not _events_met(item, events):
        return None, "still waiting on " + ", ".join(_event_condition(e) for e in events)
    if _diff_still_unreadable(item, rec or {}, count):
        return None, "still waiting: the PR diff still cannot be read"
    if _code_scanning_still_unread(item, rec or {}, count):
        return None, "still waiting: the CodeQL gate still cannot judge the PR's head"
    return ("startup re-check" if events else "wait re-check"), ""


def take_met_pr_wait(item: Item) -> bool:
    """For the holder of the PR's lease (poll.dispatch_pr): True, with the wait cleared, when the PR is `waiting` and
    its wait is met, so the holder runs it again instead of dropping the re-check that release recorded."""
    from consumer.decide import current_labels

    try:
        labels = current_labels(item.repo, item.number)
        if labels is None or STATE_WAITING not in labels or _pr_wait(item, count=False, early=True)[0] is None:
            return False
        if transition(item, None):
            _clear(item, met=True)
        return True
    except Exception as e:  # noqa: BLE001 -- the holder's drain loop must finish; unreadable is "not met"
        log(f"waiting: {item.repo}#{item.number} met-wait check for the lease holder failed: {e!r}")
        return False


_WAIT_KEPT = "its wait is not yet written: written by the check pass"


def _retry_unread(item: Item) -> str:
    """The item's record could not be read, so whether its wait is met is unknown: it is left as it is, and goes to
    the retry path."""
    if retry.failed(item, "its fleet record could not be read").spent:
        return "its fleet record could not be read: left alone, its retries are spent"
    return "its fleet record could not be read: left alone, retried by the check pass"


def record_gap_wait(item: Item, entry: retry.Retry) -> bool:
    """For the retry path past its cap: the item waits on the fleet gap `entry.gap`, keeping its other conditions and
    its next step. False, with nothing written over it, when its record cannot be read or written."""
    from consumer.capability_gap import FLEET_REPO

    if unknown(find_record(item)[1]):
        return False
    if entry.spent_mark and not _write_spent_mark(item, entry.spent_mark):
        return False
    if entry.stateless and not clear_waits(item):  # leftover conditions would release it to `ready`, untriaged
        return False
    restore_waits(item, entry.lost_wait)
    if not update_record(item, retry_gap=entry.gap):
        return False
    refusals: list[str] = []  # a refused wait must not become `needs-human`
    reason = OPENED_RETRY_REASON if entry.intake else STATELESS_RETRY_REASON if entry.stateless else ""
    ok = wait_on(item, [(FLEET_REPO, entry.gap)], reason, on_refusal=refusals.append, until_closed=True)
    return ok and not refusals


def _retry_gap_wait(item: Item, comment_id, rec: dict | None) -> tuple[str | None, dict | None]:
    """(why the item still waits on the fleet gap its retries ended at, `rec`), or (None, the record without that
    gap) once it has closed, or `rec` when it has none. While the gap is open the failed step is not run again."""
    from consumer.capability_gap import FLEET_REPO

    gap = (rec or {}).get("retry_gap")
    if not gap:
        return None, rec
    mine = [t for t in rec.get("targets", []) if _is_retry_gap(rec, t)]
    if mine and not is_met(mine[0], item.repo):
        return f"still waiting on fleet gap {FLEET_REPO}#{gap}", rec
    kept = {k: v for k, v in rec.items() if k not in ("retry_gap", "checks")}
    kept["targets"] = [t for t in rec.get("targets", []) if t not in mine]
    checks = [c for c in rec.get("checks") or [] if c != ("issue_closed", (f"{FLEET_REPO}#{gap}",))]
    if checks:
        kept["checks"] = checks
    if not _write_record(item, comment_id, kept["targets"], kept.get("reason", ""), **_extras(kept)):
        retry.failed(item, "its record could not be written")
        return "its ended gap wait could not be dropped: retried by the check pass", rec
    return None, kept


def recheck(item: Item) -> str:
    """Releases a `waiting` item whose conditions are all met (an issue to `ready`, a PR to dispatch_pr()). One with
    a wait still to be written (retry.holds_wait()) is not judged on what its record holds now."""
    if retry.holds_wait(item) and not retry.flush(item) and retry.holds_wait(item):
        return _WAIT_KEPT
    if item.kind == "pr":
        return recheck_pr(item)
    return retry.attempt(item, lambda: _recheck_issue(item))


def _recheck_issue(item: Item) -> str:
    with _rechecking_lock:
        stateless = (item.repo.lower(), item.number) in _to_triage
        _to_triage.discard((item.repo.lower(), item.number))
    if stateless:  # a target other items wait on, with no state: it enters the flow (enter_stateless)
        return _triage_stateless((item.repo, item.number))
    entry = retry.get(item)
    if not intake.require(item.repo, item.number):  # every re-check of a waiting issue ends here
        if entry is None or not entry.intake:
            return "not worked: no intake label"
        from consumer import poll  # lazy: poll imports this module

        return poll.run_pending_intake(item)  # which drops it
    view = current_issue_view(item.repo, item.number)
    if entry is not None and entry.intake and (view is None or STATE_WAITING not in view[1]):
        from consumer import poll  # lazy: poll imports this module

        if entry.spent:
            retry.schedule(item, entry.why)  # kept: nothing runs until its gap closes
            return "pending author check: retries spent, checked again once its fleet gap closes"
        return poll.run_pending_intake(item)
    if view is not None and STATE_NEEDS_HUMAN in view[1] and not view[0]:
        return _release_escalated(item)
    if view is None or STATE_WAITING not in view[1]:
        if view is None and entry is not None:
            retry.failed(item, "its labels could not be read")
        return "not waiting"
    closed, labels = view
    if closed:
        # A closed waiter is never released: its stale spec must not be claimed. Just clear `waiting`.
        ok = transition(item, None)
        log(f"waiting: {item.repo}#{item.number} is closed, `waiting` cleared, not released (ok: {ok})")
        return "closed, waiting cleared" if ok else "closed, clearing waiting FAILED"
    if entry is not None and entry.spent_mark:
        if not _remark_spent(item, entry.spent_mark):
            return "its spent timed wait could not be put back: retried by the check pass"
        return "timed re-checks spent: waiting for the next dispatch in its repo"
    comment_id, found = find_record(item)
    if unknown(found):
        return _retry_unread(item)
    held_by_gap, found = _retry_gap_wait(item, comment_id, found)
    if held_by_gap:
        return held_by_gap
    rec = found or {}
    if rec.get("reason") in (STATELESS_RETRY_REASON, OPENED_RETRY_REASON) and not rec.get("targets"):
        # It had no state before its retries ran out: back to that, so it is triaged and its author checked.
        opened = rec["reason"] == OPENED_RETRY_REASON
        if opened:  # saved before the label goes: nothing else would find the issue after a restart
            retry.schedule(item, "its gap wait ended", stateless=True, intake={"event": retry.OPENED})
        if not transition(item, None):
            retry.failed(item, "its gap wait ended but the label write failed")
            return "release FAILED"
        _clear(item)
        if opened:
            from consumer import poll  # lazy: poll imports this module

            return poll.run_pending_intake(item)
        return _triage_stateless((item.repo, item.number))
    if rec.get("no_verdict"):
        from consumer import no_verdict  # lazy: no_verdict imports this module's callers

        rec = no_verdict.reopen_changed(item, rec)
    unmet = _unmet_targets(item, rec)
    unmet = extensions.filter_unmet(item, unmet)
    enter_stateless(unmet)
    unmet_note = extensions.wait_note(item, rec, unmet)
    if not unmet and not time.time() < (rec.get("recheck_at") or 0):
        outcome = _hold_met_fault(item, rec)  # before any branch below runs an agent or writes `ready`
        if outcome:
            return outcome
    if not unmet and rec.get("no_verdict"):
        from consumer import no_verdict  # lazy: no_verdict imports this module's callers

        # A wait on a no-verdict gap has ended: the run that got no verdict is the item's next step.
        step = no_verdict.resume_step(item, rec, epic=STATE_EPIC in labels)
        if step is not None and all(check_met(c) is True for c in rec.get("checks") or []):
            outcome = _next_step(item, rec, step)
            log(f"waiting: {item.repo}#{item.number} no-verdict gap closed: {outcome}")
            return outcome
    if STATE_EPIC in labels and not _only_closer_wait(rec):
        # An unreadable milestone is retried by check_pass and escalated like any other unreadable target, not
        # left "open" for the epic completion check (which would never be re-run until a restart).
        exhausted = _unreadable_wait(item, unmet)
        if exhausted:
            return exhausted
        # A target held until it closes (wait_on(until_closed=True)) counts as met above, and is still open.
        named = {_fmt(t) for t in rec.get("targets", [])}
        held = [c for c in rec.get("checks") or []
                if c[0] == "issue_closed" and c[1][0] in named and check_met(c) is not True]
        if held and not unmet:
            return "still waiting on " + ", ".join(_check_condition(c) for c in held)
        from consumer.epic import check_epic_completion  # lazy: epic imports this module

        return check_epic_completion(item.repo, item.number)
    exhausted = _unreadable_wait(item, unmet)
    if exhausted:
        return exhausted
    if unmet:
        return "still waiting on " + ", ".join(_fmt(t) for t in unmet) + (f" ({unmet_note})" if unmet_note else "")
    due = rec.get("recheck_at")
    if due and time.time() < due:
        return "still waiting until its timed re-check"
    if (rec.get("stall") or {}).get("timed_exhausted") and not rec.get("checks"):
        return "timed re-checks spent: waiting for the next dispatch in its repo"
    from consumer import deploy_gate  # lazy: deploy_gate imports closure, which imports this module

    deploy_wait = deploy_gate.parse_wait_reason(rec.get("reason"))
    states = [(c, check_met(c)) for c in rec.get("checks") or []]
    pending = [c for c, st in states if st is not True]
    if _unknown_expired(item, rec, [c for c, st in states if st == UNKNOWN]):
        return "needs-human: a check could not be evaluated"
    failed = [c for c, st in states if st == FAILED]
    if failed:  # a run it waited on failed and nothing later that contains it succeeded: it can never be met
        primitive, args = failed[0]
        if deploy_wait or rec.get("reason") == DISPATCH_WAIT_REASON:
            if primitive == "delivered":  # (repo, sha): the repo's delivery path is broken
                if deploy_wait:
                    return deploy_gate.failed_delivery(item, args[0], args[1])
                return deploy_gate.route_failed_delivery(item, args[0], args[1])
            return deploy_gate.route_failed_deploy(item, args[1], args[2], dispatched=not deploy_wait,
                                                   run_repo=args[0])
        if rec.get("reason") in (CLOSER_PENDING_REASON, UPSTREAM_WAIT_REASON):
            from consumer.closure import recheck_closure  # lazy: closure imports this module

            outcome = _next_step(item, rec, lambda: recheck_closure(item.repo, item.number, trigger=run_item.MET_WAIT))
            log(f"waiting: {item.repo}#{item.number} {_check_condition(failed[0])} failed, closure re-run: {outcome}")
            return f"closure re-run (a check it waited on failed): {outcome}"
        where = deploy_gate.failed_in(*args) if primitive == "delivered" else COULD_NOT_READ
        # A plugin's delivery fails in its vendoring instances, which the condition does not name.
        named = "" if where is COULD_NOT_READ or where[0] == [args[0]] else f" in {', '.join(where[0])}"
        cause = f"{_check_condition(failed[0])} failed{named} and can no longer be met"
        _fail_or_retry(item, "CHECK_FAILED", cause, cause if named else "")
        return "needs-human: a check it waited on failed"
    if deploy_wait and not rec.get("checks") and deploy_gate.never_deploys(item.repo):
        # A change in a repo that never deploys (a template repo) not yet delivered to a deploying instance: look for
        # its route again; the closer does not run until that deploy has succeeded.
        routed = deploy_gate.delivery_step(item, rec, deploy_wait)
        if routed is not None:
            log(f"waiting: {item.repo}#{item.number} {routed}")
            return routed
    if pending and deploy_wait and deploy_gate.never_deploys(item.repo) and all(
            str(c[1][0]).lower() == item.repo.lower() for c in pending):
        # A deploy wait in a repo that never deploys (a template repo): no deploy is coming, so live verification
        # runs now rather than waiting for ever. A wait on another repo's deploy (the instance) is not this.
        outcome = _next_step(item, rec, lambda: deploy_gate.release_after_deploy(item, *deploy_wait),
                             charge_unchanged=True)
        log(f"waiting: {item.repo}#{item.number} waited on a deploy in a repo that never deploys; {outcome}")
        return outcome
    if pending:
        retargeted = _retarget_unrunnable(item, rec, [c for c, st in states if st is False])
        if retargeted:
            return retargeted
        return "still waiting on " + ", ".join(_check_condition(c) for c in pending)
    if item.kind != "pr":  # the wait cleared: an issue whose condition code can read is closed here
        from consumer import close_by_code  # lazy: it imports this module

        settled = close_by_code.close_if_met(item.repo, item.number)
        if settled is not None:
            _clear(item, met=True)
            log(f"waiting: {item.repo}#{item.number} wait cleared, {settled}")
            return settled
    if deploy_wait:
        # The merge is deployed: the live verifier runs now.
        outcome = _next_step(item, rec, lambda: deploy_gate.release_after_deploy(item, *deploy_wait),
                             charge_unchanged=True)
        log(f"waiting: {item.repo}#{item.number} deploy met, {outcome}")
        return outcome
    own = _own_prs(item, rec) if rec.get("reason") == OPEN_PR_REASON else False
    if own is COULD_NOT_READ:
        retry.failed(item, "its own PR could not be read")
        return "its own PR could not be read: left waiting, retried by the check pass"
    if rec.get("reason") == POST_MERGE_REASON or own:
        outcome = _post_merge(item, rec)
        log(f"waiting: {item.repo}#{item.number} its PR closed: {outcome}")
        return outcome
    upstream = extensions.on_upstream_wait_met(item, rec)
    if upstream is not None:
        return upstream
    if rec.get("reason") in (CLOSER_PENDING_REASON, UPSTREAM_WAIT_REASON, DISPATCH_WAIT_REASON):
        # The closer found no defect and only waited on this (or on a dev run the fleet dispatched for it): its
        # conditions are met, so the closer runs again, unless code can settle it on what the closer already checked.
        from consumer import close_by_code  # lazy: it imports this module
        from consumer.closure import recheck_closure  # lazy: closure imports this module

        # A wait on nothing but its re-check time ran out; any other met a condition.
        timed = rec.get("recheck_at") and not rec.get("targets") and not rec.get("checks")
        trigger = run_item.TIMED_RECHECK if timed else run_item.MET_WAIT
        outcome = _next_step(item, rec, lambda: close_by_code.attempt(item, rec)
                             or recheck_closure(item.repo, item.number, trigger=trigger))
        log(f"waiting: {item.repo}#{item.number} closer wait met, closure re-run: {outcome}")
        return f"closure re-run: {outcome}"
    ok = transition(item, STATE_READY)
    if ok:
        _clear(item, met=True)
    log(f"waiting: {item.repo}#{item.number} conditions met, released to ready (ok: {ok})")
    return "released to ready" if ok else "release FAILED"


def _only_closer_wait(rec: dict) -> bool:
    """True for an epic's record that names no item at all, only what its closer waits on: checks, or nothing once
    _next_step() has dropped them (a step that was cut off). The epic completion check has no milestone to judge
    there and leaves it untouched, so recheck() treats it as an issue's closer wait. Not a record whose closer's
    run without a verdict epic.py counted (an `input` with no `resume`): the completion check owes that run. Nor a
    timed wait with no checks: the completion check runs that closer, counted, once it is due."""
    from consumer import no_verdict  # lazy: no_verdict imports this module's callers

    if rec.get("targets") or rec.get("reason") not in _CLOSER_REASONS:
        return False
    if rec.get("recheck_at") and not rec.get("checks"):
        return False
    entry, _ = no_verdict.entry_of(rec, "closer")
    return not entry.get("input") or bool(entry.get("resume"))


def _retarget_unrunnable(item: Item, rec: dict, pending: list[Check]) -> str:
    """A pending `workflow_succeeded` condition whose workflow will not run for its sha (recorded before the fleet
    checked, e.g. a workflow_dispatch-only verify run): it is moved to a run the fleet dispatched
    on dev, or, when it can never run, the item goes to needs-human with why and its wait is dropped. "" when nothing
    changed."""
    checks = list(rec.get("checks") or [])
    new_checks, moved, refused = _runnable_checks([c for c in checks if c in pending])
    if refused:
        _refuse(item, refused)
        _clear(item)
        return f"needs-human: {refused}"
    if not moved:
        return ""
    swap = dict(zip([c for c in checks if c in pending], new_checks))
    reason = rec.get("reason", "")
    if reason == CLOSER_PENDING_REASON:
        reason = DISPATCH_WAIT_REASON
    comment_id, _ = find_record(item)
    extras = {**_extras(rec), "checks": [swap.get(c, c) for c in checks]}
    if not _write_record(item, comment_id, list(rec.get("targets") or []), reason, **extras):
        # The run is dispatched: with the old check left there, the next pass would dispatch it again.
        _keep_restore(item, rec.get("targets") or [], reason, extras)
    shown = ", ".join(_check_condition(c) for c in new_checks if c not in checks)
    log(f"waiting: {item.repo}#{item.number} waited on a run that would never start; now waits on {shown}")
    return f"dispatched, now waiting on {shown}"


def _own_prs(item: Item, rec: dict):
    """True when every target of `rec` is a PR in the item's repo that references the item (its own implementing PR),
    so the wait's next step is the post-merge step, not `ready`: re-implementing merged work. Records written before
    open_pr_dependency used POST_MERGE_REASON for these for these. COULD_NOT_READ when a PR could not be read: it is
    never taken for "not its own PR", which would release the item to `ready`."""
    from consumer.open_pr_dependency import pr_references_issue  # lazy: it imports this module

    targets = rec.get("targets") or []
    if not targets:
        return False
    for repo, number in targets:
        if repo.lower() != item.repo.lower():
            return False
        pr = _read("own_prs", repo, number, ["pr", "view", str(number), "--repo", repo, "--json", "body,headRefName"],
                   json_answer)
        if pr is COULD_NOT_READ:
            return COULD_NOT_READ
        if not isinstance(pr, dict) or not pr_references_issue(pr, item.number, item.repo):
            return False
    return True


def _next_step(item: Item, rec: dict, step, charge_unchanged: bool = False) -> str:
    """The item's wait is met and its next step, `step()`, runs now under the issue's closure lease, so it never runs
    twice at once. The item stays `waiting` meanwhile: the met checks and events are dropped first (so the check pass
    stops re-running it, and a wait the step records starts clean) and its item conditions stay. A step that never
    ran (a draining poller) gets them back, merged into the record as it is now, so the startup re-check finds what
    it waited on and runs it again: with them dropped, an item that waited only on checks was left `waiting` on
    nothing and the startup re-check refused it to needs-human. When the record cannot be read then, they are merged
    into what was last written since the step's start, never over it with the record from before the step. Once the
    step has moved the item on (closed, or another state) its wait is cleared. With `charge_unchanged`, a step that
    left the wait as it was is charged to the recheck budget (_charge_unchanged())."""
    from consumer import lease

    with lease.hold(lease.closure_lease(item.repo, item.number)) as held:
        if not held:
            return "its next step is already running"
        dropped = bool(rec.get("checks") or rec.get("events") or rec.get("recheck_at"))
        waits = ("checks", "events", "unknown", "recheck_at")
        key = (item.repo.lower(), item.number)
        _step_writes[key] = None
        try:
            if dropped:
                extras = {k: v for k, v in _extras(rec).items() if k not in waits}
                comment_id = find_record(item)[0]
                if not _write_record(item, comment_id, list(rec.get("targets") or []), rec.get("reason", ""),
                                     **extras):
                    # Run with the met checks left there, the step would run again on every pass.
                    retry.failed(item, "its met wait could not be dropped")
                    return "its met wait could not be dropped: retried by the check pass"
            try:
                outcome = step()
            except pool.AgentDeferred:  # a draining poller: the item is still `waiting`, the startup re-check runs it
                pool.clear_deferred()
                if dropped:  # put back what it waited on; every other field stays as the step left it
                    latest, now = find_record(item)
                    if latest is COULD_NOT_READ:  # the last write since the start; none: the record is as before the step
                        latest, now = _step_writes[key] or (comment_id, rec)
                    elif latest is None:
                        now = rec
                    extras = {**_extras(now), **{k: v for k, v in _extras(rec).items() if k in waits}}
                    if not _write_record(item, latest, list(now.get("targets") or []), now.get("reason", ""), **extras):
                        _keep_restore(item, now.get("targets") or [], now.get("reason", ""), extras)
                return "deferred (the poller is draining), runs again at the startup re-check"
        finally:
            _step_writes.pop(key, None)
    view = current_issue_view(item.repo, item.number)
    if view is not None and (view[0] or STATE_WAITING not in view[1]):
        _clear(item, met=True)
    elif view is not None and charge_unchanged:
        return _charge_unchanged(item, rec, outcome)
    return outcome


def _charge_unchanged(item: Item, rec: dict, outcome: str) -> str:
    """A post-merge step that left the item's wait as it was runs again on the next check pass, so it is charged to
    the recheck budget (consumer/budget.py); a spent budget routes the item and ends the loop."""
    from consumer import budget  # lazy: budget reads and writes this record

    now = find_record(item)[1]
    if unknown(now) or not now:
        return outcome
    if (now.get("reason") != rec.get("reason") or sorted(now.get("targets") or []) != sorted(rec.get("targets") or [])
            or any(now.get(k) for k in ("checks", "events", "recheck_at"))):
        return outcome
    if not budget.charge(item, "closer", "post-merge step changed nothing"):
        retry.failed(item, "its post-merge step, which changed nothing, could not be charged")
        return outcome
    allowed = budget.allow(item.repo, item.number, "closer")
    pool.on_agent_start(None)  # only asked whether it is spent: nothing is dispatched here
    if allowed is not False:
        return outcome
    view = current_issue_view(item.repo, item.number)
    if view is not None and STATE_WAITING not in view[1]:
        _clear(item)  # not met: that would count as progress and reset the budget
    return f"{outcome}; retries spent: the post-merge step changed nothing"


def wait_for_merge(item: Item, pr_number: int) -> bool:
    """The implementer opened PR #`pr_number` for the issue: the issue waits on it, and the post-merge step runs
    when it merges (_post_merge()). A wait that cannot be written is kept for the retry path."""
    return wait_or_keep(item, [pr_number], POST_MERGE_REASON)


def awaits_merge(repo: str, issue_number: int, pr_number: int):
    """True when the issue is `waiting` on PR #`pr_number` for its post-merge step. The merge event then leaves
    that step to the waiting re-check (poll.handle_message()), so it never runs twice. COULD_NOT_READ when the issue's
    labels could not be read (gh failed, or no token for the repo): not "does not wait", which would run the post-merge
    step a second time beside the waiting re-check."""
    try:
        labels = current_issue_labels(repo, issue_number)
    except RuntimeError:  # no token for the repo
        return COULD_NOT_READ
    if labels is None:
        return COULD_NOT_READ
    if STATE_WAITING not in labels:
        return False
    rec = as_unknown(find_record(Item(repo, issue_number))[1]) or {}
    return rec.get("reason") == POST_MERGE_REASON and any(
        t[0].lower() == repo.lower() and t[1] == pr_number for t in rec.get("targets") or [])


def _is_staleness_item(item: Item):
    """True when `item` is classified by an extension as its repo's core-upgrade (staleness) issue. COULD_NOT_READ when
    its title could not be read: never "not a staleness item", which sends the item to needs-human instead of ready."""
    try:
        view = _gh_json(item.repo, ["issue", "view", str(item.number), "--repo", item.repo, "--json", "title"])
        if view is None:
            return COULD_NOT_READ
        return isinstance(view, dict) and extensions.classify_issue(
            item.repo, view.get("title") or "") == extensions.KIND_CORE_UPGRADE
    except Exception as e:  # noqa: BLE001
        log(f"waiting: {item.repo}#{item.number} staleness check failed: {e!r}")
        return COULD_NOT_READ


def _post_merge(item: Item, rec: dict) -> str:
    """The PRs the issue waited on have closed. The newest merged one gets the post-merge step (poll.run_post_merge:
    live verification, otherwise the closer); none merged is a step the fleet cannot take, so the issue goes to
    `needs-human`."""
    from consumer import poll  # lazy: poll imports this module

    prs = []
    for repo, n in rec.get("targets") or []:
        if repo.lower() != item.repo.lower():
            continue
        # Every target is read as an issue: a post-merge wait can include issue targets (conditions already met),
        # which have no pull request and never stop the step. Only a pull request is a PR to run it for.
        target = _gh_json(item.repo, ["api", f"repos/{item.repo}/issues/{n}"])
        pr = target
        if isinstance(target, dict) and target.get("pull_request") is not None:
            pr = _gh_json(item.repo, ["api", f"repos/{item.repo}/pulls/{n}"])  # the full PR (head, base, body)
        elif isinstance(target, dict):
            continue
        if not isinstance(pr, dict):
            if retry.failed(item, f"{item.repo}#{n}, a target it waited on, could not be read").spent:
                return f"retries spent: {item.repo}#{n} could not be read, so the item goes to a fleet gap wait"
            return f"{item.repo}#{n} could not be read: retried by the check pass"
        prs.append(pr)
    merged = []
    for pr in sorted((pr for pr in prs if pr.get("merged_at")), key=lambda pr: pr["merged_at"]):
        handled = intake.may_work_pr(item.repo, pr.get("number"), pr.get("user"), pr.get("labels"))
        if handled is COULD_NOT_READ:
            retry.failed(item, "whether the fleet handles its merged PR could not be read")
            return "its merged PR could not be read: retried by the check pass"
        if handled:
            merged.append(pr)
    if merged:
        return _next_step(item, rec, lambda: poll.run_post_merge(
            item.repo, merged[-1], context="waiting re-check", issue=item.number), charge_unchanged=True)
    if any(pr.get("merged_at") for pr in prs):
        # Only pull requests the fleet does not handle merged: nothing is verified or closed on their word, and the
        # issue's own work is its next step.
        ok = transition(item, STATE_READY)
        if ok:
            _clear(item, met=True)
        return "merged by a PR the fleet does not handle, released to ready" if ok else "release FAILED"
    stale = _is_staleness_item(item) if prs else False
    if stale is COULD_NOT_READ:  # neither branch: the check pass reads it again
        retry.failed(item, "its title could not be read")
        return "its title could not be read: left waiting, retried by the check pass"
    if stale:
        # A core-staleness issue whose upgrade PRs closed unmerged (superseded by a newer release, or closed for any
        # other reason) has the upgrade as its next step again: it is released, not sent to needs-human.
        ok = transition(item, STATE_READY)
        if ok:
            _clear(item, met=True)
        return "its upgrade PRs closed unmerged, released to ready" if ok else "release FAILED"
    names = ", ".join(_fmt(t) for t in rec.get("targets") or [])
    if _fail_or_retry(item, "PR_CLOSED", f"its PR closed without merging ({names})",
                      f"The issue waited on {names} for its post-merge step, and it closed without merging."):
        _clear(item)
    return "its PR closed without merging: needs-human"


_rechecking: set[tuple[str, int]] = set()  # waiters queued or running in this process
_rechecking_lock = threading.Lock()


def recheck_waiters(target_repo: str, target_number: int) -> list[str]:
    """A target changed: re-check every open `waiting` issue or PR, in any enabled repo, whose record
    names it. Each waiter is its own pool task, so the caller (an event handler, transition()) never waits on
    a waiter's agent work and the waiters run at once (sequential waiters would queue behind one another's
    rebaser runs). Returns one line per waiter; never raises."""
    target = (target_repo.lower(), target_number)
    outcomes = []
    try:
        for repo in sorted(load_enabled_repos()):
            waiters = [Item(repo, n) for n, conditions in _open_waiting(repo) + _open_escalated(repo)
                       if any((t[0].lower(), t[1]) == target for t in conditions)]
            waiters += [Item(repo, n, "pr") for n, conditions, _ in _open_waiting_prs(repo)
                        if any((t[0].lower(), t[1]) == target for t in conditions)]
            for item in waiters:
                key = (item.repo.lower(), item.number)
                with _rechecking_lock:
                    if key in _rechecking:
                        outcomes.append(f"{repo}#{item.number}: already being re-checked")
                        continue
                    _rechecking.add(key)
                outcomes.append(f"{repo}#{item.number}: queued")
                pool.submit_background(_recheck_one, item, f"{target_repo}#{target_number}")
    except Exception as e:  # noqa: BLE001 -- a re-check must never fail the writer that triggered it
        log(f"waiting: recheck of waiters on {target_repo}#{target_number} failed: {e!r}")
    return outcomes


def _recheck_one(item: Item, changed: str) -> None:
    """One waiter's re-check, as its own task. Never raises."""
    try:
        outcome = recheck(item)
    except Exception as e:  # noqa: BLE001
        outcome = f"failed: {e!r}"
    finally:
        with _rechecking_lock:
            _rechecking.discard((item.repo.lower(), item.number))
    log(f"waiting: {item.repo}#{item.number} re-checked ({changed} changed): {outcome}")


def prs_waiting_on_check_suite(repo: str, head_sha: str) -> list[tuple[int, bool]]:
    """(number, on the event) of the open PRs in `repo` at `head_sha` that a completed check suite there can release:
    True for a record that waits on event(check_suite, head_sha), False for a `waiting` PR the CodeQL gate could not
    judge, which waits on a timer (wait_for_code_scanning_retry()) and is released only if the gate now can."""
    sha = (head_sha or "").lower()
    if not sha:
        return []
    found = []
    for number, labels, rec in _open_prs_at_head(repo, sha):
        if (EVENT_CHECK_SUITE, sha) in [(t, m.lower()) for t, m in rec.get("events", [])]:
            found.append((number, True))
        elif STATE_WAITING in labels and _is_code_scanning_wait(rec):
            found.append((number, False))
    return found


def recheck_check_suite(repo: str, head_sha: str, context: str = "check_suite") -> list[str]:
    """A check suite for `head_sha` completed: re-dispatch every PR waiting on exactly that sha
    (a payload for any other sha re-dispatches nothing). A code-scanning wait is re-dispatched only once all it waits
    on is met, the CodeQL gate able to judge the head included; a look that finds it is not counts no failed read.
    Never raises."""
    outcomes = []
    try:
        for number, on_event in prs_waiting_on_check_suite(repo, head_sha):
            item = Item(repo, number, "pr")
            release, message = (context, "") if on_event else _pr_wait(item, count=False, early=True)
            outcomes.append(f"{repo}#{number}: {message if release is None else _release_pr(item, context)}")
    except Exception as e:  # noqa: BLE001
        log(f"waiting: check_suite re-check of {repo} at {head_sha} failed: {e!r}")
    return outcomes


def waiting_with_checks(repo: str) -> list[Item]:
    """The open `waiting` issues and PRs of `repo` whose record carries a `check` condition, or whose only
    conditions are check_suite events whose suites have all completed (a missed or failed release). Reads only
    items labelled `waiting`."""
    found = []
    for kind, sub in (("issue", "issue"), ("pr", "pr")):
        rows = _listing("waiting_with_checks", repo, [sub, "list", "--repo", repo, "--state", "open", "--label",
                                                      STATE_WAITING, "--limit", "200", "--json",
                                                      "number,author,labels" if kind == "pr" else "number"])
        if kind == "pr":
            rows = _intake_pr_rows(repo, rows)
        for row in with_comments(repo, rows):
            rec = record_from_comments(row.get("comments")) or {}
            if rec.get("checks") or rec.get("core_wait") or rec.get("recheck_at") or rec.get("targets"):
                # no event is guaranteed to release these (a lost event, a failed re-check): this pass does
                found.append(Item(repo, int(row["number"]), kind))
            elif kind == "pr" and _only_completed_suite_events(repo, rec):
                found.append(Item(repo, int(row["number"]), kind))
    return found


def _only_completed_suite_events(repo: str, rec: dict) -> bool:
    """True when the record's only conditions are event(check_suite, <sha>) and every such sha's suites completed:
    no event is still to come, so nothing else would release the PR."""
    events = rec.get("events") or []
    if not events or rec.get("targets") or rec.get("checks"):
        return False
    return all(t == EVENT_CHECK_SUITE and bool(m) and not _suite_pending(repo, str(m).lower()) for t, m in events)


def _pass_recheck(item: Item) -> str | None:
    """recheck() for check_pass(): None when it raised. The pass runs on the long-lived timer thread, and no message
    redelivers a deferred item (the next pass retries it), so its deferral is cleared here: left set,
    poll._stateless_head() took every later PR on this thread for a deferred one."""
    try:
        return recheck(item)
    except Exception as e:  # noqa: BLE001 -- still waiting: retried on the next pass, never dropped
        log(f"waiting: re-check of {item.repo}#{item.number} raised, retried next pass: {e!r}")
        return None
    finally:
        pool.clear_deferred()


def check_pass() -> list[str]:
    """The one bounded check pass (run from the poller's 15-minute timer): re-checks only the open
    `waiting` items with a `check` condition, in enabled repos. A met item is released through
    recheck() (and so transition()); an errored or unreadable check keeps it waiting. It also posts the checklist
    a `needs-human` owner action is missing (owner_only.post_missing_checklists()). Never raises."""
    outcomes = []
    try:
        repos = sorted(load_enabled_repos())
    except Exception as e:  # noqa: BLE001
        log(f"waiting: check pass could not read the enabled repos: {e!r}")
        return outcomes
    for repo in repos:
        try:
            seen = set()
            extensions.check_pass_repo(repo)
            retry.revisit(repo)
            retry.flush_repo(repo)  # first: nothing below judges a record that still lacks a write
            for item in waiting_with_checks(repo):
                seen.add((item.number, item.kind))
                if (entry := retry.get(item)) is not None and entry.spent:
                    continue  # past its cap: not run again until its gap closes
                outcomes.append(f"{repo}#{item.number}: {_pass_recheck(item) or 're-check failed, retried next pass'}")
            for n, _ in _open_escalated(repo):
                outcome = _release_escalated(Item(repo, n))
                if outcome.startswith("released"):
                    outcomes.append(f"{repo}#{n}: {outcome}")
            for item, entry in retry.pending(repo):  # the retry path: also the items no listing returns
                if entry.spent or (item.number, item.kind) in seen or (entry.writes and not entry.step):
                    continue  # past its cap, already checked, or holding only writes (flush_repo)
                if entry.stateless and not entry.intake:
                    _retry_stateless(item)
                    continue
                outcome = _pass_recheck(item)
                if outcome is not None:
                    outcomes.append(f"{repo}#{item.number}: {outcome}")
        except Exception as e:  # noqa: BLE001
            log(f"waiting: check pass of {repo} failed: {e!r}")
    try:
        from consumer import owner_only  # lazy: owner_only imports this module

        outcomes.extend(owner_only.post_missing_checklists(repos))
    except Exception as e:  # noqa: BLE001
        log(f"waiting: owner-action checklist scan failed: {e!r}")
    try:
        from consumer import stall  # lazy: stall imports this module

        outcomes.extend(stall.escalate_stalled(repos))
    except Exception as e:  # noqa: BLE001
        log(f"waiting: stall scan failed: {e!r}")
    return outcomes


def _has_next_step(rec: dict, item: Item | None = None) -> bool:
    """The record names a step that runs once its wait is met, with or without conditions left: the closer (a met
    closer, upstream or dispatch wait), the post-merge step (an issue waiting on its own PR; given `item`, an open-PR
    wait whose targets are all the item's own PRs counts too), the live verifier (a deploy wait), or the triage a
    stateless issue is still owed after its retry gap."""
    from consumer import deploy_gate  # lazy: deploy_gate imports closure, which imports this module

    reason = rec.get("reason")
    if reason == OPEN_PR_REASON and item is not None and rec.get("targets"):
        own = _own_prs(item, rec)
        if own is COULD_NOT_READ:  # not "no next step": the caller's work is left for redelivery
            pool.defer(f"{item.repo}#{item.number}: its own PR could not be read", pool.RecordUnread)
        return own
    return reason in (CLOSER_PENDING_REASON, UPSTREAM_WAIT_REASON, DISPATCH_WAIT_REASON, POST_MERGE_REASON,
                      STATELESS_RETRY_REASON, OPENED_RETRY_REASON) \
        or deploy_gate.parse_wait_reason(reason) is not None


def _revalidate(item: Item) -> str:
    """Startup: a `waiting` item with no record, no condition that can resolve, or an invalid check is refused
    (_refuse: `needs-human` with the reason); otherwise it is re-checked once. A record with no conditions left is
    still re-checked when nothing can be pending: a PR (the pipeline decides afresh) or an issue whose record names
    its next step. Its conditions were met and dropped by a step that was then cut off (a crash mid-step), or
    cleared by a release that lost a race with the lease holder; refusing it parked a finished wait at needs-human."""
    if retry.holds_wait(item):
        return f"{item.repo}#{item.number}: {_WAIT_KEPT}"
    _, found = find_record(item)
    if unknown(found):  # not "no record": never refused
        return f"{item.repo}#{item.number}: {_retry_unread(item)}"
    rec = found or {}
    empty = not (rec.get("targets") or rec.get("events") or rec.get("checks") or rec.get("recheck_at")
                 or (rec.get("stall") or {}).get("timed_exhausted"))
    problem = "it has no fleet record with a condition that can resolve" if empty else None
    dropped = empty and found is not None and (item.kind == "pr" or _has_next_step(rec))
    if dropped:
        problem = None  # met and dropped, not missing: re-checked below
    try:
        _validate_checks(rec.get("checks") or [])
    except _Invalid as e:
        problem = problem or str(e)
    if problem or dropped:
        from consumer.transition import _labels_of  # lazy: transition imports this module's callers

        labels = _labels_of(item)
        if labels is not None and STATE_WAITING not in labels:  # the listing is stale: released since
            return f"{item.repo}#{item.number}: no longer waiting"
    try:
        if problem:
            _refuse(item, problem)
            return f"{item.repo}#{item.number}: refused ({problem})"
        return f"{item.repo}#{item.number}: {recheck(item)}"
    except pool.UsageLimited:  # one item's agent is paused: the others, some needing none, are still re-checked
        pool.clear_deferred()
        return f"{item.repo}#{item.number}: deferred (usage limit)"
    except pool.AgentDeferred as e:  # this item only (its failure could not be recorded): the others are re-checked
        pool.clear_deferred()
        return f"{item.repo}#{item.number}: deferred ({e})"


def recheck_all_waiting() -> list[str]:
    """Poller startup: re-validate, then re-check, every open `waiting` issue in an enabled repo."""
    return [_revalidate(Item(repo, n)) for repo in sorted(load_enabled_repos()) for n, _ in _open_waiting(repo)]


_DEPTH_REFUSAL_RE = re.compile(r"dependency chain through ([\w.-]+/[\w.-]+#\d+) would exceed max_[a-z_]*chain")


def retry_depth_refusals() -> list[str]:
    """Poller startup: an open `needs-human` issue whose recorded failure is the retired chain-depth refusal
    ("the dependency chain through <repo>#N would exceed max_[a-z_]*chain") has that wait recorded now:
    depth is never a fault. Cycles are still refused by wait_on(). The stale failure is
    cleared first, so a refusal that happens again is a new, current one. Returns one line per retried item."""
    out: list[str] = []
    for repo in sorted(load_enabled_repos()):
        rows = _listing("retry_depth_refusals", repo, ["issue", "list", "--repo", repo, "--state", "open", "--label",
                                                       STATE_NEEDS_HUMAN, "--limit", "200", "--json",
                                                       "number,labels"])
        for row in with_comments(repo, _intake_rows(repo, rows)):
            rec = record_from_comments(row.get("comments"))
            failure = (rec or {}).get("failure") or {}
            m = _DEPTH_REFUSAL_RE.search(f"{failure.get('cause', '')} {failure.get('detail', '')}")
            if not m:
                continue
            item = Item(repo, int(row["number"]))
            if not update_record(item, failure=None):
                out.append(f"{repo}#{item.number}: not recorded")  # the failure stays: the next startup retries
                continue
            ok = wait_on(item, [m.group(1)], (rec or {}).get("reason", ""))
            if ok is UNWRITTEN:  # the failure that gets it retried is put back
                keep_record(item, expect={"failure": None}, failure=failure)
            out.append(f"{repo}#{item.number}: {'waiting on ' + m.group(1) if ok else 'not recorded'}")
    return out


def recheck_all_waiting_prs() -> list[str]:
    """Poller startup: re-validate, then re-check, every open `waiting` PR (a check suite that completed
    while the poller was down cannot strand it)."""
    return [_revalidate(Item(repo, n, "pr")) for repo in sorted(load_enabled_repos())
            for n, _, _ in _open_waiting_prs(repo)]


# ------------------------------------------------------------------ legacy `depends-on:` labels on a new issue

def legacy_targets(carrier_repo: str, labels) -> list[tuple[str, Target]]:
    """(label, target) for each retired `depends-on:` label among `labels`."""
    out = []
    for label in labels or []:
        if _LEGACY_LABEL_RE.match(label or ""):
            target = resolve_target(carrier_repo, label[len("depends-on:"):])
            if target is not None:
                out.append((label, target))
    return out


def migrate_issue(repo: str, number: int, labels) -> bool:
    """Converts one issue's `depends-on:` labels to record conditions and removes them. An issue
    at ready or with no state label goes to waiting (ready if all met); one carrying any other
    state label keeps it. Returns True if it converted something."""
    found = legacy_targets(repo, labels)
    if not found or not intake.require(repo, number, labels):
        return False
    states = set(labels) & RECOGNISED_STATE_LABELS
    item = Item(repo, number)
    refusals: list[str] = []

    def refused(problem: str) -> None:
        refusals.append(problem)
        _refuse(item, problem)

    if not wait_on(item, [t for _, t in found], "migrated from depends-on labels",
                   keep_state=bool(states - {STATE_READY, STATE_WAITING}), on_refusal=refused) and not refusals:
        pool.defer("depends-on labels not migrated: the wait was not recorded")  # the labels are all that names it
    retire_labels(item, [label for label, _ in found])
    return True
