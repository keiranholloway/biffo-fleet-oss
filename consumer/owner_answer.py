"""What counts as an owner's answer to owner-only remaining scope. A later owner comment is not enough ("bump, any
update?"): it must pick an option of a fleet proposal, or state a decision. Anything not recognised is no answer, which
keeps the issue open."""

from __future__ import annotations

import re

from consumer.decision_reply import answers
from consumer.owner_comments import is_owner_comment, is_stalled_answer

# The explicit decision forms. A clause must be one of them from end to end: searching for "approved" or "close this"
# inside a sentence counted "Nobody has approved this" and "we can't close this".
_OBJECT = r"(?:\s+(?:it|this|that|them|the\s+(?!not\b)[\w-]+))?"
# One word of subject ("Upgrade approved"), never one that negates, asks or wishes.
_SUBJECT = (
    r"(?:(?:the|this|that)\s+)?(?:(?!(?:nobody|none|nothing|never|neither|nor|not|no|hardly|barely|half|has|have|had|is"
    r"|are|was|were|be|been|being|get|gets|got|did|does|do|can|could|should|would|will|may|might|must|if|once|when"
    r"|unless|until|who|what|why|how|anyone|anybody|someone|bump)\b)[\w-]+\s+)?(?:(?:is|was|has\s+been)\s+)?"
)
_FORM = (
    r"(?:yes|no|done)"
    r"|(?:(?:i|we)\s+)?(?:approve|accept|reject|decline)"
    + _OBJECT
    + r"|"
    + _SUBJECT
    + r"(?:approved|accepted|rejected|declined|agreed|wontfix)"
    r"|(?:please\s+)?(?:go\s+ahead|proceed)(?:\s+with" + _OBJECT + r")?"
    r"|(?:i|we)\s+won['\u2019]?t\s+(?:fix|do|upgrade)"
    + _OBJECT
    + r"|won['\u2019]?t\s+(?:fix|do|upgrade)"
    r"|(?:(?:it|this|that)(?:\s+is|['\u2019]s)\s+)?(?:not\s+needed|no\s+need)"
    r"|(?:please\s+)?(?:close|leave|skip|defer)\s+(?:it|this|that|them)(?:\s+as\s+(?:is|done|wontfix|not\s+needed))?"
    r"|(?:please\s+)?close\s+as\s+(?:done|wontfix|not\s+needed)"
    r"|(?:i|we)(?:['\u2019]ve|\s+have)?\s+(?:done|merged|upgraded|applied|rotated|enabled|disabled|removed)"
    + _OBJECT
)
_DECIDED = re.compile(rf"(?:{_FORM})", re.IGNORECASE)
_FILLER = re.compile(r"(?:ok(?:ay)?|please|thanks|thank\s+you)?", re.IGNORECASE)
_CLAUSE = re.compile(r",|\band\b|\s(?:--|\u2014|\u2013|-)\s|\u2014", re.IGNORECASE)
# A reply that names an option while negating or asking ("we can't do option B") picks nothing.
_NEGATED_OR_ASKED = re.compile(
    r"n['\u2019]t\b|\b(?:not|never|nobody|nothing|cannot|cant|dont)\b"
    r"|(?:^|[,.;:!\n])\s*(?:what|who|why|how|when|where|which|has|have|is|are|was|did|does|can|could|should|would|will)\b",
    re.IGNORECASE,
)
# "leave it open" and "don't close this" are no answer: counting one would close the issue the owner wants open.
_KEEP_OPEN = re.compile(
    r"\b(?:don['\u2019]?t|do\s+not)\s+close\b|\b(?:keep|leave)\s+(?:it|this|that|them)\s+open\b",
    re.IGNORECASE,
)
_SENTENCE = re.compile(r"[^.;!?\n]+[?]?")


_APPROVAL = re.compile(
    r"yes|approved?|(?:(?:i|we)\s+)?approved?(?:\s+(?:it|this|that))?"
    r"|(?:(?:it|this|that)(?:\s+is|['\u2019]s)\s+)?approved"
    r"|(?:please\s+)?(?:go\s+ahead|proceed)(?:\s+with\s+(?:it|this|that))?",
    re.IGNORECASE,
)


def states_approval(body: str) -> bool:
    """True when the whole of `body` approves: every sentence is made of approval forms (and thanks) only. Stricter
    than states_decision(), which also accepts rejections: a question, a condition or anything else is no approval."""
    text = re.sub(r"[*`_]", "", body or "")
    if "?" in text:
        return False
    approved = False
    for sentence in _SENTENCE.findall(text):
        clauses = [c.strip(" \t\r>-") for c in _CLAUSE.split(sentence.strip(" \t\r>-"))]
        for clause in filter(None, clauses):
            if _APPROVAL.fullmatch(clause):
                approved = True
            elif not _FILLER.fullmatch(clause):
                return False
    return approved


def states_decision(body: str) -> bool:
    """True when one sentence of `body` that is no question is made of explicit decision forms and nothing else."""
    if _KEEP_OPEN.search(body or ""):
        return False
    for sentence in _SENTENCE.findall(body or ""):
        text = re.sub(r"[*`_]", "", sentence).strip(" \t>-")
        if text.endswith("?"):
            continue
        clauses = [c.strip() for c in _CLAUSE.split(text)]
        decided = [c for c in clauses if _DECIDED.fullmatch(c)]
        if decided and all(c in decided or _FILLER.fullmatch(c) for c in clauses):
            return True
    return False


def _picks(reply: str, option_name: str) -> bool:
    """False when what `reply` says besides the option's own name negates or asks."""
    rest = re.sub(
        re.escape(option_name), "", re.sub(r"[*`_]", "", reply), flags=re.IGNORECASE
    )
    return not _NEGATED_OR_ASKED.search(rest.strip())


def answered_at(comments: list[dict], bot_login: str | None) -> str:
    """The createdAt of the newest owner comment that answers; "" when none does. `comments` is oldest first."""
    picked = [
        a["at"]
        for a in answers(comments, bot_login)
        if a["option"] is not None
        and _picks(a["body"], a["option"].name)
        and not a["body"].rstrip().endswith("?")
        and not is_stalled_answer(a)
        and not _KEEP_OPEN.search(a["body"])
    ]
    stated = [
        c.get("createdAt") or ""
        for c in comments
        if is_owner_comment(c, bot_login)
        and not is_stalled_answer(c)
        and states_decision(c.get("body") or "")
    ]
    return max(picked + stated, default="")
