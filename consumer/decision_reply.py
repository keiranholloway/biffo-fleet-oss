"""Deterministic resolver for an owner's comment reply to a decider proposal.

`answers()` pairs each owner comment with the fleet proposal it follows (DECISION_COMMENT_MARKER,
authored by the fleet, either login shape) and matches the comment to exactly one option by letter
("B"), number ("option 2") or option name, case-insensitively, ignoring backticks, asterisks and a
trailing "Recommended". owner_comments.owner_input() puts the answers, with the chosen option's
full text, into every brief. Ambiguous or unmatched replies resolve to nothing -- they stay
plain owner-comment text for the agent, no guessing. No body edit, no label.
"""
from __future__ import annotations

import re

from consumer.decision_options import RECOMMENDED_MARKER, DecisionOption, parse_decision_options, strip_action
from consumer.owner_comments import is_owner_comment, trusted_comments

PROPOSAL_MARKER = "Reserved-decision options proposed"  # == consumer.decision.DECISION_COMMENT_MARKER

TRIAGE_NOT_READY = "Triage check: **NOT_READY**"  # == consumer.triage.format_not_ready_comment's opening
ASK_HEADING = "**What we need from you:**"
OWNER_STEPS_LEAD = "**You need to:**"  # == consumer.owner_steps.LEAD: an owner action's checklist, then its options

_LEAD = re.compile(
    r"^(?:(?:ok(?:ay)?|yes|yep|i|we|let'?s|please)\W+)*"
    r"(?:(?:go(?:ing)?\s+with|pick|choose|prefer|take|select|use|going\s+for|go\s+for)\s+)?"
    r"(?:option\s+)?",
    re.IGNORECASE,
)


def _is_triage_question(body: str) -> bool:
    """A triage NOT_READY comment that asks the owner something (no options: a free-text answer follows it)."""
    return body.startswith(TRIAGE_NOT_READY) and ASK_HEADING in body


def is_proposal(comment: dict, bot_login: str | None) -> bool:
    body = strip_action(comment.get("body"))  # either layout: with the action line first, or without
    checklist = body.startswith(OWNER_STEPS_LEAD) and f"\n{PROPOSAL_MARKER}" in body
    if not (body.startswith(PROPOSAL_MARKER) or checklist or _is_triage_question(body)):
        return False
    return bool(trusted_comments([comment], bot_login=bot_login))


_MARKUP = re.compile(r"[`*]")
_TRAILING_RECOMMENDED = re.compile(r"[\s(\[\-–—:]*recommended\W*$", re.IGNORECASE)


def _plain(text: str) -> str:
    """`text` as an owner copies it: no backticks or asterisks, no trailing "Recommended", one space."""
    text = _MARKUP.sub("", text or "").strip()
    return " ".join(_TRAILING_RECOMMENDED.sub("", text).split())


def match_option(reply: str, options: list[DecisionOption]) -> DecisionOption | None:
    """The single option `reply` selects, or None when it selects none or more than one."""
    text = _plain(reply)
    if not text:
        return None
    hits: set[int] = set()

    # Bare letter, optionally after a lead-in: "B", "Go with b.", "option C!".
    m = re.fullmatch(r"([a-z])\W*", _LEAD.sub("", text, count=1).strip(), re.IGNORECASE)
    if m and ord(m.group(1).lower()) - 97 < len(options):
        hits.add(ord(m.group(1).lower()) - 97)

    # "option B" / "option 2" anywhere in the reply.
    for m in re.finditer(r"\boption\s+(?:([a-z])|(\d+))\b", text, re.IGNORECASE):
        idx = ord(m.group(1).lower()) - 97 if m.group(1) else int(m.group(2)) - 1
        if 0 <= idx < len(options):
            hits.add(idx)

    # Option name as a whole phrase; a name wholly inside another matched name is dropped.
    names = [_plain(o.name) for o in options]
    named = [
        i for i, n in enumerate(names)
        if n and re.search(rf"(?<!\w){re.escape(n)}(?!\w)", text, re.IGNORECASE)
    ]
    named = [i for i in named if not any(
        j != i and names[i].lower() in names[j].lower() for j in named)]
    hits.update(named)

    return options[next(iter(hits))] if len(hits) == 1 else None


def answers(comments: list[dict], bot_login: str | None) -> list[dict]:
    """Each owner comment that follows a fleet proposal, oldest first, as {at, body, author,
    decision, option}: `option` is the DecisionOption the comment names in the newest proposal before it
    (a bare affirmation takes the recommended one), else None. `comments` is oldest first."""
    out: list[dict] = []
    seen = False
    proposal = None
    for c in comments:
        if is_proposal(c, bot_login):
            seen = True
            proposal = parse_decision_options(re.sub(r"\n*\(via [^)\n]*\)\s*$", "", c.get("body") or ""))
            continue
        if not seen or not is_owner_comment(c, bot_login):
            continue
        reply = c.get("body") or ""
        option = match_option(reply, proposal.options) if proposal else None
        if proposal and option is None:
            from consumer.epic import is_epic_acceptance  # lazy: epic imports this module

            recommended = [o for o in proposal.options if o.recommended]
            if is_epic_acceptance(reply) and len(recommended) == 1:
                option = recommended[0]
        out.append({"at": c.get("createdAt") or "", "body": reply,
                    "author": (c.get("author") or {}).get("login") or "",
                    "decision": proposal.decision if proposal else "", "option": option})
    return out


def resolve_decision(comments: list[dict], bot_login: str | None) -> tuple[DecisionOption, str] | None:
    """(chosen option, decision statement) for the owner's newest answer, or None when it names no option."""
    given = answers(comments, bot_login)
    if not given or given[-1]["option"] is None:
        return None
    return given[-1]["option"], given[-1]["decision"]


def format_answer(answer: dict) -> str:
    option = answer.get("option")
    line = f"- {answer.get('at') or ''} @{answer.get('author') or 'owner'}: {(answer.get('body') or '').strip()}"
    if answer.get("decision"):
        line += f"\n  Answering the decision: {answer['decision']}"
    if option is not None:
        text = option.body.replace(RECOMMENDED_MARKER, "").strip()
        line += f"\n  Chosen option: {option.name}\n" + "\n".join(f"    {t}" for t in text.splitlines())
    return line
