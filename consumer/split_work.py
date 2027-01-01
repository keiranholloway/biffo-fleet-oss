"""An issue too large for one implementer run is split into ordered issues, once (#1353).

The implementer has a fixed wall-clock limit and an all-or-nothing verdict, so work that does not fit one run used to
fail, twice, and end as a fleet fault with the split the agent proposed left in a transcript. Now it ends its message
with `### Part` blocks and COULD_NOT_COMPLETE, and this module files them as issues of the same repo. The original
waits for all of them, then the closer checks it against its own Done-when, so nothing the split missed is lost.

Bounded: 2 to MAX_PARTS parts, each needing only earlier ones; a part is never split again; and an issue the closer
re-queued with gaps is not offered a split (its work is the gap list).
"""
from __future__ import annotations

import re

from consumer import fences, pool
from consumer.branding import PRODUCT_NAME
from consumer.reads import COULD_NOT_READ
from consumer.transition import Item

MIN_PARTS, MAX_PARTS = 2, 6
_HEADER = re.compile(r"^### Part[^\S\n]*$", re.MULTILINE)
_END = re.compile(r"^(?:#{1,3} |VERDICT:)", re.MULTILINE)
# The fleet's own blocks that may follow the last part. Any other heading would cut a part short.
_AFTER_PARTS = re.compile(r"### (?:PR title|Instances of this cause|Out-of-scope blocker|Blocked by|Could not run tests)\s*$")
_NEEDS = re.compile(r"^Needs:\s*(.*)$", re.IGNORECASE)
_PART_LINE = re.compile(r"^Part \d+ of \d+ the fleet split from https://github\.com/\S+/issues/\d+\.", re.MULTILINE)
PARTS_PREFIX = "This was too large for one run, so it is split into these issues. It waits on them, then is checked itself:"


def is_part(issue_body: str) -> bool:
    return bool(_PART_LINE.search(issue_body or ""))


def brief(issue_body: str, minutes: int) -> str:
    """How to split, for the implementer's brief; "" on an issue that is itself a part."""
    if is_part(issue_body):
        return ""
    return (
        f"\n\nYou have about {minutes} minutes. Judge the size first. If the issue is clear but is honestly too large to "
        "finish and verify in that time, change nothing and split it: end your message with one block per part, in "
        f"build order ({MIN_PARTS} to {MAX_PARTS} parts), and return COULD_NOT_COMPLETE:\n\n"
        "### Part\n"
        "<a short, specific title>\n"
        "Needs: <the numbers of the earlier parts it builds on, e.g. `1, 2`, or `none`>\n"
        "<what to do, and its own `Done when` list, with no headings>\n\n"
        "Each part must fit one run, pass CI on its own, and read without this issue: whoever builds it sees only its "
        "text. Together they must cover everything this issue asks for. The fleet files them and this issue waits on "
        "them. A part cannot be split again. Never split to avoid a decision, a blocker or a failing test."
    )


def parse_parts(text: str) -> list[tuple[str, list[int], str]] | str | None:
    """The `### Part` blocks as (title, needed part numbers, body); None when there is none; a message saying what is
    wrong when they cannot be filed as they are (nothing is filed then)."""
    parts: list[tuple[str, list[int], str]] = []
    headers, paired = fences.headers_outside(_HEADER, text or "")
    if not paired:
        return ("a `### Part` line is inside a code block, and the fences around it do not pair up: close every fenced "
                "block inside its own part, with a longer outer fence around a nested one")
    if not headers:
        if len(_HEADER.findall(text or "")) < MIN_PARTS:
            return None
        return "every `### Part` block is inside a code block: write the parts outside it"
    if not MIN_PARTS <= len(headers) <= MAX_PARTS:
        return f"{len(headers)} `### Part` block(s): a split has {MIN_PARTS} to {MAX_PARTS}"
    for number, header in enumerate(headers, start=1):
        last = number == len(headers)
        rest = text[header.end():len(text) if last else headers[number].start()]
        end = _END.search(fences.mask(rest))
        if end:
            cut, *after = [line.strip() for line in rest[end.start():].strip().splitlines()]
            if cut.startswith("#"):
                if not (last and _AFTER_PARTS.match(cut)):
                    return (f"part {number} would be cut short at the heading `{cut}`: a part has no headings, and "
                            "code with `#` comments goes in a closed fenced block")
            else:  # a verdict line: only the message's own, after the last part, ends it
                more = next((line for line in after if line), "")
                if not last or (more and not _AFTER_PARTS.match(more)):
                    return (f"part {number} would be cut short at the line `{cut}`: in a part, a `VERDICT:` line goes "
                            "in a closed fenced block")
            rest = rest[:end.start()]
        lines = rest.strip().splitlines()
        needs = _NEEDS.match(lines[1].strip()) if len(lines) > 2 else None
        body = "\n".join(lines[2:]).strip()
        if not needs or not body:
            return f"part {number} is not a title, a `Needs:` line and a description"
        value = needs.group(1).strip().strip("`").lower()
        if value != "none" and not re.fullmatch(r"\d+(?:\s*,\s*\d+)*", value):
            return f"part {number}'s `Needs:` is neither `none` nor part numbers"
        wanted = [] if value == "none" else sorted({int(n) for n in value.split(",")})
        if any(not 1 <= n < number for n in wanted):
            return f"part {number} needs a part that is not an earlier one"
        parts.append((lines[0].strip(), wanted, body))
    if len({title.casefold() for title, _, _ in parts}) != len(parts):
        return "two parts have the same title"
    return parts


def file_parts(repo: str, number: int, parts: list[tuple[str, list[int], str]]) -> tuple[list[str], str]:
    """Files each part as an issue of `repo`, a needed part becoming its recorded wait. A part already open from an
    earlier delivery is reused. Returns (refs, "") or (the refs filed so far, what failed)."""
    from consumer import cross_repo, waiting
    from consumer.prosecutor_remaining_scope import (
        find_existing_fork,
        fork_marker,
        remainder_hash,
    )

    source = f"https://github.com/{repo}/issues/{number}"
    refs: list[str] = []
    for position, (title, needs, body) in enumerate(parts, start=1):
        digest = remainder_hash(title, body)
        found = find_existing_fork(repo, title, digest)
        if found is COULD_NOT_READ:  # not "not filed yet"
            pool.defer(f"{repo}#{number}: its open issues could not be read", pool.RecordUnread)
        if found == number:
            return refs, f"part {position} has this issue's own title"
        needed = [refs[n - 1] for n in needs]
        if found is None:
            # The dependencies are in the text too: its `opened` event can arrive before the wait is recorded.
            depends = f"Depends-on: {', '.join(needed)}\n\n" if needed else ""
            found = cross_repo.file_cross_repo_issue(repo, number, repo, title, (
                f"{depends}{body}\n\nPart {position} of {len(parts)} the fleet split from {source}. "
                f"Build only this part.\n\n{fork_marker(number, digest)}"))
            if found is None:
                return refs, f"part {position} ({title}) could not be filed"
        ref = f"{repo}#{found}"
        if needed and not waiting.wait_or_keep(Item(repo, found), needed, f"part {position} of {repo}#{number}"):
            return [*refs, ref], f"the wait of {ref} on {', '.join(needed)} cannot be recorded"
        refs.append(ref)
    return refs, ""


def route(repo: str, number: int, issue_body: str, full_text: str) -> tuple[str | None, str]:
    """(outcome, "") when the implementer's split was taken; (None, why it was refused) when it cannot be; (None, "")
    when there is none. After a filing failure the issue is a fleet fault, with what was filed in its evidence."""
    from consumer import cross_repo, waiting
    from consumer.closure import _fleet_step_failed

    parts = parse_parts(full_text)
    if parts is None:
        return None, ""
    if is_part(issue_body):
        return None, "this issue is already one part of a split, and a part is not split again"
    if isinstance(parts, str):
        return None, parts
    refs, failed = file_parts(repo, number, parts)
    refusals: list[str] = []
    if not failed and not waiting.wait_or_keep(Item(repo, number), refs, waiting.CLOSER_PENDING_REASON,
                                               on_refusal=refusals.append, until_closed=True):
        failed = f"the wait on the parts cannot be recorded: {refusals[0] if refusals else 'unknown'}"
    if failed:
        return "COULD_NOT_COMPLETE: " + _fleet_step_failed(
            repo, number, "NOT_CLOSE", "splitting an issue too large for one run failed",
            f"{failed}. Filed so far: {', '.join(refs) or 'none'}.\n\n{full_text}"), ""
    cross_repo.post_issue_comment(repo, number, PARTS_PREFIX + "\n\n" + "\n".join(f"- {r}" for r in refs)
                                  + f"\n\n(via {PRODUCT_NAME}'s implementer)")
    return f"COULD_NOT_COMPLETE: too large for one run, split into {', '.join(refs)}, waiting on them", ""
