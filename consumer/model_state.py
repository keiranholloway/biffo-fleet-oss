"""ADR-0020 shadow-mode classifier: a pure function from an item's data to its model state.

`classify(item)` returns `(ModelState | UNMAPPABLE, conditions, reasons)`. It makes no GitHub
calls and no writes; the caller (fleet-dashboard's collector) gathers the data. Stdlib only, so
the collector can fetch this single file and run it.

The model states are an `enum.Enum`, never module-level string constants: these states are never
written as labels in shadow mode. Labels are matched as plain strings from today's representation.
Markers are passed in as bare names (e.g. "fleet-record").
"""
from __future__ import annotations

import enum
from typing import NamedTuple, Sequence


class ModelState(enum.Enum):
    NEW = "NEW"
    READY = "READY"
    WORKING = "WORKING"
    WAITING = "WAITING"
    DECISION = "DECISION"
    DONE = "DONE"


class Unmappable(enum.Enum):
    UNMAPPABLE = "UNMAPPABLE"


UNMAPPABLE = Unmappable.UNMAPPABLE


class Condition(NamedTuple):
    """A WAITING condition. kind is `item`, `event` or `check`.
    item: a = ref, b = until;  event: a = type, b = match;  check: a = primitive, b = args."""
    kind: str
    a: str
    b: str


def item_condition(ref: str, until: str = "closed") -> Condition:
    return Condition("item", ref, until)


class Reference(NamedTuple):
    """The state of an item this one references.
    relation: "pr" (a PR referencing this issue), or "wait" (a target the item's fleet-record names)."""
    ref: str            # "#N", "repo#N" or "owner/repo#N", as written in the label or comment
    state: str          # "open", "closed" or "merged"
    relation: str
    kind: str = "issue"  # "issue" or "pr"


class ItemData(NamedTuple):
    kind: str                                  # "issue" or "pr"
    state: str                                 # "open" or "closed" (merged PRs are "closed")
    labels: Sequence[str] = ()
    fleet_comments: Sequence[str] = ()         # first lines of fleet comments, oldest first
    markers: Sequence[str] = ()                # marker names present on the item
    references: Sequence[Reference] = ()
    rebase_running: bool = False


Result = tuple  # (ModelState | Unmappable, list[Condition], list[str])

_ISSUE_STATES = ("ready", "fleet-in-progress", "fleet-v2-in-progress", "needs-human", "waiting")  # the second is the pre-rename name
_DECISION_HEADINGS = ("reserved-decision options proposed", "epic decomposition proposal")


def _wait_conditions(item: ItemData) -> list[Condition]:
    return [item_condition(r.ref) for r in item.references if r.relation == "wait"]


def _latest_ask(item: ItemData) -> str:
    for line in reversed(list(item.fleet_comments)):
        if line and line.strip():
            return line.strip()
    return ""


def _is_decision_ask(line: str) -> bool:
    low = line.lower().lstrip("#*_ ").strip()
    return any(low.startswith(h) for h in _DECISION_HEADINGS)


def _unmappable(reason: str) -> Result:
    return UNMAPPABLE, [], [reason]


def _needs_human(item: ItemData) -> Result:
    ask = _latest_ask(item)
    if ask and _is_decision_ask(ask):
        return ModelState.DECISION, [], ["needs-human with a decision-options proposal"]
    return _unmappable(f"needs-human, not a decision ask: {ask or 'no fleet comment'}")


def classify(item: ItemData) -> Result:
    """Pure: (ModelState | UNMAPPABLE, conditions, reasons)."""
    if item.state == "closed":
        return ModelState.DONE, [], ["closed"]
    labels = set(item.labels)
    if "fleet-in-progress" in labels:
        labels.discard("fleet-v2-in-progress")  # one state, carried under both names

    # A PR is in the issue states (path 6): WORKING under its lease with no label, `waiting`, or `needs-human`.
    states = [s for s in _ISSUE_STATES if s in labels]
    if len(states) > 1:
        return _unmappable("ambiguous labels: " + ", ".join(states))

    if states:
        s = states[0]
        if s == "waiting":
            return ModelState.WAITING, _wait_conditions(item), ["waiting"]
        if s == "ready":
            return ModelState.READY, [], ["ready"]
        if s in ("fleet-in-progress", "fleet-v2-in-progress"):
            return ModelState.WORKING, [], [s]
        return _needs_human(item)
    if item.kind == "pr" and item.rebase_running:
        return ModelState.WORKING, [], ["rebaser running"]
    return ModelState.NEW, [], ["no fleet label"]
