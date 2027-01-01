"""An owner-only item: one whose own body says there is nothing to build and tells the fleet not to dispatch an
implementer (a planner milestone for a step only the owner can take, e.g. using a key no agent holds).

Such an item is never triaged into `ready` or handed to the implementer: running one again cannot change the answer.
It first waits on every open item whose code it depends on (dependencies()). Once they have all closed, hold() lets
the closer check whether the owner has already done it; if not, the item goes to `needs-human` with the checklist
worked out from what merged (consumer/owner_steps.py) posted once. An owner comment or body edit comes back through
triage, so through hold() again. An item at `needs-human` that carries no checklist (its post failed, or it got there
by another route) gets one from hold(), which the 15-minute check pass also runs for it (post_missing_checklists()).
"""
from __future__ import annotations

import re

from consumer import run_item
from consumer import (
    capability_gap,
    intake,
    lease,
    no_verdict,
    owner_steps,
    pool,
    waiting,
)
from consumer.branding import PRODUCT_NAME
from consumer.closure import check_issue_closure
from consumer.decision import DECISION_COMMENT_MARKER, format_decision_comment
from consumer.decision_options import DecisionOption, DecisionOptions
from consumer.decision_reply import is_proposal
from consumer.escalate import _default_branch, post_issue_comment
from consumer.issue_state import STATE_NEEDS_HUMAN, current_issue_labels
from consumer.owner_comments import (
    fetch_raw_comments,
    fleet_bot_login,
    trusted_comments,
)
from consumer.pool import AgentDeferred
from consumer.routes import apply_route
from consumer.transition import Item

# Both must stand in one paragraph: a body that only mentions the instruction (a bug report about it) is not held.
_NOTHING_TO_BUILD = re.compile(r"\bno code\b[^.]{0,40}\bto build\b", re.IGNORECASE)
_NO_IMPLEMENTER = re.compile(r"\bdo not dispatch an implementer\b", re.IGNORECASE)
_QUOTED = re.compile(r"`[^`]*`|\"[^\"]*\"|“[^”]*”")
_EPIC_PLAN = re.compile(r"^###\s+Milestone:", re.MULTILINE)  # an epic quotes its milestones' bodies
_DEPENDS_ON = re.compile(r"^[ \t]*Depends-on:[ \t]*(.+?)[ \t]*$", re.MULTILINE | re.IGNORECASE)
_ISSUE_REF = re.compile(r"(?<![\w./-])([\w.-]+/[\w.-]+)?#(\d+)\b")
_RESOLVED = "blocker resolved: "  # the attempt waiting._clear() records when a met wait releases an item
WAIT_REASON = "Owner action: waits until the code it depends on has merged and those items have closed"
_REMINDER_LEAD = f"{owner_steps.LEAD} finish the steps above and post the result of their check here."
_CHECKED_AGAIN = "Checked again: the closer could not confirm this item's done-when yet"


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


def dependencies(item: Item, body: str) -> list[tuple[str, int]]:
    """The items whose code this owner action depends on: the body's `Depends-on:` lines (milestone filing writes
    them), the item's recorded wait conditions, those of a wait dropped unmet (a park), and the blockers a met wait
    already released it from. A record that cannot be read is never "only the body's lines" (the item would be held,
    or closed, with its recorded dependencies missing): the step is left for redelivery (pool.RecordUnread)."""
    refs = [f"{repo or ''}#{number}" for line in _DEPENDS_ON.findall(body or "")
            for repo, number in _ISSUE_REF.findall(line)]
    _, rec = waiting.find_record(item)
    if waiting.unknown(rec):
        pool.defer(f"{item.repo}#{item.number}: its record could not be read, so its dependencies are unknown",
                   pool.RecordUnread)
    rec = rec or {}
    refs += [f"{repo}#{number}" for repo, number in rec.get("targets", [])]
    refs += rec.get("depends", [])
    for attempt in rec.get("attempts") or []:
        outcome = str(attempt.get("outcome") or "")
        if attempt.get("agent") == "wait" and outcome.startswith(_RESOLVED):
            refs += outcome[len(_RESOLVED):].split(", ")
    out: list[tuple[str, int]] = []
    seen = {(item.repo.lower(), item.number)}
    for ref in refs:
        target = waiting.resolve_target(item.repo, ref.strip())
        if target and (target[0].lower(), target[1]) not in seen:
            seen.add((target[0].lower(), target[1]))
            out.append(target)
    return out


def open_dependencies(deps: list[tuple[str, int]]) -> list[tuple[str, int]]:
    """Those of `deps` not closed. One that cannot be read is not taken as closed; one that does not exist cannot
    be waited on (its checklist says to look it up)."""
    out = []
    for target in deps:
        info = waiting.read_target(target)
        if info != waiting.NOT_FOUND and not (isinstance(info, dict) and info["state"] == "closed"):
            out.append(target)
    return out


def wait_for_dependencies(item: Item, deps: list[tuple[str, int]]) -> str | None:
    """Makes the item wait until every open one of `deps` has CLOSED (a merged PR alone does not end it). None when
    none is open, so the owner can be asked; else what happened."""
    pending = open_dependencies(deps)
    if not pending:
        return None
    names = [f"{repo}#{number}" for repo, number in pending]
    comment_id, rec = waiting.find_record(item)
    checks = list((waiting.as_unknown(rec) or {}).get("checks") or [])
    checks += [c for c in (("issue_closed", (name,)) for name in names) if c not in checks]
    # wait_on() replaces the recorded checks, so it is not called when they could not be read.
    ok = comment_id is not waiting.COULD_NOT_READ and waiting.wait_or_keep(item, pending, WAIT_REASON, checks=checks)
    return f"waiting on {', '.join(names)}" if ok else f"the wait on {', '.join(names)} was not recorded"


def format_ask(checklist: str) -> str:
    """The comment that reaches the owner: the checklist first, then what to do with the result."""
    decision = DecisionOptions(
        "Have the steps above been carried out?",
        [
            DecisionOption(
                "Record the result",
                "Carry out the steps and record the result of the check in a comment here: the closer checks it "
                "against the item's done-when and closes the item. Or close the item yourself.",
                True),
            DecisionOption(
                "Hand it to the fleet",
                "There is something to build after all: edit the body to say what, and remove the sentence telling "
                "the fleet not to dispatch an implementer.",
                False),
        ],
    )
    _, options = format_decision_comment(decision).split("\n", 1)
    return (f"{checklist}\n\n---\n\n{DECISION_COMMENT_MARKER} -- reply here once the steps are done, "
            f"or to change the plan.\n{options}")


def is_recheck_note(comment: dict) -> bool:
    """The note a later check posts on an item that has its checklist (also in its earlier form, without the lead
    line). It asks nothing, so the question before it still stands."""
    body = (comment.get("body") or "").lstrip()
    return body.removeprefix(_REMINDER_LEAD).lstrip().startswith(_CHECKED_AGAIN)


def has_checklist(repo_full_name: str, issue_number: int) -> bool | None:
    """Whether the fleet's own checklist, with its decision options, is on the item; None when the comments cannot
    be read. The "steps above" reminder carries no options, so it is not one."""
    try:
        comments = fetch_raw_comments(repo_full_name, issue_number)
    except (RuntimeError, OSError) as e:  # no token for the owner, gh not runnable
        log(f"owner_only: comments of {repo_full_name}#{issue_number} could not be read: {e!r}")
        return None
    if comments is None:
        return None
    bot_login = fleet_bot_login(repo_full_name)
    return any(
        (c.get("body") or "").lstrip().startswith(owner_steps.LEAD) and is_proposal(c, bot_login)
        for c in trusted_comments(comments, bot_login=bot_login)
    )


def hold(repo_full_name: str, issue_number: int, issue_title: str, issue_body: str, default_branch: str,
         remind: bool = True) -> str:
    """Waits while a dependency is open. Then closes the item if the closer confirms the owner has done it; else
    leaves it at `needs-human`. The checklist is posted when the item gets there, or when it is there without one;
    a later check of an item that has it says only that it is not done yet (nothing, with `remind=False`)."""
    item = Item(repo_full_name, issue_number)
    deferred = wait_for_dependencies(item, dependencies(item, issue_body))
    if deferred:
        return f"OWNER_ONLY: {deferred}"
    try:
        closed = check_issue_closure(repo_full_name, issue_number, issue_title, issue_body, default_branch, quiet=True,
                                     trigger=run_item.OWNER_ONLY)
    except AgentDeferred:
        raise
    except Exception as e:  # noqa: BLE001 -- an unchecked item is still the owner's, never the implementer's
        closed = f"NONE: closure check failed ({e!r})"
    if closed.startswith("CLOSE: closed") or no_verdict.waited(closed):
        return f"OWNER_ONLY: {closed}"
    # A plan's wait is recorded just after its milestone is created: it may have arrived while the closer ran.
    deps = dependencies(item, issue_body)
    deferred = wait_for_dependencies(item, deps)
    if deferred:
        return f"OWNER_ONLY: {deferred}"
    # The check pass and an owner comment can both get here for one item: only one of them works out its checklist.
    with lease.hold(f"owner-ask-{lease.issue_lease(repo_full_name, issue_number)}", wait=True):
        return _ask(item, issue_title, issue_body, default_branch, deps, closed, remind)


def _ask(item: Item, title: str, body: str, default_branch: str, deps: list[tuple[str, int]], closed: str,
         remind: bool) -> str:
    """hold()'s last step: the item goes to, or stays at, `needs-human` with its checklist."""
    repo, number = item.repo, item.number
    labels = current_issue_labels(repo, number)
    # An item arriving at `needs-human` is always asked afresh. One already there (or with unreadable labels) is
    # asked only when it has no checklist yet.
    if labels is None or STATE_NEEDS_HUMAN in labels:
        posted = has_checklist(repo, number)
        if posted is None:
            return f"OWNER_ONLY: not done yet ({closed}), comments unreadable, nothing posted"
        if posted:
            if remind:
                post_issue_comment(
                    repo, number,
                    f"{_REMINDER_LEAD}\n\n{_CHECKED_AGAIN} ({closed}). It stays with you; no implementer is "
                    f"dispatched.\n\n(via {PRODUCT_NAME})")
            return f"OWNER_ONLY: not done yet ({closed}), stays needs-human"
    checklist = owner_steps.work_out(item, title, body, default_branch, deps)
    if checklist.startswith(no_verdict.WAITING_PREFIX):
        return f"OWNER_ONLY: {checklist}"
    # Labelled first: only a comment at or after the label counts as its question (precondition._has_options()).
    ok = apply_route("triage", "NOT_READY", repo, number)
    labelled = "labelled needs-human" if ok else "label FAILED"
    if not ok:  # a failed write is retried, and must not add a checklist each time
        log(f"owner_only: {repo}#{number} the label write failed, the ask is not posted")
    elif not post_issue_comment(repo, number, format_ask(checklist)):
        log(f"owner_only: {repo}#{number} the ask could not be posted, retried on the next check pass")
        labelled += ", the checklist could NOT be posted"
    return f"OWNER_ONLY: no implementer dispatched, {labelled}"


def post_missing_checklists(repos) -> list[str]:
    """Part of the check pass: every open owner-only issue at `needs-human` without a checklist, whose dependencies
    have all closed, goes through hold(). One with an open dependency, or unreadable comments, is left as it is
    until a later pass. A fleet fault is never run, whatever its body says: it is held, so no agent writes it a
    checklist. Returns one line per item run. Never raises."""
    outcomes = []
    for repo in repos:
        try:
            rows = waiting._gh_json(repo, ["issue", "list", "--repo", repo, "--state", "open", "--label",
                                           STATE_NEEDS_HUMAN, "--limit", "200", "--json", "number,title,body,labels"])
        except Exception as e:  # noqa: BLE001
            log(f"owner_only: could not list the needs-human issues of {repo}: {e!r}")
            continue
        for row in rows if isinstance(rows, list) else []:
            if not is_owner_only(row.get("body")) or capability_gap.is_fault_row(repo, row) \
                    or intake.may_work_issue(repo, int(row["number"]), row.get("labels") or []) is not True:
                continue
            try:
                outcome = _post_missing(repo, int(row["number"]), row.get("title") or "", row["body"])
            except AgentDeferred:
                pool.clear_deferred()  # nothing was posted: the next pass tries again
                outcome = "deferred, retried on the next pass"
            except Exception as e:  # noqa: BLE001 -- one item must not stop the rest
                outcome = f"failed, retried on the next pass: {e!r}"
            if outcome:
                log(f"owner_only: {repo}#{row.get('number')} had no checklist: {outcome}")
                outcomes.append(f"{repo}#{row.get('number')}: {outcome}")
    return outcomes


def _post_missing(repo: str, number: int, title: str, body: str) -> str | None:
    """One item of post_missing_checklists(): hold()'s outcome, or None when it was not run."""
    item = Item(repo, number)
    if has_checklist(repo, number) is not False or open_dependencies(dependencies(item, body)):
        return None
    branch = _default_branch(repo)
    if branch is None:
        return None
    with lease.hold(lease.issue_lease(repo, number)) as held:
        labels = current_issue_labels(repo, number) if held else None
        if labels is None or STATE_NEEDS_HUMAN not in labels:
            return None
        return hold(repo, number, title, body, branch, remind=False)
