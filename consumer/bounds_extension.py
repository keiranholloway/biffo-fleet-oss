"""The "bounds extension needed" outcome: when a fix needs something outside
fleet-bounds.yml, the implementer/builder/rebaser/planner must not add it. They return the
BOUNDS_EXTENSION_NEEDED verdict with a `### Bounds change` justification in their final
message, and this module turns that into a DECISION for the owner: a comment carrying the
justification plus the needs-human state (issues) or hold label (PRs), the fleet's existing
expression of "waiting on the owner". No new label, marker or state is introduced.
"""
from __future__ import annotations

TOKEN = "BOUNDS_EXTENSION_NEEDED"

_MISSING = (
    "The agent gave no `### Bounds change` section. It must state what is added, why existing "
    "members can't express it, the live items that need it, and the expected cost."
)


def justification(full_text: str | None) -> str | None:
    """The last `### Bounds change` section of the agent's final message, or None."""
    from consumer.decide import bounds_change_section
    return bounds_change_section(full_text)


def format_decision_comment(full_text: str | None) -> str:
    text = justification(full_text)
    return (
        "**DECISION for the owner: bounds extension needed.** The agent found that the fix needs "
        "something outside `fleet-bounds.yml` and did not add it.\n\n"
        "### Bounds change\n" + (text if text is not None else _MISSING)
        + "\n\nLabelled needs-human, nothing pushed."
    )


def _reserved(full_text: str | None) -> str:
    text = justification(full_text)
    return "A bounds extension is needed. Decide whether to approve it.\n\n### Bounds change\n" + (
        text if text is not None else _MISSING)


def route_issue(repo_full_name: str, issue_number: int, full_text: str | None, post_comment) -> str:
    """DECISION for an issue: the decider's proposal, else the bounds-change comment, then needs-human.
    `post_comment(repo, n, body)` is the caller's own (patchable) function."""
    from consumer.escalate import decide
    from consumer.transition import Item

    ok = decide(Item(repo_full_name, issue_number), reserved=_reserved(full_text),
                fallback_comment=format_decision_comment(full_text), post_comment=post_comment)
    return f"{TOKEN}: DECISION for the owner, {'labelled needs-human' if ok else 'label FAILED'}"


def route_pr(repo_full_name: str, pr_number: int, full_text: str | None, post_comment, agent: str) -> str:
    """The PR-side route for `agent`'s BOUNDS_EXTENSION_NEEDED: the routing table's one transition."""
    from consumer.escalate import decide
    from consumer.transition import Item

    ok = decide(Item(repo_full_name, pr_number, "pr"), reserved=_reserved(full_text),
                fallback_comment=format_decision_comment(full_text), agent=agent, outcome=TOKEN,
                post_comment=post_comment)
    return f"{TOKEN}: DECISION for the owner, {'labelled needs-human' if ok else 'label FAILED'}, not pushed"
