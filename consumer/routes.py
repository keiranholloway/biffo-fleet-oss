"""The routing table: one route per (agent, outcome) -- a verdict token or the name of the path
that ended the agent's run. A route is a `state` (the label written, or CLOSED for an issue),
or, for a PR with state None, a merge attempt. State KEEP means the item keeps whatever label
it has (the transition is a no-op): the outcome writes no label."""
from __future__ import annotations

from typing import NamedTuple

CLOSED = "closed"  # not a label: close the issue and clear its state labels


KEEP = "keep"

NEEDS_HUMAN = "needs-human"

# Why a route leaves the fleet's hands. Both end at `needs-human`; a person clears it.
DECISION = "DECISION"  # the owner must choose: a question, 2-4 options and a recommendation
FAILURE = "FAILURE"    # the fleet could not take the step: escalate.fail(), with a detected fault as its cause if given


class Route(NamedTuple):
    kind: str
    state: str | None  # None = merge
    success: bool = False  # fix pushed
    release: bool = False  # also release the originating issue
    human: str | None = None  # why a needs-human route leaves the fleet's hands: DECISION or FAILURE


ROUTES: dict[tuple[str, str], Route] = {
    ("prosecutor", "BROKEN"): Route("pr", KEEP),  # WORKING: the builder runs under the PR's lease
    ("prosecutor", "INERT"): Route("pr", KEEP),
    ("prosecutor", "UNVERIFIED"): Route("pr", NEEDS_HUMAN, human=FAILURE),  # below HIGH confidence
    ("prosecutor", "SURVIVES"): Route("pr", None),
    ("prosecutor", "SURVIVES-INCOMPLETE"): Route("pr", None),
    ("triage", "READY"): Route("issue", "ready"),
    ("triage", "NOT_READY"): Route("issue", NEEDS_HUMAN, human=DECISION),
    ("triage", "CROSS_REPO"): Route("issue", CLOSED),
    ("implementer", "PR_OPENED"): Route("issue", KEEP),  # the issue waits on its PR (waiting.wait_for_merge)
    ("implementer", "TEMPLATE_ROUTED"): Route("issue", "ready"),
    ("implementer", "BLOCKED"): Route("issue", "ready"),
    ("implementer", "ALREADY_DONE"): Route("issue", "ready"),
    ("implementer", "RETRIES_EXHAUSTED"): Route("issue", NEEDS_HUMAN, human=FAILURE),
    ("implementer", "ERROR"): Route("issue", NEEDS_HUMAN, human=FAILURE),  # the work raised
    ("closer", "CLOSE"): Route("issue", CLOSED),
    ("closer", "NOT_CLOSE"): Route("issue", NEEDS_HUMAN, human=FAILURE),  # not implementer work, nor another repo's
    ("closer", "UNVERIFIED"): Route("issue", NEEDS_HUMAN, human=FAILURE),
    ("closer", "GAPS"): Route("issue", "ready"),
    ("verifier", "NONE"): Route("issue", NEEDS_HUMAN, human=FAILURE),
    ("budget", "SPENT"): Route("issue", NEEDS_HUMAN, human=FAILURE),  # consumer/budget.py: no loop without a budget
    ("builder", "FIXED"): Route("pr", KEEP, success=True),
    ("builder", "COULD_NOT_FIX"): Route("pr", NEEDS_HUMAN, release=True, human=FAILURE),
    ("builder", "BOUNDS_EXTENSION_NEEDED"): Route("pr", NEEDS_HUMAN, release=True, human=DECISION),
    ("rebaser", "RESOLVED"): Route("pr", KEEP, success=True),
    ("rebaser", "COULD_NOT_RESOLVE"): Route("pr", NEEDS_HUMAN, release=True, human=FAILURE),
    ("rebaser", "BOUNDS_EXTENSION_NEEDED"): Route("pr", NEEDS_HUMAN, human=DECISION),
    ("planner", "PLAN"): Route("epic", NEEDS_HUMAN, human=DECISION),
    ("planner", "NEEDS_DECISION"): Route("issue", NEEDS_HUMAN, human=DECISION),
    ("planner", "BOUNDS_EXTENSION_NEEDED"): Route("issue", NEEDS_HUMAN, human=DECISION),
}


def route_for(agent: str, outcome: str) -> Route:
    return ROUTES[(agent, outcome)]


_UNREAD = object()  # originating_issue() has not run yet


def originating_issue(agent: str, outcome: str, repo: str, number: int) -> int | None:
    """The issue a `release` route releases; None when the route releases none or the PR references none. A PR that
    cannot be read is not "references none" (its issue would never be released): the step is left for redelivery
    (pool.RecordUnread)."""
    if not route_for(agent, outcome).release:
        return None
    from consumer import pool
    from consumer.issue_ref import find_referenced_issue
    from consumer.poll import fetch_pr

    try:
        pr = fetch_pr(repo, number)
    except (OSError, RuntimeError):  # gh could not be run, or there is no token for the repo
        pr = None
    if pr is None:
        pool.defer(f"{repo}#{number}: the PR could not be read, so the issue {agent} {outcome} releases is unknown",
                   pool.RecordUnread)
    return find_referenced_issue(pr.get("body"), pr.get("headRefName"))


def apply_route(agent: str, outcome: str, repo: str, number: int, *, human: str | None = None,
                fault=None, item_kind: str | None = None, cause: str = "", detail: str = "",
                repeated: bool = False, identity: str | None = None, released=_UNREAD) -> bool:
    """The route's one transition. A DECISION route writes the label (the caller posted the ask). A FAILURE route
    goes through escalate.fail() with the failure's `cause` (one line), `detail` and `identity` (an already readable
    `cause`, kept as written), or, given the `fault` (an
    escalate.Fault) its own code detected, escalate.fail_on_fault(). A fault on any other route, or
    `human=DECISION` on a FAILURE route, is an error. `item_kind` overrides the route's item kind (a PR the
    budget refused). A FAILURE route resolves in order (consumer/precondition.py): the condition the agent named in
    `detail` (`### Blocked by` / `Condition:`) -> WAITING on it; a missing capability (a `gap:` condition, or
    `repeated`: the evidence matches the failed attempt's) -> WAITING on a fleet-gap issue; a check suite still
    running on the PR head -> WAITING on it; none -> `needs-human`, written as a DECISION (escalate.fail). A `release`
    route reads the originating issue (`released`, when the caller already has) before writing anything."""
    from consumer.transition import Item, transition

    route = route_for(agent, outcome)
    if fault is not None and route.human != FAILURE:
        raise ValueError(f"route {(agent, outcome)} is {route.human}: only a FAILURE route takes a detected fault")
    if route.human == FAILURE and human == DECISION:
        raise ValueError(f"route {(agent, outcome)} is a FAILURE: the fleet failed, there is nothing for the owner to decide")
    item = Item(repo, number, item_kind or route.kind)
    if released is _UNREAD:
        released = originating_issue(agent, outcome, repo, number)
    if fault is not None:
        from consumer.escalate import fail_on_fault

        ok = fail_on_fault(item, agent, outcome, fault)
    elif route.human == FAILURE:
        from consumer import precondition
        from consumer.escalate import fail

        waited = precondition.resolve(item, agent, outcome, cause, detail, repeated=repeated)
        if waited:
            finish_route(agent, outcome, repo, number, released=released)
            return True
        ok = fail(item, agent, outcome, cause or f"{agent} {outcome}", detail, identity=identity)
    else:
        ok = transition(item, route.state)
    finish_route(agent, outcome, repo, number, fault=fault is not None, released=released)
    return ok


def finish_route(agent: str, outcome: str, repo: str, number: int, fault: bool = False, released=_UNREAD) -> None:
    """What follows a route's transition: the budget's outcome record (`fault`: an environment fault the
    fleet detected, not charged as an attempt) and, for a `release` route, the release of the originating issue
    (`released`, else originating_issue(), which defers before the record when the PR cannot be read)."""
    route = route_for(agent, outcome)
    if released is _UNREAD:
        released = originating_issue(agent, outcome, repo, number)
    if (route.kind == "issue" and agent != "budget") or agent in ("builder", "rebaser"):
        from consumer import budget

        budget.record_outcome(repo, number, agent, outcome, route.kind, fault=fault)
    if released is not None:
        from consumer.poll import release_issue

        release_issue(repo, released, f"{agent} {outcome} {repo}#{number}", number)
