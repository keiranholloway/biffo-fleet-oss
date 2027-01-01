"""Pure parser for the decider agent's output (.claude/agents/decider.md).

Expected shape:

    Decision: <the decision, one sentence>

    ### Option: <name>
    <what choosing it means>

    ### Option: <name> **Recommended**
    <what choosing it means, then a one-paragraph reason>

    VERDICT: OPTIONS

Returns None for anything that does not satisfy the contract: no decision statement, fewer
than 2 or more than 4 options, an option with an empty name or body, or a Recommended
marker count other than exactly one.
"""
from __future__ import annotations

import re
from typing import NamedTuple

from consumer import fences

MIN_OPTIONS = 2
# The first line of every comment the fleet posts with `needs-human` starts with this and names the owner's action
# (consumer/decision.py: action_line()). Readers of a comment's opening skip it (strip_action()), so comments
# written before it existed and after are read the same way.
ACTION_LEAD = "**Your action:**"
MAX_OPTIONS = 4
RECOMMENDED_MARKER = "**Recommended**"

_OPTION_HEADER = re.compile(r"^### Option:[ \t]*(.*?)[ \t]*$", re.MULTILINE)
_DECISION_LINE = re.compile(r"^[ \t]*\**Decision:\**[ \t]*(\S.*?)[ \t]*$", re.MULTILINE)
_VERDICT_LINE = re.compile(r"^[ \t]*VERDICT:.*$", re.MULTILINE)


class DecisionOption(NamedTuple):
    name: str
    body: str
    recommended: bool


class DecisionOptions(NamedTuple):
    decision: str
    options: list[DecisionOption]


def parse_decision_options(text: str) -> DecisionOptions | None:
    if not text:
        return None
    headers = fences.headers(_OPTION_HEADER, text)
    if not MIN_OPTIONS <= len(headers) <= MAX_OPTIONS:
        return None
    decision_match = _DECISION_LINE.search(text[: headers[0].start()])
    if not decision_match:
        return None

    options: list[DecisionOption] = []
    for i, header in enumerate(headers):
        end = headers[i + 1].start() if i + 1 < len(headers) else len(text)
        body = _VERDICT_LINE.sub("", text[header.end():end]).strip()
        name = header.group(1)
        recommended = RECOMMENDED_MARKER in name or RECOMMENDED_MARKER in body
        name = name.replace(RECOMMENDED_MARKER, "").strip()
        body = body.strip()
        if not name or not body.replace(RECOMMENDED_MARKER, "").strip():
            return None
        options.append(DecisionOption(name, body, recommended))

    if sum(o.recommended for o in options) != 1:
        return None
    return DecisionOptions(decision_match.group(1), options)


OWNER_ACTION_PREFIX = "owner action:"
RESULT_PREFIX = "observable result:"


class OptionAction(NamedTuple):
    """An option whose action no fleet agent can perform: `note` says what the owner (or a workstation
    script, a person, an external system) does; `conditions` are the `item(...)` / `check(...)`
    conditions that observe the result (empty when the result cannot be observed)."""
    note: str
    conditions: list[str]


def option_action(body: str) -> OptionAction | None:
    """The outside-the-fleet action an option's body declares, or None when an agent can do the work.
    The decider declares it with an `Owner action: <what>` line and, if the result can be observed,
    one or more `Observable result: item(owner/repo#N)` or `Observable result: check(primitive, args)` lines."""
    note, conditions = None, []
    for line in (body or "").splitlines():
        text = line.strip().lstrip("-*").strip().replace("**", "")
        low = text.lower()
        if low.startswith(OWNER_ACTION_PREFIX):
            note = text[len(OWNER_ACTION_PREFIX):].strip() or note or "an action outside the fleet"
        elif low.startswith(RESULT_PREFIX):
            cond = text[len(RESULT_PREFIX):].strip().strip("`").strip()
            if cond:
                conditions.append(cond)
    return OptionAction(note, conditions) if note else None


def strip_action(body: str | None) -> str:
    """`body` without its leading action line (ACTION_LEAD), left-stripped: the comment as it opened before #1163."""
    text = (body or "").lstrip()
    if text.startswith(ACTION_LEAD):
        text = text.split("\n", 1)[1].lstrip() if "\n" in text else ""
    return text
