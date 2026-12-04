"""An owner-only item: one whose own body says there is nothing to build and tells the fleet not to dispatch an
implementer (a planner milestone for a step only the owner can take, e.g. using a key no agent holds).

Such an item is never triaged into `ready` or handed to the implementer: running one again cannot change the answer.
hold() first lets the closer check whether the owner has already done it; if not, the item goes to `needs-human`
with the decision posted once. An owner comment or body edit comes back through triage, so through hold() again.
"""
from __future__ import annotations

import re

from consumer.branding import PRODUCT_NAME
from consumer.closure import check_issue_closure
from consumer.decision import format_decision_comment
from consumer.decision_options import DecisionOption, DecisionOptions
from consumer.escalate import post_issue_comment
from consumer.issue_state import STATE_NEEDS_HUMAN, current_issue_labels
from consumer.pool import AgentDeferred
from consumer.routes import apply_route

# Both must stand in one paragraph: a body that only mentions the instruction (a bug report about it) is not held.
_NOTHING_TO_BUILD = re.compile(r"\bno code\b[^.]{0,40}\bto build\b", re.IGNORECASE)
_NO_IMPLEMENTER = re.compile(r"\bdo not dispatch an implementer\b", re.IGNORECASE)
_QUOTED = re.compile(r"`[^`]*`|\"[^\"]*\"|“[^”]*”")
_EPIC_PLAN = re.compile(r"^###\s+Milestone:", re.MULTILINE)  # an epic quotes its milestones' bodies


def log(msg: str) -> None:
    print(msg, flush=True)


def _paragraphs(body: str):
    """The body's own prose, one string per paragraph: fenced blocks and block quotes are dropped."""
    lines, fence = [], None
    for line in body.splitlines():
        text = line.strip()
        if fence:
            if text.startswith(fence):
                fence = None
            continue
        if text.startswith(("```", "~~~")):
            fence = text[:3]
            text = ""
        if text.startswith(">"):
            text = ""
        if text:
            lines.append(text)
        elif lines:
            yield " ".join(lines)
            lines = []
    if lines:
        yield " ".join(lines)


def is_owner_only(body) -> bool:
    """True when a paragraph of the body says there is no code to build AND not to dispatch an implementer.
    Never raises."""
    if not isinstance(body, str) or _EPIC_PLAN.search(body):
        return False
    for paragraph in _paragraphs(body):
        said = _QUOTED.sub("", paragraph)
        if _NOTHING_TO_BUILD.search(said) and _NO_IMPLEMENTER.search(said):
            return True
    return False


def format_ask() -> str:
    decision = DecisionOptions(
        "This item is an action only you can take (its body says there is no code to build and not to dispatch an "
        "implementer). How should it go on?",
        [
            DecisionOption(
                "Record the result",
                "Carry out the action and record the result in a comment here: the closer checks it against the "
                "item's done-when and closes the item. Or close the item yourself.",
                True),
            DecisionOption(
                "Hand it to the fleet",
                "There is something to build after all: edit the body to say what, and remove the sentence telling "
                "the fleet not to dispatch an implementer.",
                False),
        ],
    )
    return format_decision_comment(decision)


def hold(repo_full_name: str, issue_number: int, issue_title: str, issue_body: str, default_branch: str) -> str:
    """Closes the item if the closer confirms the owner has done it; else leaves it at `needs-human`. The full ask is
    posted when the item gets there; a later check of an item already there says only that it is not done yet."""
    try:
        closed = check_issue_closure(repo_full_name, issue_number, issue_title, issue_body, default_branch, quiet=True)
    except AgentDeferred:
        raise
    except Exception as e:  # noqa: BLE001 -- an unchecked item is still the owner's, never the implementer's
        closed = f"NONE: closure check failed ({e!r})"
    if closed.startswith("CLOSE: closed"):
        return f"OWNER_ONLY: {closed}"
    labels = current_issue_labels(repo_full_name, issue_number)
    if labels is not None and STATE_NEEDS_HUMAN in labels:
        post_issue_comment(
            repo_full_name, issue_number,
            f"Checked again: the closer could not confirm this item's done-when yet ({closed}). It stays with you; "
            f"no implementer is dispatched.\n\n(via {PRODUCT_NAME})")
        return f"OWNER_ONLY: not done yet ({closed}), stays needs-human"
    if not post_issue_comment(repo_full_name, issue_number, format_ask()):
        log(f"owner_only: {repo_full_name}#{issue_number} the ask could not be posted")
    ok = apply_route("triage", "NOT_READY", repo_full_name, issue_number)
    return f"OWNER_ONLY: no implementer dispatched, {'labelled needs-human' if ok else 'label FAILED'}"
