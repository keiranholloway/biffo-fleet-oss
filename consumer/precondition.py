"""A failure verdict waits on its precondition, never a bare needs-human (ADR-0020 §1, §3).

Every agent that can fail returns its precondition in one shared block:

    ### Blocked by
    Condition: item(owner/repo#N) | event(check_suite, <sha>) | check(<primitive>, <args>) | gap: <title>

(the older form, a bare `owner/repo#N` under the heading, is still read as `item(...)`; an
`### Out-of-scope blocker` block maps onto `gap: <its title>`).

`resolve()` is the order routes.apply_route() runs for each `human=FAILURE` route:

1. the named condition  -> WAITING on it;
2. a missing capability -> WAITING(item: <fleet-gap issue>), filed or reused through
   capability_gap.file_capability_gap(): a gap the agent named, or a refusal whose evidence repeats;
3. a still-running check suite on the PR head -> WAITING(event: check_suite, <head>);
4. none applies -> None: the caller writes `needs-human` as a DECISION (escalate.fail).

A retry is allowed only with evidence the failed attempt lacked: `fingerprint()` of each attempt's evidence is
kept in the item's record (`evidence`), and `is_repeat()` is true for a matching one. `reroute_needs_human()`
runs once at startup over the open `needs-human` items that carry no DECISION options.
"""
from __future__ import annotations

import hashlib
import re
from typing import NamedTuple

from consumer import fences, pool
from consumer.branding import PRODUCT_NAME
from consumer.owner_comments import trusted_comments, with_comments
from consumer.reads import COULD_NOT_READ
from consumer.transition import Item


def log(msg: str) -> None:
    print(msg, flush=True)


class Condition(NamedTuple):
    kind: str  # "item" | "event" | "check" | "gap"
    value: object  # (repo, number) | (type, match) | (primitive, args) | the gap's title


BRIEF = (
    "\n\nIf you cannot finish because of something that is not met yet, name it in one block, so the fleet waits on "
    "it instead of stopping:\n\n"
    "### Blocked by\n"
    "Condition: item(<owner/repo#N>) | event(check_suite, <sha>) | check(<primitive>, <args>) | gap: <title>\n\n"
    "`item` is another open issue or PR, `event` a check suite still running on a commit, `check` a bounded check "
    "from the fleet's list (`check(time_reached, <ISO-8601 UTC time>)` for a scheduled run not due yet), "
    "`gap: <title>` a capability the fleet lacks."
)

_BLOCK = re.compile(r"^#{2,4}[ \t]*Blocked by[ \t]*$", re.MULTILINE | re.IGNORECASE)
_OOS_BLOCK = re.compile(r"^#{2,4}[ \t]*Out-of-scope blocker[ \t]*$", re.MULTILINE | re.IGNORECASE)
_CONDITION_LINE = re.compile(r"^[ \t]*[-*]?[ \t]*Condition:[ \t]*`?(.+?)`?[ \t]*$", re.MULTILINE | re.IGNORECASE)
_BARE_ITEM = re.compile(r"^[ \t]*`?([\w.-]+/[\w.-]+)#(\d+)`?[ \t]*$", re.MULTILINE)
_ITEM = re.compile(r"^item\(\s*([\w.-]+/[\w.-]+)#(\d+)\s*\)$", re.IGNORECASE)
_EVENT = re.compile(r"^event\(\s*(\w+)\s*,\s*([0-9a-fA-F]{7,40})\s*\)$")
_CHECK = re.compile(r"^check\(\s*(\w+)((?:\s*,\s*[^,()]+)*)\s*\)$")
_GAP = re.compile(r"^gap:\s*(\S.*)$", re.IGNORECASE)
_NEXT_HEADING = re.compile(r"^#{1,4}[ \t]+\S", re.MULTILINE)


def parse_condition_text(text: str) -> Condition | None:
    text = (text or "").strip()
    if m := _ITEM.match(text):
        return Condition("item", (m.group(1), int(m.group(2))))
    if m := _EVENT.match(text):
        return Condition("event", (m.group(1).lower(), m.group(2).lower()))
    if m := _CHECK.match(text):
        args = tuple(a.strip() for a in m.group(2).split(",") if a.strip())
        return Condition("check", (m.group(1), args))
    if m := _GAP.match(text):
        return Condition("gap", m.group(1).strip()[:200])
    return None


def parse_blocked(text: str | None) -> Condition | None:
    """The condition of the last `### Blocked by` block that names one, or None."""
    text = text or ""
    blocks = list(_BLOCK.finditer(text))
    for header in reversed(blocks):
        body = fences.block_after(header, _NEXT_HEADING)
        if m := _CONDITION_LINE.search(body):
            cond = parse_condition_text(m.group(1))
            if cond:
                return cond
        if m := _BARE_ITEM.search(body):
            return Condition("item", (m.group(1), int(m.group(2))))
    return None


def parse(text: str | None) -> Condition | None:
    """The condition an agent's message names, or None. The last `### Blocked by` block counts; failing that, the
    first `### Out-of-scope blocker` block maps to `gap: <its title line>`."""
    text = text or ""
    if cond := parse_blocked(text):
        return cond
    oos = _OOS_BLOCK.search(text)
    if oos:
        title = next((ln.strip() for ln in text[oos.end():].splitlines() if ln.strip()), "")
        title = re.sub(r"^[<`]+|[>`]+$", "", title).strip()
        if title:
            return Condition("gap", title[:200])
    return None


def format_condition(cond: Condition) -> str:
    """`cond` as parse_condition_text() reads it."""
    if cond.kind == "item":
        return f"item({cond.value[0]}#{cond.value[1]})"
    if cond.kind == "event":
        return f"event({cond.value[0]}, {cond.value[1]})"
    if cond.kind == "check":
        return f"check({', '.join((cond.value[0], *cond.value[1]))})"
    return f"gap: {cond.value}"


# The line that marks a verifier's condition in the evidence the closer reads, apart from any other block there.
_VERIFIER_LEAD = "The verifier's precondition:"


def verifier_section(verifier_text: str | None) -> str:
    """The verifier's `### Blocked by` condition, to carry beside its re-formatted record. "" when it named none."""
    cond = parse_blocked(verifier_text)
    return f"\n\n{_VERIFIER_LEAD}\n### Blocked by\nCondition: {format_condition(cond)}" if cond else ""


def from_verifier_section(evidence: str | None) -> Condition | None:
    """The condition of the last verifier_section() in `evidence`, or None."""
    _, lead, rest = (evidence or "").rpartition(_VERIFIER_LEAD)
    return parse_blocked("\n".join(rest.strip().splitlines()[:2])) if lead else None


# ------------------------------------------------------------------ evidence

_IDENT = re.compile(r"(?:^|\s)(?:FAILED|ERROR|✗|✖|×|\[FAILED\])\s+([\w./\\-]+(?:::[\w\[\].-]+)+|[\w./-]+\.py)", re.MULTILINE)
_VITEST_FAIL = re.compile(
    r"^[ \t]*FAIL[ \t]+([\w@.\\/-]+\.(?:test|spec)\.[cm]?[jt]sx?(?:[ \t]+>[ \t]+[^\n]+?)*)(?:[ \t]+\d+m?s)?[ \t]*$",
    re.MULTILINE)
_VITEST_CROSS = re.compile(r"^[ \t]*×[ \t]+([^\n]+?)[ \t]+\d+m?s[ \t]*$", re.MULTILINE)
_HASH = re.compile(r"\b(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b", re.IGNORECASE)
_DIGITS = re.compile(r"\d+")


def failing_identifiers(text: str | None, limit: int = 12) -> list[str]:
    """The failing test identifiers a pre-push refusal's output names (pytest `FAILED path::test`, unittest
    `FAIL: test (module.Class)`), in order, de-duplicated."""
    out: list[str] = []
    for m in _IDENT.finditer(text or ""):
        out.append(m.group(1).strip())
    for m in _VITEST_FAIL.finditer(text or ""):  # vitest `FAIL  a.test.ts > suite > test`
        out.append(re.sub(r"\s+", " ", m.group(1)).strip())
    block = re.search(r"^Failing tests[^\n]*:[ \t]*\n((?:[ \t]*- [^\n]+\n?)+)", text or "", re.MULTILINE)
    if block:  # the identifiers a re-run of the failed check named (consumer/refused_work.py)
        out.extend(ln.strip()[2:].strip() for ln in block.group(1).splitlines() if ln.strip().startswith("- "))
    for m in _VITEST_CROSS.finditer(text or ""):  # vitest `× suite > test 3ms`
        out.append(re.sub(r"\s+", " ", m.group(1)).strip())
    for line in (text or "").splitlines():
        if re.match(r"^\s*(FAIL|ERROR):\s", line):
            if m := re.search(r"(test\w*) \(([\w.]+)\)", line):
                out.append(f"{m.group(2)}.{m.group(1)}")
    seen: list[str] = []
    for ident in out:
        if ident not in seen:
            seen.append(ident)
    return seen[:limit]


def fingerprint(evidence: str | None) -> str:
    """A stable digest of an attempt's evidence: its failing identifiers when it names any, else its text with
    hashes, numbers and whitespace removed (a changed run id, a timestamp or a line count is not new evidence)."""
    ids = failing_identifiers(evidence)
    basis = "ids:" + "\n".join(sorted(ids)) if ids else "text:" + re.sub(
        r"\s+", " ", _DIGITS.sub("", _HASH.sub("", (evidence or "").strip().lower())))
    return hashlib.sha256(basis.encode()).hexdigest()[:16]


def is_repeat(item: Item, agent: str, evidence: str) -> bool:
    """True when the item's record holds the same agent's failed attempt with this evidence fingerprint: a retry
    now carries nothing the failed attempt lacked."""
    try:
        from consumer import waiting

        rec = waiting.as_unknown(waiting.find_record(item)[1]) or {}
        prior = rec.get("evidence") or {}
        return prior.get("agent") == agent and prior.get("fingerprint") == fingerprint(evidence)
    except Exception:  # noqa: BLE001 -- an unreadable record is not a known repeat
        return False


def record_evidence(item: Item, agent: str, evidence: str) -> None:
    try:
        from consumer import retry, waiting
        from consumer.escalate import _now

        retry.drop_kept(item, lambda w: "evidence" in (w.get("changes") or {}))  # the newest evidence is the one
        waiting.keep_record(item, evidence={"agent": agent, "fingerprint": fingerprint(evidence), "at": _now()})
    except Exception as e:  # noqa: BLE001
        log(f"precondition: could not record the evidence of {item.repo}#{item.number}: {e!r}")


# ------------------------------------------------------------------ resolution

def _suite_running(repo: str, sha: str):
    """True when one of the commit's check suites with check runs has not completed. COULD_NOT_READ when the suites
    could not be read: never "not running", which parks the item over a suite that is still going."""
    from consumer import waiting

    data = waiting._gh_json(repo, ["api", f"repos/{repo}/commits/{sha}/check-suites"])
    if not isinstance(data, dict) or not isinstance(data.get("check_suites"), list):
        return COULD_NOT_READ
    return any(str(s.get("status") or "").lower() != "completed"
               for s in data["check_suites"] if isinstance(s, dict) and s.get("latest_check_runs_count") != 0)


def gap_title(agent: str, outcome: str, detail: str) -> str:
    ids = failing_identifiers(detail)
    if ids:
        what = ", ".join(sorted(ids)[:5])
    else:
        what = re.sub(r"\s+", " ", _DIGITS.sub("", _HASH.sub("", next(
            (ln.strip() for ln in (detail or "").splitlines() if ln.strip()), f"{agent} {outcome}"))))[:80].strip(" :-")
    return f"FLEET FAULT (Standard): {agent} {outcome} twice on the same evidence: {what}"[:200]


def _file_gap(item: Item, title: str, detail: str) -> int | None:
    from consumer import capability_gap
    from consumer.capability_gap import CAPABILITY_MARKER

    body = (f"{CAPABILITY_MARKER}\n\nThe fleet cannot take this step and the same evidence came back twice, so "
            "running it again changes nothing. This is a gap in the fleet, not a choice for the owner; items "
            "hitting it wait on this issue and are released when it closes.\n\n"
            f"### Evidence\n```\n{(detail or '').strip()[:4000] or '(none)'}\n```\n\n"
            "### Done-when\n- [ ] The step that failed completes on the evidence above")
    return capability_gap.file_capability_gap(
        title, body, instance=f"{item.repo}#{item.number}", prediction="waits on this until it closes")


def _wait(item: Item, reason: str, **kw) -> bool:
    from consumer import waiting

    refusals: list[str] = []
    ok = waiting.wait_or_keep(item, kw.pop("targets", []), reason, on_refusal=refusals.append, **kw)
    if refusals:
        log(f"precondition: {item.repo}#{item.number} wait refused: {refusals[0]}")
    return bool(ok) and not refusals


def wait_for_closer(item: Item, cond: Condition, detail: str = "") -> str | None:
    """An issue whose closure check could not verify it, and an agent of that check named `cond`: it waits on it, and
    the closer (not the implementer, as after resolve()'s wait) runs again once it is met. Returns what it waits on;
    None when there is nothing to wait for (a closed item, a met or refused check, an event, which only a PR waits on),
    so the caller routes as without a condition. Never raises, except pool.AgentDeferred (an unread blocker)."""
    try:
        from consumer import waiting

        reason = waiting.CLOSER_PENDING_REASON
        if cond.kind == "item":
            target = cond.value
            if target == (item.repo, item.number):
                return None
            state = _read_blocker(item, target)
            if isinstance(state, dict) and (state.get("state") == "open" or waiting.fleet_fix_pending(target) is not False) \
                    and _wait(item, reason, targets=[target], until_closed=True):
                return f"{target[0]}#{target[1]}"
        elif cond.kind == "check":
            if _wait(item, reason, checks=[cond.value]):
                return format_condition(cond)
        elif cond.kind == "gap":
            from consumer.capability_gap import FAULT_TITLE_RE, FLEET_REPO

            title = cond.value if FAULT_TITLE_RE.match(cond.value) else f"FLEET FAULT (Standard): {cond.value}"
            if not FLEET_REPO:
                from consumer import reports

                return reports.PARKED if reports.park_without_fleet_repo(item, title, detail) else None
            gap = _file_gap(item, title, detail)
            if gap is not None and (FLEET_REPO, gap) != (item.repo, item.number) \
                    and _wait(item, reason, targets=[(FLEET_REPO, gap)], until_closed=True):
                return f"{FLEET_REPO}#{gap}"
    except pool.AgentDeferred:
        raise
    except Exception as e:  # noqa: BLE001 -- a failure path must not raise over its own bookkeeping
        log(f"precondition: could not wait {item.repo}#{item.number} on {format_condition(cond)}: {e!r}")
    return None


def resolve(item: Item, agent: str, outcome: str, cause: str = "", detail: str = "", *,
            repeated: bool = False) -> str | None:
    """Steps 1-3 of the order above. Returns a one-line description of the wait recorded, or None when none
    applies (the caller then writes the DECISION). `repeated`: the caller knows this attempt's evidence matches
    the previous attempt's (a retry was refused for it). Never raises, except pool.AgentDeferred: a usage limit,
    a drain, or pool.RecordUnread (a blocker, check suite or check run that could not be read): left for redelivery."""
    try:
        return _resolve(item, agent, outcome, cause, detail, repeated)
    except pool.AgentDeferred:
        raise
    except Exception as e:  # noqa: BLE001 -- a failure path must not raise over its own bookkeeping
        log(f"precondition: could not resolve {item.repo}#{item.number} ({agent} {outcome}): {e!r}")
        return None


_PROSE_REF = re.compile(r"(?<![\w/.-])(?:([\w.-]+/[\w.-]+))?#(\d+)\b")
_PROSE_CUE = re.compile(r"still\s+open|is\s+open|re-?dispatched\s+once|once\s+\S*\s*(?:#\d+\s+)?clos|"
                        r"blocked\s+by|waiting\s+(?:on|for)|until\s+\S*\s*(?:#\d+\s+)?clos", re.I)


def prose_blocker(item: Item, text: str | None):
    """The single issue/PR a failure's prose names as the open thing to wait for, or None. `#N` is in the item's
    repo; `owner/repo#N` is as written. Two or more distinct candidates, or no waiting wording, yield None."""
    if not text or not _PROSE_CUE.search(text):
        return None
    refs = {((m.group(1) or item.repo), int(m.group(2))) for m in _PROSE_REF.finditer(text)}
    refs.discard((item.repo, item.number))
    return next(iter(refs)) if len(refs) == 1 else None


def _named_blocker(item: Item, cond, cause: str, detail: str, reason: str = ""):
    """The one item a failure names as its blocker, in a `### Blocked by` block or in prose (or in the record's
    own wait reason), or None."""
    if cond is not None:
        return cond.value if cond.kind == "item" and cond.value != (item.repo, item.number) else None
    return prose_blocker(item, detail) or prose_blocker(item, cause) or prose_blocker(item, reason)


def release_closed_blocker(item: Item, why: str, cond, cause: str, detail: str, reason: str = "") -> str | None:
    """ADR-0020 A1.1 / A5: the blocker the failure names has closed. That is the changed input a retry needs, so
    the item goes back through its normal path with no decision and no owner reply. Each blocker releases an
    item once (`stall.released_blockers` in its record), so an unchanged failure cannot loop. None when no
    named blocker is closed. Never raises, except pool.AgentDeferred (the blocker is then not marked as used),
    pool.RecordUnread among them when it could not be marked as used: nothing is released, and the step is left for
    redelivery."""
    try:
        from consumer import waiting

        target = _named_blocker(item, cond, cause, detail, reason)
        if target is None:
            return None
        ref = f"{target[0]}#{target[1]}"
        info = waiting.read_target(target)
        if not (isinstance(info, dict) and info.get("state") == "closed" and waiting.is_met(target, item.repo)):
            return None
        if not _put_back(item, _BLOCKER_MARK):  # whether the blocker was used is not yet written
            _unread(item, f"whether its blocker {ref} already released it")
        comment_id, rec = waiting.find_record(item)
        if comment_id is waiting.COULD_NOT_READ:  # which blockers already released it is unknown
            return None
        rec = {} if waiting.unknown(rec) else (rec or {})
        stall = dict(rec.get("stall") or {})
        done = list(stall.get("released_blockers") or [])
        if ref.lower() in [d.lower() for d in done]:
            return None
        stall["released_blockers"] = done + [ref]
        if not waiting.update_record(item, stall=stall):  # released unmarked, it could release it again and again
            pool.defer(f"{item.repo}#{item.number}: its blocker {ref} could not be marked as used",
                       pool.RecordUnread)
        if item.kind == "pr":
            try:
                return _return_to_flow(item, why, f"Its blocker {ref} closed, which is the changed input the "
                                                  "fleet needed")
            except pool.AgentDeferred:  # cut short: the blocker has not released the item yet
                waiting.keep_record(item, expect={"stall": stall}, stall={**stall, "released_blockers": done})
                raise
        from consumer.issue_state import STATE_READY
        from consumer.transition import transition

        if transition(item, STATE_READY):
            log(f"precondition: {item.repo}#{item.number} blocker {ref} is closed: dispatched, no decision")
            return f"blocker {ref} closed: re-dispatched"
    except pool.AgentDeferred:
        raise
    except Exception as e:  # noqa: BLE001
        log(f"precondition: could not release {item.repo}#{item.number} for a closed blocker: {e!r}")
    return None


def _unread(item: Item, what: str):
    """What could not be read is neither absent nor "no": the step is left for redelivery (pool.RecordUnread)."""
    pool.defer(f"{item.repo}#{item.number}: {what} could not be read", pool.RecordUnread)


def _read_blocker(item: Item, target):
    """waiting.read_target(target); a blocker that could not be read defers (never "not open")."""
    from consumer import waiting

    state = waiting.read_target(target)
    if state is COULD_NOT_READ:
        _unread(item, f"its blocker {target[0]}#{target[1]}")
    return state


def _resolve(item: Item, agent: str, outcome: str, cause: str, detail: str, repeated: bool) -> str | None:
    from consumer import waiting

    why = f"{agent} {outcome}"
    cond = parse(detail) or parse(cause)
    released = release_closed_blocker(item, why, cond, cause, detail)
    if released:
        return released
    if cond and cond.kind == "item":
        target = cond.value
        if target != (item.repo, item.number):
            state = _read_blocker(item, target)
            if isinstance(state, dict) and (state.get("state") == "open" or waiting.fleet_fix_pending(target) is not False) \
                    and _wait(item, f"{why}: blocked by {target[0]}#{target[1]}", targets=[target],
                              until_closed=True):
                return f"waiting on {target[0]}#{target[1]}"
    elif cond and cond.kind == "event" and item.kind == "pr":
        etype, sha = cond.value
        if etype == "check_suite" and _wait(item, f"{why}: waiting for the check suite on {sha}",
                                            events=[(etype, sha)]):
            return f"waiting on event(check_suite, {sha})"
    elif cond and cond.kind == "check":
        primitive, args = cond.value
        if _wait(item, f"{why}: waiting on check({primitive})", checks=[(primitive, args)]):
            return f"waiting on check({primitive})"
    if cond is None:
        target = prose_blocker(item, detail) or prose_blocker(item, cause)
        if target:
            state = _read_blocker(item, target)
            if isinstance(state, dict) and (state.get("state") == "open" or waiting.fleet_fix_pending(target) is not False) \
                    and _wait(item, f"{why}: blocked by {target[0]}#{target[1]}", targets=[target],
                              until_closed=True):
                return f"waiting on {target[0]}#{target[1]}"
    gap_title_ = cond.value if cond and cond.kind == "gap" else None
    if gap_title_ is None and (repeated or _repeats_recorded(item, agent, outcome, detail)):
        gap_title_ = gap_title(agent, outcome, detail)
    if gap_title_:
        from consumer import reports
        from consumer.capability_gap import FAULT_TITLE_RE  # lazy, as the module's other capability_gap imports

        if not reports.fleet_repo():
            return reports.PARKED if reports.park_without_fleet_repo(item, gap_title_, detail) else None

        gap = _file_gap(item, gap_title_ if FAULT_TITLE_RE.match(gap_title_) else f"FLEET FAULT (Standard): {gap_title_}",
                        detail)
        from consumer.capability_gap import FLEET_REPO

        if gap is not None and (FLEET_REPO, gap) != (item.repo, item.number) \
                and _wait(item, f"{why}: waiting on fleet gap {FLEET_REPO}#{gap}", targets=[(FLEET_REPO, gap)],
                          until_closed=True):
            return f"waiting on gap {FLEET_REPO}#{gap}"
    if item.kind == "pr":
        head = waiting._pr_head_sha(item)
        running = _suite_running(item.repo, head) if head else False
        if running is COULD_NOT_READ:
            _unread(item, f"the check suites on {head}")
        if head and running \
                and _wait(item, f"{why}: check suite still running on {head}", events=[("check_suite", head)]):
            return f"waiting on event(check_suite, {head})"
        if head and _unverified(agent, outcome) and cond is None and gap_title_ is None:
            return _recheck_ci(item, head, why)
    return None


def _unverified(agent: str, outcome: str) -> bool:
    """The failure is that verification could not be run (no defect named): its precondition may be met by now."""
    return (agent, outcome) in {("builder", "COULD_NOT_FIX"), ("rebaser", "COULD_NOT_RESOLVE")}


def checks_conclusion(item: Item, head: str):
    """'green' | 'red' | 'running' for the required checks on `head` (all checks when the required set is
    unreadable); None when no check ran. COULD_NOT_READ when the check runs could not be read: never "no check ran"."""
    from consumer import waiting

    data = waiting._gh_json(item.repo, ["api", f"repos/{item.repo}/commits/{head}/check-runs?per_page=100"])
    runs = data.get("check_runs") if isinstance(data, dict) else None
    if not isinstance(runs, list):
        return COULD_NOT_READ
    if not runs:
        return None
    required = None
    try:
        from consumer import poll
        from consumer.decide import required_check_contexts

        pr = poll.fetch_pr(item.repo, item.number)
        if pr is None:  # not "no required set": a check that is not required would then decide
            return COULD_NOT_READ
        base = pr.get("baseRefName")
        required = required_check_contexts(item.repo, base) if base else None
    except Exception:  # noqa: BLE001
        required = None
    if required:
        runs = [r for r in runs if isinstance(r, dict) and r.get("name") in required]
        if not runs:
            return None
    if any(str((r or {}).get("status") or "").lower() != "completed" for r in runs):
        return "running"
    ok = {"success", "neutral", "skipped"}
    return "green" if all(str((r or {}).get("conclusion") or "").lower() in ok for r in runs) else "red"


def _return_to_flow(item: Item, why: str, evidence: str) -> str | None:
    """Clears the PR's state and sends it back through dispatch (prosecutor, merge; or the red-check path). A
    deferral (pool.AgentDeferred) that cuts the dispatch short puts back the state the PR had and is re-raised."""
    from consumer import decide, escalate, poll
    from consumer.transition import transition

    try:
        prior = set(decide.current_labels(item.repo, item.number) or ()) & poll.PR_STATE_LABELS
    except Exception:  # noqa: BLE001 -- unreadable: nothing to put back
        prior = set()
    if not transition(item, None):
        return None
    try:
        escalate._post(item, f"{evidence}. The fleet re-checked the precondition behind `{why}` before asking "
                             "for a decision: it changed, so the PR is back on its normal path.")
    except Exception as e:  # noqa: BLE001
        log(f"precondition: could not record the evidence on {item.repo}#{item.number}: {e!r}")
    try:
        dispatched = poll.redispatch_pr(item.repo, item.number, evidence)
    except pool.AgentDeferred:
        for state in sorted(prior):
            transition(item, state)
        raise
    if dispatched is COULD_NOT_READ:  # nothing ran: the PR goes back to the state it had, and the message is redelivered
        for state in sorted(prior):
            transition(item, state)
        pool.defer(f"{item.repo}#{item.number}: the PR could not be read, so it is not re-dispatched", pool.RecordUnread)
    return evidence


def _recheck_ci(item: Item, head: str, why: str) -> str | None:
    state = checks_conclusion(item, head)
    if state is COULD_NOT_READ:  # not "no check ran": the item is not parked over checks that may be green
        _unread(item, f"the check runs on {head}")
    if state == "green":
        done = _return_to_flow(item, why, f"Required checks concluded green on {head}")
        return f"returned to the prosecutor and merge path: {done}" if done else None
    if state == "red":
        done = _return_to_flow(item, why, f"Required checks concluded red on {head}")
        return f"returned to the red-check path: {done}" if done else None
    if state == "running" and _wait(item, f"{why}: check suite still running on {head}",
                                    events=[("check_suite", head)]):
        return f"waiting on event(check_suite, {head})"
    return None


_CI_ACTION = re.compile(r"\b(re-?run|rely on|trust|wait for|wait on|wait until)\b.*\b(ci|checks?|pipeline|suite|workflow)\b",
                        re.IGNORECASE | re.DOTALL)
_RETRY_ACTION = re.compile(r"^\W*(retry|re-?try|try again|re-?dispatch|run (it )?again)\b", re.IGNORECASE)


def recommended_fleet_action(proposal: str | None) -> str | None:
    """'ci' | 'retry' when the decider's recommended option is something the fleet carries out itself."""
    from consumer.decision_options import option_action, parse_decision_options

    parsed = parse_decision_options(proposal or "")
    rec = next((o for o in parsed.options if o.recommended), None) if parsed else None
    if rec is None or option_action(rec.body) is not None:
        return None
    if _RETRY_ACTION.search(rec.name):
        return "retry"
    if _CI_ACTION.search(rec.name):
        return "ci"
    return None


def take_recommended(item: Item, proposal: str | None, agent: str, outcome: str) -> str | None:
    """The decider's recommended option names a fleet action: take it (or record its wait) and return what was
    done; None when it is a real owner choice (the proposal is then posted). Never raises, except pool.AgentDeferred:
    the action's agent never finished, or the checks it needs could not be read (pool.RecordUnread), which says
    nothing about the owner."""
    try:
        action = recommended_fleet_action(proposal)
        if action is None:
            return None
        why = f"{agent} {outcome}"
        if action == "ci" and item.kind == "pr":
            from consumer import waiting

            head = waiting._pr_head_sha(item)
            return _recheck_ci(item, head, why) if head else None
        if action == "retry":
            from consumer.issue_state import STATE_READY
            from consumer.transition import transition

            if item.kind == "pr":
                return _return_to_flow(item, why, "The decider's recommended option was a retry, which the fleet "
                                                  "carries out itself")
            return "re-queued" if transition(item, STATE_READY) else None
    except pool.AgentDeferred:
        raise
    except Exception as e:  # noqa: BLE001
        log(f"precondition: could not act on the recommended option of {item.repo}#{item.number}: {e!r}")
    return None


def _repeats_recorded(item: Item, agent: str, outcome: str, detail: str) -> bool:
    """The item's last recorded failure is the same agent and outcome with the same evidence fingerprint."""
    if not failing_identifiers(detail):
        return False  # without failing identifiers a text match alone is not "identical evidence"
    from consumer import waiting

    prior = (waiting.as_unknown(waiting.find_record(item)[1]) or {}).get("failure") or {}
    return (prior.get("agent") == agent and prior.get("outcome") == outcome
            and fingerprint(prior.get("detail")) == fingerprint(detail))


# ------------------------------------------------------------------ startup re-route

def _label_time(repo: str, number: int) -> str | None:
    """When `needs-human` was last applied to the item, or None when unreadable."""
    from consumer import waiting
    from consumer.issue_state import STATE_NEEDS_HUMAN

    events = waiting._gh_json(repo, ["api", f"repos/{repo}/issues/{number}/events", "--paginate"])
    times = [e.get("created_at") for e in events if isinstance(e, dict) and e.get("event") == "labeled"
             and ((e.get("label") or {}).get("name") == STATE_NEEDS_HUMAN)] if isinstance(events, list) else []
    return max((t for t in times if t), default=None)


def _has_options(comments, since: str | None = None) -> bool:
    """Only the parking comment that accompanied the current `needs-human` label counts: the newest comment at
    or after the label event (the newest overall when the label time is unknown). Older decisions do not.
    An owner action's re-check note is not a parking comment: when it is newest, the fleet's newest other
    comment counts (the owner comments it re-checked do not hide that one either). Nor is the fleet's record
    comment, which is bookkeeping: it is never read as the newest one."""
    from consumer.decision import DECISION_COMMENT_MARKER
    from consumer.owner_only import is_recheck_note
    from consumer.waiting import is_record_comment

    rows = trusted_comments(comments, owners=True)  # a stranger's comment is never the newest one
    rows = [c for c in rows if not (trusted_comments([c]) and is_record_comment(c.get("body")))]
    if since:
        rows = [c for c in rows if (c.get("createdAt") or "") >= since]
    if trusted_comments(rows[-1:]) and is_recheck_note(rows[-1]):
        rows = [c for c in trusted_comments(rows) if not is_recheck_note(c)]
    if not trusted_comments(rows[-1:]):
        return False
    body = rows[-1].get("body") or ""
    return (DECISION_COMMENT_MARKER in body or "### Option:" in body) and _NO_CAUSE not in body


_NO_CAUSE = "parked without a recorded cause"
_PLACEHOLDER_CAUSE = "parked with no recorded cause"  # reroute_item()'s stand-in when there is nothing to rebuild
# The key ends at the `**` closing the header line: a cause may hold `**` itself (a glob, a power expression).
_NEEDS_PERSON_RE = re.compile(r"Needs a person:\s*\*\*(.+)\*\*[ \t\r]*$", re.MULTILINE)


def _failure_from_comments(item: Item, comments=None) -> dict | None:
    """The failure (agent, outcome, cause, detail) rebuilt from the item's newest "Needs a person:" comment, or None."""
    from consumer import escalate, owner_comments, waiting

    if comments is None:
        comments = owner_comments.fetch_raw_comments(item.repo, item.number) or []
    for c in reversed(trusted_comments(comments)):
        body = c.get("body") or ""
        m = _NEEDS_PERSON_RE.search(body)
        if not m:
            continue
        key = " ".join(m.group(1).split())
        if _NO_CAUSE in key:
            continue  # a decision written without a cause is not the cause
        km = re.match(r"(\S+)\s+(\S+?)(?::\s*(.*))?$", key, re.DOTALL)
        if not km:
            continue
        detail = body[m.end():]
        dm = re.search(r"<details><summary>What failed</summary>\s*(.*?)\s*</details>", detail, re.DOTALL)
        if dm:
            detail = dm.group(1)
        else:
            # the detail follows the options block; the failure text is whatever follows the last option
            detail = re.split(r"\n\n(?=[^\n]*)", detail.split("### Option:")[-1], maxsplit=1)[-1] if "### Option:" in detail else detail
        detail = re.sub(r"\n*\(via [^)]*\)\s*$", "", waiting.sanitize_text(detail)).strip()
        return {"agent": km.group(1), "outcome": km.group(2), "cause": escalate._cut_cause(km.group(3) or ""),
                "at": escalate._now(), "detail": detail[:3000]}
    return None


_PUSH_REFUSAL = re.compile(r"git push failed:|push was rejected|pre-push (?:hook|gate)", re.IGNORECASE)


def is_push_refusal(failure: dict | None) -> bool:
    """The recorded failure is an implementer's push refused by the repo's pre-push gate."""
    f = failure or {}
    return f.get("agent") == "implementer" and bool(
        _PUSH_REFUSAL.search(f"{f.get('cause') or ''}\n{f.get('detail') or ''}"))


def parked_by_push_refusal(item: Item, comments=None) -> bool:
    """The item's current parking decision came from an implementer push refusal (recorded failure, else the
    newest "Needs a person:" comment). Never raises."""
    try:
        from consumer import waiting

        _, found = waiting.find_record(item)
        failure = ({} if waiting.unknown(found) else (found or {})).get("failure") \
            or _failure_from_comments(item, comments) or {}
        return item.kind == "issue" and is_push_refusal(failure)
    except Exception:  # noqa: BLE001
        return False


def parked_by_fleet_fault(item: Item) -> bool:
    """The item's recorded failure is a fleet fault (escalate.is_fleet_fault()): its posted options, if any, were
    never the owner's to choose. Never raises."""
    try:
        from consumer import escalate, waiting

        _, found = waiting.find_record(item)
        rec = {} if waiting.unknown(found) else (found or {})
        return escalate.is_fleet_fault(rec.get("failure"), rec.get("attempts"))
    except Exception:  # noqa: BLE001
        return False


ROUTING_FILES = ("consumer/precondition.py", "consumer/escalate.py", "consumer/routes.py")


def _deployed_sha() -> str:
    from consumer import self_deploy

    return self_deploy.current_sha()


def reroute_due(rec: dict | None, sha: str | None = None) -> bool:
    """False when the record's re-route already ran under routing code equal to the deployed one. A record never
    re-routed is due; a legacy `rerouted: true` with no revision ran under an unknown revision, so it is due again
    (unless the deployed revision is itself unknown). A recorded revision differing from the deployed one is due
    only when a routing file changed between the two (an unplaceable revision counts as changed)."""
    rec = rec or {}
    if not rec.get("rerouted") and not rec.get("rerouted_at_sha"):
        return True
    sha = _deployed_sha() if sha is None else sha
    if not sha or sha == "unknown":
        return False
    old = rec.get("rerouted_at_sha")
    if not old or old == "unknown":
        return True
    if old == sha:
        return False
    from consumer import self_deploy

    try:
        out = self_deploy._git("diff", "--name-only", old, sha, "--", *ROUTING_FILES)
    except Exception:  # noqa: BLE001
        return True
    return out.returncode != 0 or bool(out.stdout.strip())


def _owner_answered(item: Item, comments=None) -> bool:
    """The owner answered the item's current decision (an answer newer than the newest decision comment). Never raises.
    Answers that cannot be read are never "not answered": that re-routes an item over an answer that may be there, so
    this is True (the item is left alone; the next startup looks again)."""
    try:
        from consumer.owner_comments import item_answers

        given = item_answers(item.repo, item.number, strict=True)
        if given is COULD_NOT_READ:
            log(f"precondition: {item.repo}#{item.number}: its owner answers could not be read; left alone")
            return True
        if not given:
            return False
        stamps = [c.get("createdAt") or "" for c in trusted_comments(comments)
                  if "### Option:" in (c.get("body") or "")]
        newest = max(a.get("at") or "" for a in given)
        return not stamps or not max(stamps) or newest >= max(stamps)
    except Exception:  # noqa: BLE001
        return True


def _carries_decision(comments, key: str, options: bool = True) -> bool:
    """The item's newest "Needs a person:" comment already holds this same failure: with options, or (`options`
    False, a fault that offers none) at all."""
    from consumer.escalate import same_failure_key

    for c in reversed(trusted_comments(comments)):
        body = c.get("body") or ""
        m = _NEEDS_PERSON_RE.search(body)
        if m:
            return same_failure_key(" ".join(m.group(1).split()), key) and (not options or "### Option:" in body)
    return False


def _keep_approval_ask(item: Item, key: str, detail: str, comments=None) -> str:
    """The re-route of an approval ask (escalate.APPROVAL_ASKS): only the owner's action on the PR's review answers it, so it
    is never resolved into a wait or put to the decider. It is posted again only when the item's newest "Needs a
    person:" comment is not this ask (an older one offering options in its place)."""
    from consumer import escalate

    newest = next((c.get("body") or "" for c in reversed(trusted_comments(comments))
                   if _NEEDS_PERSON_RE.search(c.get("body") or "")), "")
    if _carries_decision(comments, key, options=False) and newest.startswith(
            f"{escalate.ACTION_LEAD} {escalate.approval_action(key)}"):
        return "unchanged: the item already carries this ask"
    escalate._post(item, escalate.format_failure_comment(key, detail, kind=item.kind))
    return "approval ask posted"


def _is_placeholder(failure: dict) -> bool:
    """The failure is the UNKNOWN reroute_item() records for an item with no cause: it names nothing that failed."""
    return (failure.get("agent"), failure.get("outcome")) == ("fleet", "UNKNOWN") \
        and str(failure.get("cause") or "").startswith(_PLACEHOLDER_CAUSE)


def _is_owner_action(item: Item) -> bool | None:
    """The item's own body makes it an owner action; None when the body cannot be read."""
    from consumer import waiting
    from consumer.owner_only import is_owner_only

    row = waiting._gh_json(item.repo, ["api", f"repos/{item.repo}/issues/{item.number}"])
    return is_owner_only(row.get("body")) if isinstance(row, dict) else None


# reroute_item()'s outcome when its mark cannot be written: nothing runs unmarked, and the next startup looks again.
_UNMARKED = "its re-route could not be recorded: left alone"


def reroute_item(item: Item, comments=None) -> str:
    """Re-route one `needs-human` item through the resolution. Returns what was done. An item already re-routed is
    re-routed again only when the deployed revision differs from the recorded one and a routing file changed. An owner
    action that has its question gets no new decision for the placeholder UNKNOWN failure."""
    from consumer import escalate, waiting

    if not _put_back(item, _REROUTE_MARK):
        return "its earlier re-route mark could not be put back: left alone"
    _, found = waiting.find_record(item)
    if waiting.unknown(found):
        log(f"precondition: {item.repo}#{item.number}: fleet record unreadable (UNKNOWN); left alone")
        return "record unreadable: left alone"
    rec = found or {}
    failure = rec.get("failure") or {}
    if failure.get("no_fleet_repo"):
        from consumer import reports

        if not reports.fleet_repo():
            return "parked on a fleet fault with no fleet repo set: left alone"
    sha = _deployed_sha()
    if rec.get("rerouted") or rec.get("rerouted_at_sha"):
        if not reroute_due(rec, sha):
            return "already re-routed"
        if _owner_answered(item, comments):
            return "owner answer stands: left alone"
    if not failure:
        failure = _failure_from_comments(item, comments) or {}
    if not failure and (rec.get("rerouted") or rec.get("rerouted_at_sha")):
        if not waiting.update_record(item, rerouted=True, rerouted_at_sha=sha):
            return _UNMARKED
        return "already re-routed"
    if not failure:
        if not waiting.update_record(
                item, rerouted=True, rerouted_at_sha=sha,
                failure={"agent": "fleet", "outcome": "UNKNOWN", "at": escalate._now(),
                         "cause": f"{_PLACEHOLDER_CAUSE} and no 'Needs a person:' comment to rebuild it from"}):
            return _UNMARKED
        log(f"precondition: {item.repo}#{item.number}: no recorded cause, recorded as UNKNOWN")
        return _run_marked(item, sha, rec, lambda: _rederive(item))
    asked = any("### Option:" in (c.get("body") or "") and _NO_CAUSE not in (c.get("body") or "")
                for c in trusted_comments(comments))  # anywhere: a later reply or note does not take the question away
    if item.kind == "issue" and asked and _is_placeholder(failure):
        owners = _is_owner_action(item)
        if owners is None:  # unmarked, so the next startup looks again
            return "item body unreadable: left alone"
        if owners:
            if not waiting.update_record(item, rerouted=True, rerouted_at_sha=sha, failure=failure):
                return _UNMARKED
            return "owner question stands: left alone"
    if not waiting.update_record(item, rerouted=True, rerouted_at_sha=sha, failure=failure):
        return _UNMARKED
    return _run_marked(item, sha, rec, lambda: _reroute_failure(item, failure, comments, rec.get("attempts")))


def _run_marked(item: Item, sha: str, before: dict, step) -> str:
    """Runs reroute_item()'s `step` under the mark just written for `sha`. A step cut short by a deferral (an unread
    read, a usage limit, a drain) never finished: the mark `before` held is put back, so the next startup runs it
    again. A put-back that cannot be written now is kept, and made before the record is next judged (_put_back())."""
    from consumer import waiting

    try:
        return step()
    except pool.AgentDeferred:
        waiting.keep_record(item, expect={"rerouted": True, "rerouted_at_sha": sha},
                            rerouted=before.get("rerouted"), rerouted_at_sha=before.get("rerouted_at_sha"))
        raise


# The record fields that mark a step as done: a deferral that cuts the step short puts them back.
_REROUTE_MARK = "rerouted_at_sha"
_BLOCKER_MARK = "stall"  # `stall.released_blockers`


def _put_back(item: Item, field: str) -> bool:
    """Makes the item's kept writes of `field` (a put-back that failed at the time, see retry.keep()) now, oldest
    first: the record is not judged on the mark of a step that never finished, whether or not the check pass has
    written it yet. False when one still cannot be made."""
    from consumer import retry, waiting

    for write in retry.kept(item):
        if write.get("kind") == "fields" and field in write["changes"]:
            if not waiting.write_kept(item, write):
                return False
            retry.drop_kept(item, lambda w, made=write: w == made)
    return True


def _reroute_failure(item: Item, failure: dict, comments=None, attempts=None) -> str:
    """reroute_item()'s resolution of the item's recorded `failure`. Returns what was done. A fleet fault
    (escalate.is_fleet_fault()) waits on the fleet's fault gap, and an item with no recorded cause is re-derived
    (_rederive()): the decider runs for neither."""
    from consumer import escalate, retry

    if escalate.is_fleet_fault(failure, attempts):
        cause = f"{failure.get('agent')} {failure.get('outcome')}: {failure.get('cause') or ''}".strip(" :")
        if retry.fault(item, f"parked on a fleet fault ({cause})"):
            return "fleet fault: waiting on the fleet fault gap"
        return "fleet fault: its gap wait could not be recorded, left as it is"
    if _is_placeholder(failure):
        return _rederive(item)
    agent, outcome = failure.get("agent") or "fleet", failure.get("outcome") or "parked"
    detail = failure.get("detail") or ""
    if (agent, outcome) in escalate.APPROVAL_ASKS:
        return _keep_approval_ask(item, escalate._entry_key(failure), detail, comments)
    resolved = resolve(item, agent, outcome, failure.get("cause") or "", detail)
    if resolved:
        return resolved
    if item.kind == "issue" and agent == "implementer" and is_push_refusal(failure) and not failing_identifiers(detail):
        # A push refusal is never a decision: no failing test to retry with, so it waits on a fleet gap.
        waited = resolve(item, agent, outcome, failure.get("cause") or "", detail, repeated=True)
        if waited:
            return waited
    if item.kind == "issue" and agent == "implementer" and failing_identifiers(detail):
        from consumer.issue_state import STATE_READY
        from consumer.transition import transition

        ids = ", ".join(failing_identifiers(detail))
        if transition(item, STATE_READY):
            # Said only once written: a failing write is retried, and must not add this comment each time.
            if any(_NO_CAUSE in (c.get("body") or "") or "### Option:" in (c.get("body") or "")
                   for c in trusted_comments(comments)):
                escalate._post(item, "The earlier decision on this item is withdrawn: it was written without the real "
                               "failure, or offered work only the fleet can do. The failure was the implementer's push "
                               f"refused by the pre-push gate ({ids}). The implementer runs again carrying those "
                               f"failing tests as new evidence.\n\n(via {PRODUCT_NAME})")
            return f"retry with the failing tests as evidence: {ids}"
    key = escalate._entry_key(failure) or f"{agent} {outcome}: parked without a recorded cause"
    fault = bool(failure.get("fault"))  # escalate.fail_on_fault(): no decider, no options
    if _carries_decision(comments, key, options=not fault):
        return "unchanged: the item already carries this decision"  # A5: nothing new to say, nothing posted
    proposal = None if fault else escalate._decider_proposal(item, key, detail)
    acted = take_recommended(item, proposal, agent, outcome)
    if acted:
        return acted
    escalate._post(item, escalate.format_failure_comment(key, detail, proposal, item.kind, fault))
    return "decision options posted"


def _rederive(item: Item) -> str:
    """An item parked with no recorded cause: re-derived from its own body and record. Open dependencies (owner_only.
    dependencies(): `Depends-on:` lines, recorded and dropped waits) become its wait; with none, it is left as it is
    and logged. The decider is never asked to invent a decision for it. A body or record that cannot be read, and a
    wait that cannot be written (waiting.UNWRITTEN), defer (pool.RecordUnread)."""
    from consumer import owner_only, waiting

    ref = f"{item.repo}#{item.number}"
    row = waiting._gh_json(item.repo, ["api", f"repos/{item.repo}/issues/{item.number}"])
    if not isinstance(row, dict):
        _unread(item, "its body")
    deps = owner_only.open_dependencies(owner_only.dependencies(item, row.get("body") or ""))
    if not deps:
        log(f"precondition: {ref}: no recorded cause and no open dependency to wait on: left alone")
        return "no recorded cause and nothing to derive one from: left alone"
    refusals: list[str] = []
    names = ", ".join(f"{r}#{n}" for r, n in deps)
    waited = waiting.wait_on(item, deps, "re-derived: parked with no recorded cause, waits on its open dependencies",
                             on_refusal=refusals.append)
    if waited is waiting.UNWRITTEN:  # a wait chain or record unread, or a failed write: not a refusal
        pool.defer(f"{ref}: its wait on {names} could not be recorded", pool.RecordUnread)
    if waited and not refusals:
        log(f"precondition: {ref}: no recorded cause, waits on its open dependencies {names}")
        return f"no recorded cause: waiting on {names}"
    log(f"precondition: {ref}: no recorded cause, and its wait on {names} could not be recorded: left alone")
    return "no recorded cause: its dependencies' wait could not be recorded, left alone"


_LEGACY_OPTIONS = ("### Option: Run the step again", "### Option: Re-run", "### Option: Keep waiting 48h")


def _legacy_options(comments) -> bool:
    """The newest comment still carries one of the withdrawn option sets (Amendment 1, A1/A4)."""
    rows = trusted_comments(comments, owners=True)
    body = (rows[-1].get("body") or "") if trusted_comments(rows[-1:]) else ""
    return any(o in body for o in _LEGACY_OPTIONS)


def _release_legacy(item: Item, comments) -> str | None:
    """A parked item carrying the withdrawn generic options whose named blocker has closed: released, no reply."""
    from consumer import waiting

    rec = waiting.find_record(item)[1]
    rec = {} if waiting.unknown(rec) else (rec or {})
    failure = rec.get("failure") or _failure_from_comments(item, comments) or {}
    reasons = " ".join([rec.get("reason") or ""] + [str(a.get("outcome") or "") for a in rec.get("attempts") or []
                                                    if isinstance(a, dict)])
    return release_closed_blocker(item, f"{failure.get('agent', 'fleet')} {failure.get('outcome', 'parked')}",
                                  parse(failure.get("detail")) or parse(failure.get("cause")),
                                  failure.get("cause") or "", failure.get("detail") or "", reasons)


def _stale_reroute(item: Item) -> bool:
    """The item was re-routed before and the routing code changed since (or the revision is unknown). Never raises."""
    try:
        from consumer import waiting

        rec = waiting.find_record(item)[1]
        if waiting.unknown(rec) or not rec or not (rec.get("rerouted") or rec.get("rerouted_at_sha")):
            return False
        return reroute_due(rec)
    except Exception:  # noqa: BLE001
        return False


def reroute_needs_human(repos) -> dict[str, list[str]]:
    """Once at startup: every open `needs-human` issue and PR with no DECISION options is re-routed through the
    resolution (a named condition, a gap, a running suite, else a DECISION with options). One re-route per item
    per routing revision: the record's `rerouted_at_sha`. One parked on a fleet fault is re-routed even with options:
    it waits on the fleet's fault gap. Never raises."""
    from consumer import waiting
    from consumer.capability_gap import is_fault_row
    from consumer.issue_state import STATE_NEEDS_HUMAN

    out: dict[str, list[str]] = {}
    for repo in sorted(repos):
        for kind, sub in (("issue", "issue"), ("pr", "pr")):
            rows = waiting._gh_json(repo, [sub, "list", "--repo", repo, "--state", "open", "--label",
                                           STATE_NEEDS_HUMAN, "--limit", "200", "--json",
                                           "number,labels,author" if kind == "pr" else "number,labels,title,body"])
            if isinstance(rows, list):
                rows = (waiting._intake_pr_rows if kind == "pr" else waiting._intake_rows)(repo, rows)
            if kind == "issue" and isinstance(rows, list):  # a fleet fault is held for the owner: never re-routed
                rows = [r for r in rows if not is_fault_row(repo, r)]
            for row in with_comments(repo, rows):
                if row["comments"] is None:
                    continue  # unreadable: never re-routed on comments that were not seen
                try:
                    item = Item(repo, int(row["number"]), kind)
                    _put_back(item, _REROUTE_MARK)  # before _stale_reroute() reads it; reroute_item() retries a failed one
                    if _legacy_options(row.get("comments")):
                        freed = _release_legacy(item, row.get("comments"))
                        if freed:
                            log(f"precondition: re-routed {repo}#{item.number}: {freed}")
                            out.setdefault(repo, []).append(f"#{item.number}: {freed}")
                            continue
                    if _has_options(row.get("comments"), _label_time(repo, int(row["number"]))) \
                            and not parked_by_push_refusal(item, row.get("comments")) \
                            and not parked_by_fleet_fault(item) \
                            and not _stale_reroute(item):
                        continue
                    result = reroute_item(item, row.get("comments"))
                    log(f"precondition: re-routed {repo}#{item.number}: {result}")
                    out.setdefault(repo, []).append(f"#{item.number}: {result}")
                except pool.RecordUnread as e:  # this item only: the next startup looks again
                    pool.clear_deferred()
                    log(f"precondition: could not re-route {repo}#{row.get('number')}: {e}")
                except Exception as e:  # noqa: BLE001
                    log(f"precondition: could not re-route {repo}#{row.get('number')}: {e!r}")
    return out
