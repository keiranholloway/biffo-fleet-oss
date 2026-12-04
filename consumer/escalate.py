"""The ways an item leaves the fleet's automatic flow: both end at `needs-human`, and a person clears it.

* `decide()` -- a DECISION: the owner must choose (a choice that is the owner's by policy). The decider's
  question, 2-4 options and a recommendation are posted (decision.post_decision_proposal()); with no usable
  proposal the caller's diagnosis comment is posted instead.
* `fail()` -- the fleet could not take the step and has nothing concrete to wait on (routes.apply_route() has
  already tried the named condition, a capability gap and a running check suite: consumer/precondition.py). It is
  written as a DECISION with a question and options (the decider's, else format_failure_comment()). Its failure (agent, outcome, one normalised
  line of cause) is kept in the item's fleet record and posted once; the same failure again re-labels silently.
  `fail_on_fault()` is the same for an environment fault the fleet's own code detected: the fault is the cause.
  The fleet files no work for either.

Only a fleet-detected environment fault (a `Fault`) is a CAPABILITY. Its identity is the fault kind plus the
fault's own detail, normalised (never a verdict token or an agent's verdict text).
"""
from __future__ import annotations
from consumer.branding import PRODUCT_NAME

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from consumer import pool
from consumer.capability_gap import CAPABILITY_MARKER, FLEET_REPO, file_capability_gap
from consumer.credentials import env_for
from consumer.issue_state import STATE_NEEDS_HUMAN, STATE_READY
from consumer.transition import Item

GAP_TITLE_PREFIX = "CAPABILITY: "
# ADR-0020 Amendment 1, A1.3: the only options a failure with nothing to wait on may offer.
REDESIGN_OPTION = "Redesign"
CLOSE_OPTION = "Close"
_MAX_IDENTITY = 110

_HASH = re.compile(r"\b(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b", re.IGNORECASE)
_PATH = re.compile(r"(?<![\w])(?:~|\.{1,2})?(?:/[\w.@+=-]+)+/?|\b[\w.@+-]+(?:/[\w.@+=-]+)+")
_NUMBER = re.compile(r"\d+")


def transition(item: Item, state: str) -> bool:
    from consumer import transition as _transition  # looked up per call: the one label writer

    return _transition.transition(item, state)


def log(msg: str) -> None:
    print(msg, flush=True)


def _run(args: list[str], env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, env=env, capture_output=True, text=True, timeout=120)


# ------------------------------------------------------------------ gap identity

def first_line(text: str | None) -> str:
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip()
    return ""


@dataclass(frozen=True)
class Fault:
    """An environment fault the fleet's own code detected. `kind` is one of the FAULT_* kinds,
    `detail` the full fault text, `key` what identifies it (normalised into the gap identity),
    `done_when` the failed check stated observably."""
    kind: str
    detail: str
    key: str
    done_when: str
    keep_paths: bool = False


FAULT_EXCEPTION = "exception"
FAULT_PUSH_TIMEOUT = "push timeout"
FAULT_MISSING_FILE = "missing file"
FAULT_HOST_RESOURCE = "host resource"
FAULT_MISSING_ABILITY = "missing ability"  # an agent named an ability no agent of its lane has: consumer/abilities.py


def exception_fault(exc: BaseException) -> Fault:
    """The work raised (the path 2 ERROR route: a failed clone, a full disk...)."""
    from consumer.credentials import MissingFileError

    if isinstance(exc, MissingFileError):
        return missing_file_fault(exc.path, str(exc))
    text = str(exc).strip()
    key = f"{type(exc).__name__}: {(text.splitlines() or [''])[0]}"
    detail = f"{type(exc).__name__}: {text}" if text else type(exc).__name__
    return Fault(FAULT_EXCEPTION, detail, key,
                 f"The work that raised `{key}` runs again without raising it")


def push_timeout_fault(detail: str, repo: str = "") -> Fault:
    return Fault(FAULT_PUSH_TIMEOUT, detail, f"git push timed out for {repo}".strip(),
                 f"A push to {repo or 'the repo'} completes within the push timeout")


def missing_file_fault(path, detail: str = "") -> Fault:
    return Fault(FAULT_MISSING_FILE, detail or f"{path} is missing or unreadable", str(path),
                 f"`{path}` exists and is readable", keep_paths=True)


def host_resource_fault(detail: str) -> Fault:
    return Fault(FAULT_HOST_RESOURCE, detail, "/tmp space or inodes above the headroom threshold",
                 "`/tmp` space and inode usage are both at or below the headroom threshold", keep_paths=True)


def _normalise(text: str, keep_paths: bool) -> str:
    line = _HASH.sub("", first_line(text))
    if not keep_paths:
        line = _PATH.sub("", line)
    line = _NUMBER.sub("", line) if not keep_paths else line
    return re.sub(r"\s+", " ", line).strip(" :-")


def gap_identity(fault: Fault) -> str:
    """`<fault kind>: <the fault's own detail, normalised>`. Never a verdict token."""
    return f"{fault.kind}: {_normalise(fault.key, fault.keep_paths)}"[:_MAX_IDENTITY].rstrip()


def gap_title(identity: str) -> str:
    return f"{GAP_TITLE_PREFIX}{identity}"


_MAX_DETAIL = 6000


def _gap_body(identity: str, fault: Fault) -> str:
    detail = fault.detail.strip()[:_MAX_DETAIL] or "(no fault detail)"
    return (
        f"{CAPABILITY_MARKER}\n\n"
        f"The fleet detected an environment fault ({fault.kind}) that stops its work. This is a gap in the "
        "fleet, not a choice for the owner; items hitting it wait on this issue and are released when it closes.\n\n"
        f"Gap identity: `{identity}`\n\n"
        f"### Fault\n```\n{detail}\n```\n\n"
        f"### Done-when\n- [ ] {fault.done_when}"
    )


# ------------------------------------------------------------------ reading items

def _view(item: Item, fields: str) -> dict:
    sub = "pr" if item.kind == "pr" else "issue"
    try:
        result = _run(["gh", sub, "view", str(item.number), "--repo", item.repo, "--json", fields],
                      env=env_for(item.repo))
        data = json.loads(result.stdout) if result.returncode == 0 else {}
    except Exception:  # noqa: BLE001
        return {}
    return data if isinstance(data, dict) else {}


def item_context(item: Item) -> str:
    data = _view(item, "title,body")
    if not data:
        return f"{item.repo}#{item.number}"
    return f"Title: {data.get('title') or ''}\n\n{data.get('body') or ''}"


def _default_branch(repo: str) -> str | None:
    try:
        result = _run(["gh", "repo", "view", repo, "--json", "defaultBranchRef", "--jq", ".defaultBranchRef.name"],
                      env=env_for(repo))
    except Exception:  # noqa: BLE001
        return None
    return (result.stdout.strip() or None) if result.returncode == 0 else None


def post_issue_comment(repo: str, number: int, body: str) -> bool:
    try:
        return _run(["gh", "issue", "comment", str(number), "--repo", repo, "--body", body],
                    env=env_for(repo)).returncode == 0
    except Exception:  # noqa: BLE001
        return False


# ------------------------------------------------------------------ DECISION

class DecideResult:
    """Truthy when the item reached needs-human; `proposed` is decision.post_decision_proposal()'s
    outcome string when the decider's proposal was posted, else None (the diagnosis was posted)."""

    def __init__(self, ok: bool, proposed: str | None = None):
        self.ok, self.proposed = bool(ok), proposed

    def __bool__(self) -> bool:
        return self.ok

    def describe(self) -> str:
        return self.proposed or ("labelled needs-human" if self.ok else "label FAILED")

def decide(item: Item, *, context: str | None = None, reserved: str, fallback_comment: str,
           agent: str | None = None, outcome: str | None = None, workdir: Path | None = None,
           post_comment=None, detail: str = "", propose: bool = True) -> DecideResult:
    """Park `item` at `needs-human` as a DECISION. Posts the decider's proposal (question, options,
    recommendation) built from `reserved` (what has to be decided); with no usable proposal posts
    `fallback_comment` (the diagnosis) instead. The label is written through the routing table
    when `agent`/`outcome` name a route, else directly. `post_comment(repo, n, body)` defaults to
    an issue comment. `detail` (e.g. a pre-push hook's output) is appended to the proposal comment.
    `propose=False` is for a question whose options are fixed: no decider runs, `fallback_comment` is the
    question, and nothing is labelled unless it was posted."""
    from consumer.decision import post_decision_proposal

    post = post_comment or post_issue_comment
    repo, number = item.repo, item.number
    proposed = None
    try:
        branch = _default_branch(repo) if propose and workdir is None else None
        if propose and (workdir is not None or branch is not None):
            proposed = post_decision_proposal(
                repo, number, context or item_context(item), reserved,
                workdir=workdir, default_branch=branch, kind=item.kind, detail=detail,
            )
    except pool.UsageLimited:
        raise  # the decider never ran: nothing is posted or labelled
    except Exception as e:  # noqa: BLE001 -- no proposal falls back to the diagnosis
        log(f"escalate: decider failed for {repo}#{number}: {e!r}")
    if proposed is not None:
        if agent and outcome:
            from consumer.routes import finish_route

            finish_route(agent, outcome, repo, number)
        return DecideResult("label FAILED" not in proposed, proposed)
    if post(repo, number, fallback_comment) is False and not propose:
        return DecideResult(False)  # a `needs-human` item without its question is no decision
    if agent and outcome:
        from consumer.routes import apply_route

        return DecideResult(apply_route(agent, outcome, repo, number, human="DECISION", item_kind=item.kind))
    return DecideResult(transition(item, STATE_NEEDS_HUMAN))


# ------------------------------------------------------------------ CAPABILITY

def fail_on_fault(item: Item, agent: str, outcome: str, fault: Fault) -> bool:
    """A fault the fleet detected on `item`: fail() with the fault as its cause. Returns fail()'s result."""
    return fail(item, agent, outcome, gap_identity(fault), fault.detail)


def file_fault_gap(fault: Fault, instance: str | None = None) -> int | None:
    """File (or find) the gap issue for a fault that has no waiting item (e.g. a host-resource
    deferral, where the message is left for redelivery): an operator alert, not item work. Returns the gap number, or None. Never raises."""
    try:
        identity = gap_identity(fault)
        created: list[int] = []
        gap = file_capability_gap(gap_title(identity), _gap_body(identity, fault), instance=instance,
                                  prediction="is deferred until this closes", filed=created)
        if gap is not None and created:
            transition(Item(FLEET_REPO, gap), STATE_READY)
        return gap
    except Exception as e:  # noqa: BLE001
        log(f"escalate: could not file gap for {fault.kind}: {e!r}")
        return None


# ------------------------------------------------------------------ FAILURE

_MAX_CAUSE = 200
_MAX_RECORD_DETAIL = 3000
_MAX_SHOWN_INLINE = 1500


def item_cause(cause: str, title: str | None) -> str:
    """`cause` naming the item by its title: a failure's cause is its identity, so a route's fixed sentence alone
    would read the same on unrelated items. A title is stable across one item's runs."""
    title = " ".join((title or "").split())[:100]
    return f"{cause}: {title}" if title else cause


def _entry_key(entry: dict | None) -> str | None:
    """A recorded failure as one string: `<agent> <outcome>: <cause>`."""
    if not entry or not entry.get("agent"):
        return None
    return f"{entry['agent']} {entry.get('outcome', '')}: {entry.get('cause', '')}".rstrip(": ")


def _post(item: Item, body: str) -> bool:
    if item.kind == "pr":
        from consumer.dispatch import post_comment

        return post_comment(item.repo, item.number, body)
    return post_issue_comment(item.repo, item.number, body)


def _now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


def failure_decision(key: str):
    """The DECISION a failure with no condition to wait on is written as: the question and the options the owner
    chooses from (decision.DecisionOptions). Used when the decider gives no proposal of its own."""
    from consumer.decision import DecisionOptions
    from consumer.decision_options import DecisionOption

    return DecisionOptions(
        f"{key}: the fleet cannot continue by itself. What should the approach be?",
        [
            DecisionOption(
                REDESIGN_OPTION,
                "Comment with a different approach (a narrower scope, another route, another owner for the work); "
                "the item goes back through triage with it, and triage decides whether it needs planning.",
                True),
            DecisionOption(
                CLOSE_OPTION,
                "Close the item as not possible: the work is not wanted, or is done another way. Every item "
                "waiting on it is re-checked at once.",
                False),
        ],
    )


def format_failure_comment(key: str, detail: str, proposal: str | None = None) -> str:
    """A failure nothing can wait on, written as a DECISION: a question and 2-4 options (the decider's `proposal`
    comment when it gave one, else failure_decision())."""
    from consumer.decision import format_decision_comment

    shown = detail.strip()[:_MAX_DETAIL]
    if len(shown) > _MAX_SHOWN_INLINE:
        shown = f"<details><summary>What failed</summary>\n\n{shown}\n\n</details>"
    ask = proposal or format_decision_comment(failure_decision(key))
    return (f"Needs a person: **{key}**\n\nThe fleet could not take this step, has no precondition it can wait "
            f"on, and has stopped.\n\n{ask}" + (f"\n\n{shown}" if shown else "")
            + f"\n\n(via {PRODUCT_NAME})")


def _decider_proposal(item: Item, key: str, detail: str) -> str | None:
    """The decider's comment (question, options, recommendation) for a failure, or None when it gave no proposal."""
    try:
        branch = _default_branch(item.repo)
        if branch is None:
            return None
        from consumer.decision import propose_decision

        return propose_decision(item.repo, item.number, item_context(item),
                                f"The fleet failed ({key}) and has no precondition it can wait on. {detail.strip()[:2000]}",
                                default_branch=branch, kind=item.kind)
    except pool.UsageLimited:
        raise
    except Exception as e:  # noqa: BLE001 -- no proposal falls back to the fixed options
        log(f"escalate: decider failed for {item.repo}#{item.number}: {e!r}")
        return None


def fail(item: Item, agent: str, outcome: str, cause: str, detail: str = "") -> bool:
    """The one writer for a step the fleet could not take: the item goes to `needs-human` and its failure
    (`agent`, `outcome`, `cause` normalised to one line) is recorded in its fleet record (`failure`) and posted
    once; the same failure again re-labels silently. True if the label was applied. Never raises, except
    pool.UsageLimited from its decider: then nothing is recorded, posted or labelled."""
    try:
        from consumer import waiting

        entry = {"agent": agent, "outcome": outcome, "cause": _normalise(cause, False)[:_MAX_CAUSE], "at": _now(),
                 "detail": waiting.sanitize_text(detail).strip()[:_MAX_RECORD_DETAIL]}
        key = _entry_key(entry)
        _, rec = waiting.find_record(item)
        repeat = _entry_key((rec or {}).get("failure")) == key
        proposal = None if repeat else _decider_proposal(item, key, detail)
        waiting.update_record(item, failure=entry)
        if not repeat:
            from consumer import precondition

            acted = precondition.take_recommended(item, proposal, agent, outcome)
            if acted:  # the recommended option is a fleet action: taken, not posted as a decision
                log(f"escalate: {item.repo}#{item.number} {key}: recommended option taken: {acted}")
                return True
        ok = transition(item, STATE_NEEDS_HUMAN)
        if repeat:
            log(f"escalate: {item.repo}#{item.number} needs-human again, same failure: {key}")
        else:
            _post(item, format_failure_comment(key, detail, proposal))
            log(f"escalate: {item.repo}#{item.number} needs-human: {key}")
        return ok
    except pool.UsageLimited:
        raise
    except Exception as e:  # noqa: BLE001 -- a failure path must not raise over its own bookkeeping
        log(f"escalate: could not park {item.repo}#{item.number} ({agent} {outcome}): {e!r}")
        return False
