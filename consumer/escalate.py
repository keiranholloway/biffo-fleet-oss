"""The ways an item leaves the fleet's automatic flow: both end at `needs-human`, and a person clears it.

* `decide()` -- a DECISION: the owner must choose (a choice that is the owner's by policy). The decider's
  question, 2-4 options and a recommendation are posted (decision.post_decision_proposal()); with no usable
  proposal the caller's diagnosis comment is posted instead.
* `fail()` -- the fleet could not take the step and has nothing concrete to wait on (routes.apply_route() has
  already tried the named condition, a capability gap and a running check suite: consumer/precondition.py). It is
  written as a DECISION with a question and options (the decider's, else format_failure_comment()). Its failure (agent, outcome, one readable
  line of cause) is kept in the item's fleet record and posted once; the same failure again re-labels silently.
  `fail_on_fault()` is the same for an environment fault the fleet's own code detected: the fault is the cause.
  The fleet files no work for either. A failure whose owner action is an approving review (APPROVAL_ASKS) is the
  exception to "a question and options": its comment names that action and shows the ask, and no decider runs.
  A fault in the fleet's own bookkeeping (BOOKKEEPING_FAULTS) is not a failure for the owner: fail() hands it to
  retry.fault(), which makes the item wait on a reused fleet gap.

Only a fleet-detected environment fault (a `Fault`) is a fleet fault (Critical, ADR-0021). Its identity is the fault kind plus the
fault's own detail, normalised (never a verdict token or an agent's verdict text).
"""
from __future__ import annotations
from consumer.branding import PRODUCT_NAME

import hashlib
import json
import re
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path

from consumer import no_verdict
from consumer import pool
from consumer.capability_gap import CAPABILITY_MARKER, FLEET_REPO, file_capability_gap  # noqa: F401 (FLEET_REPO)
from consumer.credentials import env_for
from consumer.decision_options import ACTION_LEAD
from consumer.issue_state import STATE_NEEDS_HUMAN
from consumer.transition import Item

GAP_TITLE_PREFIX = "FLEET FAULT (Critical): "
# ADR-0020 Amendment 1, A1.3: the only options a failure with nothing to wait on may offer.
REDESIGN_OPTION = "Redesign"
CLOSE_OPTION = "Close"
_MAX_IDENTITY = 110
# (agent, outcome) of a fault in the fleet's own bookkeeping: a wait it could not record, a PR it left with no state,
# a diff read that kept failing. Never a decision: retry.fault(). ("budget", "SPENT") is one only when the budget
# went on attempts that all succeeded (budget.all_succeeded()). A diff that can never be served
# (merge DIFF_UNSERVABLE) is a real choice, and not listed.
BOOKKEEPING_FAULTS = {("waiting", "REFUSED"), ("pr", "NO_STATE"), ("merge", "DIFF_UNREADABLE")}
# (agent, outcome) of a failure whose owner action is on the PR's review, not a choice between options:
# the action line of its comment.
APPROVAL_ASKS = {
    ("merge", "BOUNDS_SIGN_OFF"): "approve this PR on its current head (submit an approving review); the fleet then "
                                  "merges it. An approval of an earlier head does not count.",
    ("merge", "REVIEW_REQUIRED"): "approve this PR on its current head (submit an approving review), then reply here; "
                                  "your reply makes the fleet review this PR again.",
    ("merge", "CHANGES_REQUESTED"): "resolve the requested changes on this PR (make them, or dismiss the review if it "
                                    "is wrong), then reply here; your reply makes the fleet review this PR again.",
}
_REVIEW_LEAD = "**DECISION for the owner: review needed.**"


def is_fleet_fault(failure: dict | None, attempts: list | None = None) -> bool:
    """The recorded failure is a fault in the fleet's own bookkeeping (BOOKKEEPING_FAULTS, or a budget spent on attempts
    that all succeeded)."""
    key = ((failure or {}).get("agent"), (failure or {}).get("outcome"))
    if key == ("budget", "SPENT"):
        from consumer import budget

        return budget.all_succeeded([a for a in attempts or [] if isinstance(a, dict)])
    return key in BOOKKEEPING_FAULTS
_DIGEST_LENGTH = 12

_HASH = re.compile(r"\b(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b", re.IGNORECASE)
_PATH = re.compile(r"(?<![\w])(?:~|\.{1,2})?(?:/[\w.@+=-]+)+/?|\b[\w.@+-]+(?:/[\w.@+=-]+)+")
_NUMBER = re.compile(r"\d+")
# A path that says so: rooted at `/`, `~/`, `./` or `../` where a word starts. `I/O`, `and/or` and `5/10GB` are not.
_ROOTED_PATH = re.compile(r"""(?<![^\s'"`(\[{<=:,;|])(?:~|\.{1,2})?(?:/[\w.@+=-]+)+/?""")
_SPLIT_TOKEN = re.compile(r" (?:[0-9a-fA-F]{1,40}|\S*/\S*)$")  # a last word that may be part of a hash or path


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
    former_keys: tuple[str, ...] = ()  # of a renamed `key`: an open gap filed under one is still this fault's


FAULT_EXCEPTION = "exception"
FAULT_PUSH_TIMEOUT = "push timeout"
FAULT_MISSING_FILE = "missing file"
FAULT_HOST_RESOURCE = "host resource"
FAULT_MISSING_ABILITY = "missing ability"  # an agent named an ability no agent of its lane has: consumer/abilities.py
FAULT_DEPLOY = "deploy failure"  # consumer/deploy_gate.py
FAULT_FLEET_STEP = "fleet step"  # a step of the fleet's own failed: a write, a filing, a wait or a check (step_fault())
# Faults in the fleet's own code or environment: never a question about the item's scope or approach, so their
# comment offers no options (no Redesign or Close) and no decider runs. A failed deploy of the item's merged change
# can be the change's own doing, and stays a decision.
OWN_CODE_FAULTS = frozenset({FAULT_EXCEPTION, FAULT_PUSH_TIMEOUT, FAULT_MISSING_FILE, FAULT_HOST_RESOURCE,
                              FAULT_MISSING_ABILITY, FAULT_FLEET_STEP})
_KEEP_PATHS_KINDS = (FAULT_MISSING_FILE, FAULT_HOST_RESOURCE, FAULT_DEPLOY)  # the kinds built with Fault.keep_paths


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


def step_fault(what: str, detail: str = "") -> Fault:
    """A step of the fleet's own, or of its environment, that failed with no exception raised: `what` is one line
    naming it, `detail` everything a person needs to act."""
    return Fault(FAULT_FLEET_STEP, detail or what, what, f"The fleet's step no longer fails: {what}")


def missing_file_fault(path, detail: str = "") -> Fault:
    return Fault(FAULT_MISSING_FILE, detail or f"{path} is missing or unreadable", str(path),
                 f"`{path}` exists and is readable", keep_paths=True)


def host_resource_fault(detail: str) -> Fault:
    return Fault(FAULT_HOST_RESOURCE, detail, "work root filesystem space or inodes above the headroom threshold",
                 "The filesystem holding the fleet work root is within the headroom limits for space and inodes",
                 keep_paths=True, former_keys=("/tmp space or inodes above the headroom threshold",))


def _normalise(text: str, keep_paths: bool, names_file: bool = False) -> str:
    """`text`'s first line as it is compared. With `names_file` (it names a missing file) hash-like runs and trailing
    punctuation stay: they are part of the path."""
    line = first_line(text) if names_file else _HASH.sub("", first_line(text))
    if not keep_paths:
        line = _PATH.sub("", line)
    line = _NUMBER.sub("", line) if not keep_paths else line
    line = re.sub(r"\s+", " ", line)
    return line.lstrip(" :-").rstrip() if names_file else line.strip(" :-")


def _readable(cause: str) -> str:
    """`cause` as a person reads it: its first line without commit hashes and rooted paths (_ROOTED_PATH). Unlike
    _normalise(), numbers stay, including all-digit runs, and so do slash-joined words, quantities and
    `owner/repo#N` references."""
    def drop_hash(m: re.Match) -> str:
        return m[0] if m[0].isdigit() else ""

    def drop_path(m: re.Match) -> str:
        return "" if re.search(r"[A-Za-z]", m[0]) else m[0]

    line = _ROOTED_PATH.sub(drop_path, _HASH.sub(drop_hash, first_line(cause)))
    return re.sub(r"\s+", " ", line).strip(" :-")


def gap_identity(fault: Fault) -> str:
    """`<fault kind>: <the fault's own detail, normalised>`. Never a verdict token. A missing file's path keeps its
    hash-like parts and trailing punctuation; a fault that keeps its paths and is too long keeps a digest of the whole
    (_fit_identity())."""
    identity = f"{fault.kind}: {_normalise(fault.key, fault.keep_paths, fault.kind == FAULT_MISSING_FILE)}"
    return _fit_identity(identity) if fault.keep_paths else identity[:_MAX_IDENTITY].rstrip()


def _fit_identity(identity: str) -> str:
    """`identity` within _MAX_IDENTITY. A longer one is cut and ends in a digest of all of it, so two that differ only
    after the cut stay different. The digest is letters only: _HASH must not remove it when normalised again."""
    if len(identity) <= _MAX_IDENTITY:
        return identity.rstrip()
    hexed = hashlib.sha256(identity.rstrip().encode("utf-8", "surrogateescape")).hexdigest()[:_DIGEST_LENGTH]
    digest = hexed.translate(str.maketrans("0123456789abcdef", "ghijklmnopqrstuv"))
    return f"{identity[:_MAX_IDENTITY - _DIGEST_LENGTH - 1].rstrip()}~{digest}"


def fault_cause(fault: Fault) -> str:
    """`<fault kind>: <the fault's own key>` as a person reads it: nothing normalised away, so numbers, repo names
    and paths stay. gap_identity() is the normalised form."""
    from consumer.waiting import sanitize_text

    cause = f"{fault.kind}: {' '.join(sanitize_text(first_line(fault.key)).split())}"
    return cause.rstrip() if _names_a_file(cause) else cause.rstrip(" :-")


def _keeps_paths(cause: str) -> bool:
    """`cause` (a fault_cause() or gap_identity()) is of a fault whose paths identify it (Fault.keep_paths). Read from
    the text: a recorded failure, or one read back from its comment, carries only that."""
    return cause.startswith(tuple(f"{kind}: " for kind in _KEEP_PATHS_KINDS))


def _names_a_file(cause: str) -> bool:
    """`cause` is of a missing file: a hash-like run or trailing punctuation in it is part of the path."""
    return cause.startswith(f"{FAULT_MISSING_FILE}: ")


def _repeat_identity(cause: str) -> str:
    """The part of a cause repeats are compared by: as gap_identity() for a fault that keeps its paths, else without
    hashes, paths and numbers."""
    if _keeps_paths(cause):
        return _fit_identity(_normalise(cause, True, _names_a_file(cause)))
    return _normalise(cause, False)


def gap_title(identity: str) -> str:
    return f"{GAP_TITLE_PREFIX}{identity}"


_MAX_DETAIL = 6000


def _identity_line(identity: str) -> str:
    return f"Gap identity: `{identity}`"


def _gap_body(identity: str, fault: Fault) -> str:
    detail = fault.detail.strip()[:_MAX_DETAIL] or "(no fault detail)"
    return (
        f"{CAPABILITY_MARKER}\n\n"
        f"The fleet detected an environment fault ({fault.kind}) that stops its work. This is a gap in the "
        "fleet, not a choice for the owner; items hitting it wait on this issue and are released when it closes.\n\n"
        f"{_identity_line(identity)}\n\n"
        f"### Fault\n```\n{detail}\n```\n\n"
        f"### Done-when\n- [ ] {fault.done_when}"
    )


# ------------------------------------------------------------------ reading items

def _view(item: Item, fields: str) -> dict:
    sub = "pr" if item.kind == "pr" else "issue"
    try:
        result = _run(["gh", sub, "view", str(item.number), "--repo", item.repo, "--json", fields],
                      env=env_for(item.repo))
        if result.returncode != 0:
            log(f"escalate: could not read {item.repo}#{item.number} ({fields}): gh exit {result.returncode}")
        data = json.loads(result.stdout) if result.returncode == 0 else {}
    except Exception as e:  # noqa: BLE001
        log(f"escalate: could not read {item.repo}#{item.number} ({fields}): {type(e).__name__}")
        return {}
    return data if isinstance(data, dict) else {}


def item_context(item: Item) -> str:
    data = _view(item, "title,body")
    if not data:
        return f"{item.repo}#{item.number}"
    return f"Title: {data.get('title') or ''}\n\n{data.get('body') or ''}"


def _default_branch(repo: str) -> str | None:
    """The repo's default branch; None when it could not be read (logged): never "no proposal" to a caller that would
    then ask the owner without the decider (_branch_for_decider() defers)."""
    try:
        result = _run(["gh", "repo", "view", repo, "--json", "defaultBranchRef", "--jq", ".defaultBranchRef.name"],
                      env=env_for(repo))
    except Exception as e:  # noqa: BLE001
        log(f"escalate: could not read the default branch of {repo}: {type(e).__name__}")
        return None
    if result.returncode != 0:
        log(f"escalate: could not read the default branch of {repo}: gh exit {result.returncode}")
    return (result.stdout.strip() or None) if result.returncode == 0 else None


def post_issue_comment(repo: str, number: int, body: str) -> bool:
    try:
        return _run(["gh", "issue", "comment", str(number), "--repo", repo, "--body", body],
                    env=env_for(repo)).returncode == 0
    except Exception:  # noqa: BLE001
        return False


def _branch_for_decider(item: Item) -> str:
    """The branch the decider checks out. One that cannot be read is not "no proposal": the owner would be asked the
    fallback question over a failed read, so the step is left for redelivery (pool.RecordUnread)."""
    branch = _default_branch(item.repo)
    if branch is None:
        pool.defer(f"{item.repo}#{item.number}: its default branch could not be read, so the decider cannot run",
                   pool.RecordUnread)
    return branch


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
    question, and nothing is labelled unless it was posted. Raises pool.AgentDeferred, with nothing posted or labelled,
    when the decider could not run or a read it rests on failed (the default branch; the PR a `release` route reads)."""
    from consumer.decision import post_decision_proposal
    from consumer.routes import originating_issue

    post = post_comment or post_issue_comment
    repo, number = item.repo, item.number
    proposed = None
    released = {}  # read before anything is written: a failed read then leaves nothing half done
    if agent and outcome:
        released = {"released": originating_issue(agent, outcome, repo, number)}
    try:
        branch = _branch_for_decider(item) if propose and workdir is None else None
        if propose:
            proposed = post_decision_proposal(
                repo, number, context or item_context(item), reserved,
                workdir=workdir, default_branch=branch, kind=item.kind, detail=detail,
            )
    except pool.AgentDeferred:
        raise  # the decider never ran: nothing is posted or labelled
    except Exception as e:  # noqa: BLE001 -- no proposal falls back to the diagnosis
        log(f"escalate: decider failed for {repo}#{number}: {e!r}")
    if no_verdict.waited(proposed):
        return DecideResult(False, proposed)  # the item waits on a fleet gap, not at `needs-human`
    if proposed is not None:
        if agent and outcome:
            from consumer.routes import finish_route

            finish_route(agent, outcome, repo, number, **released)
        return DecideResult("label FAILED" not in proposed, proposed)
    from consumer.decision import with_action

    if post(repo, number, with_action(fallback_comment, item.kind)) is False and not propose:
        return DecideResult(False)  # a `needs-human` item without its question is no decision
    if agent and outcome:
        from consumer.routes import apply_route

        return DecideResult(apply_route(agent, outcome, repo, number, human="DECISION", item_kind=item.kind,
                                        **released))
    return DecideResult(transition(item, STATE_NEEDS_HUMAN))


# ------------------------------------------------------------------ FLEET FAULT

def fail_on_fault(item: Item, agent: str, outcome: str, fault: Fault) -> bool:
    """A fault the fleet detected on `item`: fail() with the fault as its cause (fault_cause()), repeats compared by
    its gap_identity(). Returns fail()'s result."""
    return fail(item, agent, outcome, fault_cause(fault), fault.detail, identity=gap_identity(fault),
                fault=fault.kind in OWN_CODE_FAULTS)


def file_fault_gap(fault: Fault, instance: str | None = None) -> int | None:
    """File (or find) the gap issue for a fault that has no waiting item (e.g. a host-resource
    deferral, where the message is left for redelivery): an operator alert, not item work. Returns the gap number, or None. Never raises."""
    try:
        identity = gap_identity(fault)
        former = tuple(_identity_line(gap_identity(replace(fault, key=k))) for k in fault.former_keys)
        return file_capability_gap(gap_title(identity), _gap_body(identity, fault), instance=instance, marker=former,
                                   prediction="is deferred until this closes")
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


def _cut_cause(cause: str) -> str:
    """`cause` as it is recorded, posted and read back: cut at _MAX_CAUSE, except one of a fault that keeps its paths
    (_keeps_paths()), whose whole text identifies it and must be recoverable from the posted comment."""
    return cause if _keeps_paths(cause) else cause[:_MAX_CAUSE]


def _entry_key(entry: dict | None) -> str | None:
    """A recorded failure as one string: `<agent> <outcome>: <cause>`."""
    if not entry or not entry.get("agent"):
        return None
    cause = entry.get("cause", "")
    key = f"{entry['agent']} {entry.get('outcome', '')}: {cause}"
    return key if _names_a_file(cause) else key.rstrip(": ")


def _failure_identity(entry: dict | None) -> str | None:
    """What makes two recorded failures the same one: _entry_key() with the cause as its recorded identity, else
    _repeat_identity() of it."""
    if not entry or not entry.get("agent"):
        return None
    cause = entry.get("identity", _repeat_identity(entry.get("cause", "")))
    return _entry_key({**entry, "cause": cause})


def _repeats(prior: dict | None, entry: dict) -> bool:
    """`entry` is the failure `prior` records. A `prior` without an identity was rebuilt from the item's comment: it
    holds only the posted cause, so a cut one is also compared as posted (same_failure_key()). A `prior` that fail()
    recorded but did not settle (`settled` False: its question was never posted or acted on) is no repeat, so the
    failure is asked again; one recorded before `settled` existed counts as settled."""
    if prior and prior.get("settled") is False:
        return False
    if _failure_identity(prior) == _failure_identity(entry):
        return True
    if not prior or not prior.get("agent") or "identity" in prior:
        return False
    return same_failure_key(_entry_key(prior), _entry_key(entry))


def same_failure_key(a: str, b: str) -> bool:
    """Two _entry_key() strings name the same failure, whatever their numbers; a fault that keeps its paths
    (_keeps_paths()) must also name the same paths and numbers, and a missing file the same hash-like runs and
    trailing punctuation. A cause cut at _MAX_CAUSE ends elsewhere when a number before the cut has another width, so
    two cut causes match when, numbers removed, one begins the other: as written, or normalised without a trailing hash
    or path the cut may have split."""
    cause_a, cause_b = (k.partition(": ")[2] for k in (a, b))
    keep_a, keep_b = _keeps_paths(cause_a), _keeps_paths(cause_b)
    x, y = _normalise(a, keep_a, _names_a_file(cause_a)), _normalise(b, keep_b, _names_a_file(cause_b))
    if x == y:
        return True
    if keep_a or keep_b:
        return False
    if not (_is_cut(a) and _is_cut(b)):
        return False
    p, q = (" ".join(_NUMBER.sub("", k).split()).strip(" :-") for k in (a, b))
    if p.startswith(q) or q.startswith(p):
        return True
    return y.startswith(_normalise(_SPLIT_TOKEN.sub("", a), False)) or x.startswith(
        _normalise(_SPLIT_TOKEN.sub("", b), False))


def _is_cut(key: str) -> bool:
    """The cause in an _entry_key() string is long enough to have been truncated."""
    return len(key.partition(": ")[2]) >= _MAX_CAUSE - 4  # _entry_key() and a reader trim trailing " :"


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


def approval_action(key: str) -> str | None:
    """The owner's action for a recorded failure (_entry_key()) that asks for an approving review (APPROVAL_ASKS),
    else None."""
    words = key.partition(":")[0].split()
    return APPROVAL_ASKS.get(tuple(words))


def format_failure_comment(key: str, detail: str, proposal: str | None = None, kind: str = "issue",
                           fault: bool = False) -> str:
    """A failure nothing can wait on, written as a DECISION: its action line first (decision.action_line()), then a
    question and 2-4 options (the decider's `proposal` comment when it gave one, else failure_decision()). A `fault`
    in the fleet's own environment, which its code detected, is no question about the item's scope or approach: it
    offers no options (never Redesign or Close), only what failed. An approval ask (approval_action()) opens with
    that action and shows the ask in full: no options, and nothing collapsed."""
    from consumer.decision import format_decision_comment, with_action

    shown = detail.strip()[:_MAX_DETAIL]
    approval = approval_action(key)
    if approval:
        if "DECISION for the owner" not in shown:  # what marks a `needs-human` item as a decision, not a bare park
            shown = f"{_REVIEW_LEAD}\n\n{shown}".strip()
        return f"{ACTION_LEAD} {approval}\n\nNeeds a person: **{key}**\n\n{shown}\n\n(via {PRODUCT_NAME})"
    if len(shown) > _MAX_SHOWN_INLINE:
        shown = f"<details><summary>What failed</summary>\n\n{shown}\n\n</details>"
    if fault:
        body = (f"Needs a person: **{key}**\n\nThe fleet's own code found a fault in its environment that it cannot "
                "fix itself, and has stopped." + (f"\n\n{shown}" if shown else ""))
    else:
        ask = proposal or format_decision_comment(failure_decision(key))
        body = (f"Needs a person: **{key}**\n\nThe fleet could not take this step, has no precondition it can wait "
                f"on, and has stopped.\n\n{ask}" + (f"\n\n{shown}" if shown else ""))
    return with_action(f"{body}\n\n(via {PRODUCT_NAME})", kind)


def _decider_proposal(item: Item, key: str, detail: str) -> str | None:
    """The decider's comment (question, options, recommendation) for a failure, or None when it gave no proposal.
    Raises pool.AgentDeferred when it could not run, an unreadable default branch included (_branch_for_decider())."""
    try:
        branch = _branch_for_decider(item)
        from consumer.decision import propose_decision

        return propose_decision(item.repo, item.number, item_context(item),
                                f"The fleet failed ({key}) and has no precondition it can wait on. {detail.strip()[:2000]}",
                                default_branch=branch, kind=item.kind)
    except pool.AgentDeferred:
        raise
    except Exception as e:  # noqa: BLE001 -- no proposal falls back to the fixed options
        log(f"escalate: decider failed for {item.repo}#{item.number}: {e!r}")
        return None


def _settle(item: Item, entry: dict, known: bool) -> None:
    """Marks the recorded failure settled: its question was posted or its action taken. A write that fails leaves it
    unsettled, so the same failure asks again rather than being parked silently."""
    from consumer import waiting

    if known and not waiting.update_record(item, failure={**entry, "settled": True}):
        log(f"escalate: {item.repo}#{item.number} failure not marked settled: the same failure will ask again")


def fail(item: Item, agent: str, outcome: str, cause: str, detail: str = "", *, identity: str | None = None,
         fault: bool = False) -> bool:
    """The one writer for a step the fleet could not take: the item goes to `needs-human` and its failure
    (`agent`, `outcome`, `cause` as one readable line, _cut_cause()) is recorded in its fleet record (`failure`) and
    posted once; the same failure again (_repeat_identity(): numbers in the cause aside, except for a fault that keeps its
    paths; against a record rebuilt from the comment, _repeats()) re-labels silently. True if the label was applied.
    With `identity` (fail_on_fault(), a spent budget), `cause` is already readable and is kept as written, and
    repeats are compared by `identity` instead.
    The failure is recorded unsettled before anything is posted, labelled or acted on, and settled once its question
    is posted (or its recommended action taken). Only a settled failure is a repeat (_repeats()), so a step cut short
    after the first write (a usage limit, a crash, a failed settling write) asks again next time: it is never parked
    silently. Nothing is rolled back.
    Never raises, except pool.AgentDeferred when the item's comments could not be read, or its failure could not be
    recorded (whether the failure is a repeat, and what it would replace, are unknown), or from its decider (or the
    default branch it needs could not be read): then
    nothing is posted or labelled; or pool.UsageLimited from the action it recommended: then the item is not labelled
    `needs-human`. A record that cannot be parsed (RECORD_UNKNOWN) is not written over: the failure is posted and the
    item labelled without it. A decider without a verdict twice leaves the item `waiting` on a fleet gap (False,
    nothing recorded or posted). A fleet fault (BOOKKEEPING_FAULTS) goes to retry.fault() instead: never `needs-human`, no
    decider, nothing posted; True when its gap wait is recorded.
    `fault` (fail_on_fault(), OWN_CODE_FAULTS): a fault in the fleet's own code or environment: no decider runs and no options
    are offered (format_failure_comment()), and the startup re-route asks no decider for it either. Nor does an
    approval ask (APPROVAL_ASKS) run a decider: its owner action is fixed.
    """
    if (agent, outcome) in BOOKKEEPING_FAULTS:
        from consumer import retry

        log(f"escalate: {item.repo}#{item.number} {agent} {outcome} is a fleet fault, not a decision: {cause}")
        return retry.fault(item, f"{agent} {outcome}: {_cut_cause(cause)}")
    try:
        from consumer import waiting

        shown = _readable(cause) if identity is None else cause
        entry = {"agent": agent, "outcome": outcome, "cause": _cut_cause(shown), "at": _now(),
                 "identity": _repeat_identity(cause if identity is None else identity)[:_MAX_CAUSE],
                 "detail": waiting.sanitize_text(detail).strip()[:_MAX_RECORD_DETAIL]}
        key = _entry_key(entry)
        comment_id, rec = waiting.find_record(item)
        if comment_id is waiting.COULD_NOT_READ:  # not "no earlier failure": the step is left for redelivery
            pool.defer(f"failure of {item.repo}#{item.number} not recorded: its record could not be read",
                       pool.RecordUnread)
        known = rec is not waiting.RECORD_UNKNOWN  # an unparseable record is never written over
        repeat = _repeats((rec or {}).get("failure"), entry)
        if fault:
            entry["fault"] = True  # the startup re-route asks no decider for it either
        proposal = None if repeat or fault or approval_action(key) else _decider_proposal(item, key, detail)
        if no_verdict.waited(proposal):
            log(f"escalate: {item.repo}#{item.number} {key}: {proposal}")
            return False
        if known and not waiting.update_record(item, failure={**entry, "settled": repeat}):
            pool.defer(f"failure of {item.repo}#{item.number} not recorded: its record could not be written",
                       pool.RecordUnread)
        if not repeat:
            from consumer import precondition

            acted = precondition.take_recommended(item, proposal, agent, outcome)
            if acted:  # the recommended option is a fleet action: taken, not posted as a decision
                _settle(item, entry, known)
                log(f"escalate: {item.repo}#{item.number} {key}: recommended option taken: {acted}")
                return True
        ok = transition(item, STATE_NEEDS_HUMAN)
        if repeat:
            log(f"escalate: {item.repo}#{item.number} needs-human again, same failure: {key}")
        else:
            _post(item, format_failure_comment(key, detail, proposal, item.kind, fault))
            _settle(item, entry, known)
            log(f"escalate: {item.repo}#{item.number} needs-human: {key}")
        return ok
    except pool.AgentDeferred:
        raise
    except Exception as e:  # noqa: BLE001 -- a failure path must not raise over its own bookkeeping
        log(f"escalate: could not park {item.repo}#{item.number} ({agent} {outcome}): {e!r}")
        return False
