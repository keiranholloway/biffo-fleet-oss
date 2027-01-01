"""Pure helpers for post-merge ("live") verification. No I/O, nothing dispatched.

1. classify_issue_body(): reads a linked issue's body and reports whether it has live
   done-when items and/or a `### Verified after merge` list (see implement.POST_MERGE_HEADING).
2. format_record() / parse_record(): the structured evidence comment the verifier writes,
   with a per-item pass/fail/unverifiable/unjudgeable marker. parse_record(format_record(x)) == x.
   `unverifiable` is "tried, and not observed yet"; `unjudgeable` is "this verifier has no way to judge the item",
   which the closer may meet with its own quoted evidence (unquoted_items()).
"""
import re
from dataclasses import dataclass, field

from consumer.plan_preamble import without_shared_preamble

POST_MERGE_HEADING = "### Verified after merge"
RECORD_MARKER = "<!-- biffo-verification-record v1 -->"

NONE = "none"
LIVE = "live"
VERIFIED_AFTER_MERGE = "verified_after_merge"

PASS = "pass"
FAIL = "fail"
UNVERIFIABLE = "unverifiable"
UNJUDGEABLE = "unjudgeable"
STATUSES = (PASS, FAIL, UNVERIFIABLE, UNJUDGEABLE)

_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
# A Done-when section written as a plain line, not a markdown heading: "Done when (pre-merge):" and "Verified after
# merge (fleet-owned): on dev, end to end as a founder. ..." (the plugin-plan template's form). When
# neither parsed, so its after-merge check produced no items, the verifier was
# never dispatched and the closer's UNVERIFIED went to needs-human. Only the bare label, optionally with one
# parenthetical, then a colon: a sentence that merely starts "Done when ..." is not a heading. Text after the colon is
# the section's first item.
_PLAIN_HEADING_RE = re.compile(
    r"^\s{0,3}(?:\*\*|__)?\s*((?:done[\s-]*when|verified after merge)(?:\s*\([^)\n]{0,40}\))?)\s*:\s*(?:\*\*|__)?\s*(.*?)\s*$",
    re.I,
)
_POST_MERGE_RE = re.compile(r"^\s{0,3}#{0,6}\s*verified after merge\b", re.I)
_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\[([ xX])\]\s+)?(.*\S)\s*$")
_DONE_WHEN_RE = re.compile(r"done[\s-]*when", re.I)
# A Done-when item is live when it needs the deployed system. The environment words decide; the bare adjective "live"
# counts only when the item is not a code test. For example "a Regional HQ caller gets
# `units_active` equal to only their region's live active units" (a real-Postgres test in the repo) was once picked
# as live for its adjective, while "Dev click-through as HQ Admin on the tenant Overview" was missed, so the verifier
# checked a test and the closer could never confirm the click-through.
_ENV_RE = re.compile(
    r"\bin prod(?:uction)?\b|\bdeployed\b|\bafter (?:the )?(?:merge|deploy|release)\b"
    r"|\bpost[- ]?(?:merge|deploy)\b|\bon a (?:real|running)\b"
    r"|\b(?:on|against|in) (?:the )?(?:dev|staging|prod)\b|\bclick[- ]?through\b"
    r"|\bdev\.[a-z0-9-]+\.[a-z]{2,}",
    re.I,
)
_LIVE_WORD_RE = re.compile(r"\blive\b", re.I)
# A test that runs in the repo never runs on dev, whatever the item says about where its data came from.
_REPO_TEST_RE = re.compile(r"\breal[- ]postgres test\b|\bunit test\b|\bin this repo\b", re.I)
# A named test or spec: code, unless an environment word says it runs against the deployed system.
_NAMED_TEST_RE = re.compile(r"\btest_\w+|\w\.(?:test|spec)\.\w+|\w_test\.py\b", re.I)


def is_live_item(text: str) -> bool:
    """True when the Done-when item needs the deployed system: an environment word (on dev, a click-through, a
    dev hostname, after the deploy), or the word "live" in an item that names no test. An in-repo test
    (a unit or real-Postgres test, "in this repo") is never live."""
    if _REPO_TEST_RE.search(text):
        return False
    return bool(_ENV_RE.search(text) or (_LIVE_WORD_RE.search(text) and not _NAMED_TEST_RE.search(text)))


@dataclass(frozen=True)
class Classification:
    kind: str  # VERIFIED_AFTER_MERGE if that list exists, else LIVE if live items, else NONE
    live_items: tuple = ()
    post_merge_items: tuple = ()

    @property
    def has_live_items(self) -> bool:
        return bool(self.live_items)

    @property
    def has_post_merge_list(self) -> bool:
        return bool(self.post_merge_items)


def _is_post_merge(heading) -> bool:
    """True for a `### Verified after merge` heading, with or without a parenthetical, as a heading or a plain line."""
    return heading is not None and bool(_POST_MERGE_RE.match(heading))


def _sections(body: str):
    """Yield (heading_text_or_None, lines) for each section: a markdown heading, or a plain-line Done-when /
    Verified-after-merge label (_PLAIN_HEADING_RE), whose same-line text becomes the section's first item."""
    heading, lines = None, []
    in_fence = False
    for line in body.splitlines():
        if line.strip().startswith(("```", "~~~")):
            in_fence = not in_fence
        m = None if in_fence else _HEADING_RE.match(line)
        plain = None if in_fence or m else _PLAIN_HEADING_RE.match(line)
        if m:
            yield heading, lines
            heading, lines = line.strip(), []
        elif plain:
            yield heading, lines
            heading, lines = plain.group(1).strip(), ([f"- {plain.group(2)}"] if plain.group(2) else [])
        else:
            lines.append(line)
    yield heading, lines


def _items(lines):
    """(text, checked) for each list item; continuation lines are joined on."""
    out = []
    for line in lines:
        m = _ITEM_RE.match(line)
        if m:
            out.append([m.group(2).strip(), (m.group(1) or "").lower() == "x"])
        elif out and line.strip() and line.startswith((" ", "\t")):
            out[-1][0] += " " + line.strip()
    return [(t, c) for t, c in out]


def classify_issue_body(body) -> Classification:
    """Never raises: None / non-str / malformed input classifies as NONE."""
    if not isinstance(body, str) or not body.strip():
        return Classification(NONE)
    live, post = [], []
    for heading, lines in _sections(body.replace("\r\n", "\n").replace("\r", "\n")):
        if heading is None:
            continue
        if _is_post_merge(heading):
            post += [t for t, _ in _items(lines)]
        elif _DONE_WHEN_RE.search(heading):
            live += [t for t, checked in _items(lines) if not checked and is_live_item(t)]
    kind = VERIFIED_AFTER_MERGE if post else LIVE if live else NONE
    return Classification(kind, tuple(live), tuple(post))


def live_lines(body, limit: int = 5) -> tuple:
    """The body's own lines that ask for the deployed system (is_live_item), for an issue whose Done-when did not parse
    into items: the closer's UNVERIFIED then still hands the verifier something concrete. Markup and list markers are
    stripped; at most `limit` lines, each cut to 400 characters. Never raises."""
    if not isinstance(body, str):
        return ()
    out, in_fence = [], False
    body = without_shared_preamble(body)
    for line in body.replace("\r\n", "\n").replace("\r", "\n").splitlines():
        if line.strip().startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        text = re.sub(r"^\s*(?:#{1,6}|[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?", "", line).strip()
        if in_fence or not text or not is_live_item(text):
            continue
        out.append(text[:400])
        if len(out) >= limit:
            break
    return tuple(out)


def has_done_when_section(body) -> bool:
    """True when the body has a heading mentioning "done when". Never raises."""
    if not isinstance(body, str):
        return False
    return any(h is not None and _DONE_WHEN_RE.search(h)
               for h, _ in _sections(body.replace("\r\n", "\n").replace("\r", "\n")))


def is_live_only(body) -> bool:
    """True when the body's Done-when list has unchecked live items and NO unchecked
    non-live (code) item, i.e. the only remaining work is a live run / post-merge
    observation. Never raises; anything unparseable is False (the triage agent decides)."""
    if not isinstance(body, str) or not body.strip():
        return False
    live, code = 0, 0
    for heading, lines in _sections(body.replace("\r\n", "\n").replace("\r", "\n")):
        if heading is not None and _DONE_WHEN_RE.search(heading):
            for text, checked in _items(lines):
                if checked:
                    continue
                if is_live_item(text):
                    live += 1
                else:
                    code += 1
    return live > 0 and code == 0


_E2E_RE = re.compile(r"\be2e\b|\bend[- ]to[- ]end\b|\blive (?:acceptance|run|e2e)\b|\bacceptance run\b", re.I)


def needs_live_retriage(title, body) -> bool:
    """True when a ready issue should pass triage before the implementer is claimed: it has no
    Done-when section, any unchecked Done-when item is live-flavoured, or the title/body
    mentions an E2E / live acceptance run. Catches mixed-wording bodies (e.g. "issue closed"
    next to "A live E2E run ... passes") that is_live_only misses. Never raises."""
    if not has_done_when_section(body):
        return True
    if isinstance(body, str):
        for heading, lines in _sections(body.replace("\r\n", "\n").replace("\r", "\n")):
            if heading is not None and _DONE_WHEN_RE.search(heading):
                if any(not c and is_live_item(t) for t, c in _items(lines)):
                    return True
    return any(isinstance(x, str) and _E2E_RE.search(x) for x in (title, without_shared_preamble(body)))


@dataclass(frozen=True)
class ItemResult:
    item: str
    status: str
    evidence: str = ""

    def __post_init__(self):
        if self.status not in STATUSES:
            raise ValueError(f"status must be one of {STATUSES}, got {self.status!r}")


@dataclass(frozen=True)
class VerificationRecord:
    results: tuple = field(default_factory=tuple)

    @property
    def overall(self) -> str:
        """fail if any fail; else unverifiable if any is unverifiable or unjudgeable (or none); else pass."""
        statuses = {r.status for r in self.results}
        if FAIL in statuses:
            return FAIL
        if statuses & {UNVERIFIABLE, UNJUDGEABLE} or not statuses:
            return UNVERIFIABLE
        return PASS


def _one_line(s: str) -> str:
    return " ".join(str(s).split())


def format_record(record: VerificationRecord) -> str:
    lines = [RECORD_MARKER, "### Verification record", ""]
    for r in record.results:
        lines.append(f"- [{r.status}] {_one_line(r.item)}")
        if r.evidence.strip():
            lines.append(f"  - evidence: {_one_line(r.evidence)}")
    return "\n".join(lines) + "\n"


_RESULT_RE = re.compile(r"^- \[(pass|fail|unverifiable|unjudgeable)\] (.+)$")
_EVIDENCE_RE = re.compile(r"^  - evidence: (.*)$")
# A line that reads as a result or its evidence, however it is written (`- [FAIL] x`, `1. **[fail]** x`).
_RESULT_LIKE_RE = re.compile(
    r"^[\s>|#*_`+-]*(?:\d+[.)][\s*_`]*)?\[\s*(?:pass|fail|unverifiable|unjudgeable)|^\s*[-*+]\s+evidence\s*:", re.I)


def parse_record(text):
    """Returns a VerificationRecord, or None if text is not a verification record
    (missing marker, non-str, or a malformed result line)."""
    if not isinstance(text, str):
        return None
    lines = text.replace("\r\n", "\n").split("\n")
    try:
        start = next(i for i, l in enumerate(lines) if l.strip() == RECORD_MARKER)
    except StopIteration:
        return None
    results = []
    for line in lines[start + 1:]:
        if not line.strip() or line.startswith("#"):
            continue
        m = _RESULT_RE.match(line)
        if m:
            results.append(ItemResult(m.group(2), m.group(1)))
            continue
        e = _EVIDENCE_RE.match(line)
        if e and results:
            last = results[-1]
            results[-1] = ItemResult(last.item, last.status, e.group(1))
            continue
        return None
    return VerificationRecord(tuple(results))


def record_in(text, reject_cut: bool = False) -> VerificationRecord | None:
    """The last verification record inside a longer text (a closer's extra evidence), which may be preceded and
    followed by other prose: its result lines are read up to the first line that is not part of it. The marker counts
    only as a whole line. None when the text holds no record with a result, or, with `reject_cut`, when a result or
    evidence line follows the line the reading stopped at: that record would be passed on without it."""
    if not isinstance(text, str):
        return None
    lines = text.replace("\r\n", "\n").split("\n")
    starts = [i for i, line in enumerate(lines) if line.strip() == RECORD_MARKER]
    if not starts:
        return None
    rest = lines[starts[-1] + 1:]
    end = next((i for i, line in enumerate(rest)
                if line.strip() and not (line.startswith("### Verification record") or _RESULT_RE.match(line)
                                         or _EVIDENCE_RE.match(line))), len(rest))
    if reject_cut and any(_RESULT_LIKE_RE.match(line) for line in rest[end:]):
        return None
    record = parse_record("\n".join([RECORD_MARKER, *rest[:end]]))
    return record if record is not None and record.results else None


OWN_EVIDENCE_HEADING = "### Own evidence"
_OWN_HEADING_RE = re.compile(r"^#{2,4}\s+own evidence\s*$", re.I)
_OWN_SPLIT_RE = re.compile(r"\s(?:--|\u2014|\u2013)\s*evidence\s*:", re.I)
# A quotation: a code span or fence, a quoted string, or a block quote line.
_QUOTE_RE = re.compile(r"```|`[^`\n]+`|\"[^\"\n]{3,}\"|\u201c[^\u201d\n]{3,}\u201d|^\s*>\s*\S", re.M)


def _item_key(text: str) -> str:
    text = re.sub(r"^\s*\[unjudgeable\]\s*", "", text, flags=re.I)
    return " ".join(re.sub(r"[`*\"]", "", text).split()).lower().rstrip(".")


def _own_evidence(full_text: str) -> list[tuple[str, str]]:
    """(item, evidence) of each bullet in the last `### Own evidence` block: `- <item> -- evidence: <text>`, with
    any indented or fenced lines under it."""
    lines = (full_text or "").replace("\r\n", "\n").split("\n")
    starts = [i for i, line in enumerate(lines) if _OWN_HEADING_RE.match(line.strip())]
    if not starts:
        return []
    bullets: list[str] = []
    fenced = False
    for line in lines[starts[-1] + 1:]:
        if not fenced and (line.startswith(("#", "VERDICT:"))):
            break
        if not fenced and re.match(r"^[-*]\s+\S", line):
            bullets.append(line[1:].strip())
        elif bullets:
            bullets[-1] += "\n" + line
        if line.strip().startswith(("```", "~~~")):
            fenced = not fenced
    out = []
    for bullet in bullets:
        parts = _OWN_SPLIT_RE.split(bullet, maxsplit=1)
        if len(parts) == 2:
            out.append((parts[0], parts[1]))
    return out


def unquoted_items(record: VerificationRecord, full_text: str) -> list[str]:
    """The record's `unjudgeable` items for which `full_text` (the closer's result) quotes no direct evidence."""
    quoted = {_item_key(item) for item, evidence in _own_evidence(full_text) if _QUOTE_RE.search(evidence)}
    return [r.item for r in record.results if r.status == UNJUDGEABLE and _item_key(r.item) not in quoted]


def is_live_only_body(body) -> bool:
    """Deterministic guard: True only when the body has a Done-when list whose every
    unchecked item is live and at least one exists, so no code change remains. Anything
    mixed, or without a parseable Done-when list, is False (the implementer path stands).
    Never raises."""
    if not isinstance(body, str) or not body.strip():
        return False
    live = other = 0
    for heading, lines in _sections(body.replace("\r\n", "\n").replace("\r", "\n")):
        if heading is None or not _DONE_WHEN_RE.search(heading):
            continue
        if _is_post_merge(heading):
            continue
        for text, checked in _items(lines):
            if checked:
                continue
            if is_live_item(text):
                live += 1
            else:
                other += 1
    return live > 0 and other == 0
