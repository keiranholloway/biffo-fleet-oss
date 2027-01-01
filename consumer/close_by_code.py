"""Closes an issue by code, on facts just read, with no closer run (ADR-0022, ADR-0025, ADR-0026).

close() is the one step that closes: the closer's CLOSE gates, the CLOSED transition and a comment saying what was
read. close_if_met() feeds it an issue whose condition code can read (a red-check issue, or one an extension reads, such
as a core-staleness issue); attempt() a met closer wait.

record() stores, in the item's existing fleet record, what the closer's pending verdict checked: the commit, the
issue's and owner's text, the verified items, each pending item with the condition that answers it, and a digest of
the verdict comment. attempt() closes the issue on those facts only when every one of them is still true. Anything
missing, unread, changed or unexpected returns None, and the caller runs the closer as before."""

from __future__ import annotations

import hashlib
import re

from consumer import closure, extensions, merged_check, no_verdict, pool, waiting
from consumer.branding import PRODUCT_NAME
from consumer.closure_gaps import extract_gaps
from consumer.credentials import env_for
from consumer.cross_repo import parse_elsewhere_blocks
from consumer.labels import apply_label
from consumer.live_done_when import (
    UNJUDGEABLE,
    UNVERIFIABLE,
    VerificationRecord,
    format_record,
    record_in,
)
from consumer.owner_comments import (
    fetch_raw_comments,
    owner_input,
    trusted_comments,
    trusted_issues,
)
from consumer.reads import COULD_NOT_READ
from consumer.routes import apply_route
from consumer.transition import Item
from verdict.closure_tokens import (
    basis_item,
    extract_pending_unparsed,
    extract_unproven,
    extract_verified,
    has_basis,
    item_key,
    pending_issue_target,
)

_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
# Sections of a verdict that name something outstanding beside its pending items.
_OTHER_OUTSTANDING_RE = re.compile(r"^#{2,4}\s*(?:blocked by|missing capability)\b", re.IGNORECASE | re.MULTILINE)


def log(msg: str) -> None:
    closure.log(msg)


def _digest(body: str) -> str:
    return hashlib.sha256(body.replace("\r\n", "\n").strip().encode()).hexdigest()[:16]


def _condition_of(repo: str, waits_on: str, targets: list, checks: list) -> str | None:
    """The condition code can read for one pending item, among those the wait recorded or already met."""
    suffix = pending_issue_target(waits_on)
    if suffix is not None:
        ref = closure.resolve_pending_suffix(repo, suffix)
        target = waiting.resolve_target(repo, ref) if ref else None
        return waiting._condition(target) if target else None
    check = closure.parse_pending_check(waits_on)
    if check is None:
        return None
    # The wait may have corrected the workflow's repo or name: the recorded check is the one with the same primitive.
    same = [c for c in checks if c[0] == check[0]]
    exact = [c for c in same if c == check]
    found = exact or (same if len(same) == 1 else [])
    return waiting._check_condition(found[0]) if found else None


def _record_allows(subject: Item, conditions: list, full_text: str, extra_evidence: str) -> bool:
    """record_gate() at the time a pending verdict is recorded. An `[unverifiable]` or `[unjudgeable]` entry that is
    one of the pending items is not counted: attempt() reads that item's condition before it closes. A `[fail]`, and
    any other unmet entry, still blocks."""
    verification = record_in(extra_evidence)
    if verification is None:
        return True
    named = {item_key(i) for i, _ in conditions}

    def pending_item(entry: str) -> bool:
        return item_key(entry) in named or any(_answers(subject, entry, c) for _, c in conditions)

    left = tuple(
        r for r in verification.results if r.status not in (UNVERIFIABLE, UNJUDGEABLE) or not pending_item(r.item)
    )
    if not left:
        return True
    return closure.record_gate("CLOSE", full_text, format_record(VerificationRecord(left)))[0] == "CLOSE"


def record(
    item: Item,
    workdir,
    input_key: str,
    pending: list,
    targets: list,
    checks: list,
    full_text: str,
    comment: str,
    extra_evidence: str = "",
) -> bool:
    """Stores what a pending verdict checked. Writes nothing when an item is neither verified nor pending on a
    condition code can read, or the verification record in `extra_evidence` has another item unmet: that verdict's
    wait ends at the closer."""
    named = {item_key(i) for i, _ in pending}
    if not has_basis(full_text) or any(basis_item(u) not in named for u in extract_unproven(full_text)):
        return False
    if (
        extract_gaps(full_text)
        or extract_pending_unparsed(full_text)
        or parse_elsewhere_blocks(full_text)
        or _OTHER_OUTSTANDING_RE.search(full_text)
    ):
        return False
    conditions = [(i, _condition_of(item.repo, w, targets, checks)) for i, w in pending]
    if any(c is None for _, c in conditions) or not _record_allows(item, conditions, full_text, extra_evidence):
        return False
    try:
        head = closure._run(["git", "rev-parse", "HEAD"], cwd=workdir)
    except OSError as e:
        log(f"close by code: {item.repo}#{item.number} checked commit unread: {e!r}")
        return False
    sha = str(head.stdout or "").strip() if head.returncode == 0 else ""
    if not _FULL_SHA_RE.match(sha):
        return False
    facts = {
        "sha": sha,
        "input": input_key,
        "comment": _digest(comment),
        "verified": [v for v in extract_verified(full_text) if v not in named],
        "pending": [[i, c] for i, c in conditions],
    }
    return waiting.update_record(item, closer_check=facts)


def _completed(repo: str, target) -> bool:
    """True only for a PR read as merged or an issue read as closed as completed."""
    result = closure._run(["gh", "api", f"repos/{target[0]}/issues/{target[1]}"], env=env_for(target[0]))
    data = waiting.json_answer(result)
    if not isinstance(data, dict) or str(data.get("state")).lower() != "closed":
        return False
    if data.get("pull_request"):
        return bool(data["pull_request"].get("merged_at"))
    return data.get("state_reason") == "completed"


def _met(repo: str, condition: str) -> bool:
    target = waiting._parse_condition(condition)
    if target is not None:
        return waiting.is_met(target, repo) and _completed(repo, target)
    check = waiting._parse_check(condition)
    if check is None or waiting.check_met(check) is not True:
        return False
    if check[0] != "issue_closed":
        return True
    ref = waiting.resolve_target(repo, check[1][0])
    return ref is not None and _completed(repo, ref)


def _answers_workflow(subject: Item, text: str, args: tuple) -> bool:
    """workflow_succeeded's part of _answers(). An item that names a branch or the merge commit is answered only when
    the condition is at the one delivering PR's merge commit on the repo's default branch, both read here."""
    repo, workflow, sha = (a.casefold() for a in args)
    name = re.escape(re.sub(r"\.ya?ml$", "", workflow))
    m = re.fullmatch(
        rf"(?P<owned>verified after merge \(fleet-owned\): )?"
        rf"(?:the )?{name}(?:\.ya?ml)?(?: workflow)?(?: run)?(?: on (?P<branch>[\w./-]+))?"
        rf" (?:is green|goes green|passes|succeeds)(?P<merge> (?:for|on) the merge commit)?"
        rf"(?P<observable>\. observable as workflow_succeeded\({re.escape(repo)}, {name}(?:\.ya?ml)?, "
        rf"the merge commit\))?",
        text,
    )
    if m is None:
        return False
    if not any(m.groups()):
        return True
    if repo != subject.repo.casefold():
        return False
    from consumer.escalate import _default_branch

    branch = _default_branch(subject.repo)
    if not branch or (m["branch"] and m["branch"] != branch.casefold()):
        return False
    prs = waiting._referencing_prs(subject.repo, subject.number)
    merged = [commit for commit, base in prs or [] if base == branch]
    # None, unread or several delivering PRs: which commit "the merge commit" is would be a guess.
    return len(merged) == 1 and merged[0].casefold() == sha


def _answers(subject: Item, item: str, condition: str) -> bool:
    """True only when the pending item says no more than what its condition checks, so a met condition is the answer
    to it. Matches the whole item: any other wording is a behaviour someone has to observe. `delivered`, `agent_ran`
    and `time_reached` only say an observation can now be made, so they answer no item."""
    repo, text = subject.repo, item_key(item)
    target = waiting._parse_condition(condition)
    check = waiting._parse_check(condition)
    if check and check[0] in ("issue_closed", "pr_merged") and len(check[1]) == 1:
        target = waiting.resolve_target(repo, check[1][0])
    if target is not None:
        m = re.fullmatch(
            r"(?:the )?(?:(?:pr|pull request|issue) )?((?:[\w./-]+)?#\d+) (?:is |has been )?"
            r"(?:merged|closed|completed)(?: as completed)?",
            text,
        )
        named = waiting.resolve_target(repo, m.group(1)) if m else None
        return named is not None and (named[0].casefold(), named[1]) == (target[0].casefold(), target[1])
    if check is None:
        return False
    primitive, args = check[0], [a.casefold() for a in check[1]]
    exists = r" (?:exists|is published|has been published|is cut|has been cut|is out)"
    if primitive == "release_published" and len(args) == 2:
        form = rf"(?:a |the )?release(?: {re.escape(args[1])})?{exists}"
    elif primitive == "tag_exists" and len(args) == 2:
        form = rf"(?:the )?(?:git )?tag(?: {re.escape(args[1])})? (?:exists|is pushed|has been pushed)"
    elif primitive == "npm_published" and len(args) == 2:
        form = rf"{re.escape(args[0])}(?:@| ){re.escape(args[1])} (?:is |has been )?published(?: (?:on|to) npm)?"
    elif primitive == "workflow_succeeded" and len(args) == 3:
        return _answers_workflow(subject, text, check[1])
    else:
        return False
    return re.fullmatch(form, text) is not None


def _head_of_default_branch(repo: str) -> tuple[str, str] | None:
    from consumer.escalate import _default_branch

    branch = _default_branch(repo)
    if not branch:
        return None
    result = closure._run(["gh", "api", f"repos/{repo}/commits/{branch}", "--jq", ".sha"], env=env_for(repo))
    sha = str(result.stdout or "").strip() if result.returncode == 0 else ""
    return (branch, sha) if _FULL_SHA_RE.match(sha) else None


def _why_not(item: Item, rec: dict) -> tuple[str, str, str]:
    """(why the closer must run, "", "") or ("", what was read, the issue body) when every fact still holds."""
    facts = rec.get("closer_check")
    if rec.get("reason") != waiting.CLOSER_PENDING_REASON or not isinstance(facts, dict):
        return "no recorded facts from the closer's last verdict", "", ""
    pending = facts.get("pending")
    if (
        not (
            isinstance(pending, list)
            and pending
            and all(isinstance(p, list) and len(p) == 2 and all(isinstance(v, str) for v in p) for p in pending)
        )
        or not isinstance(facts.get("verified"), list)
        or not all(isinstance(facts.get(k), str) and facts[k] for k in ("sha", "input", "comment"))
    ):
        return "the recorded facts are unreadable", "", ""
    unanswered = [i for i, c in pending if not _answers(item, i, c)]
    if unanswered:
        return f"a pending item is more than its condition checks, so it needs observing: {unanswered[0]}", "", ""

    comments = fetch_raw_comments(item.repo, item.number)
    if comments is None:
        return "its comments could not be read", "", ""
    later = [c for c in comments if not (trusted_comments([c]) and waiting.is_record_comment(c.get("body")))]
    if not later or not trusted_comments([later[-1]]) or _digest(later[-1].get("body") or "") != facts["comment"]:
        return "the closer's verdict is not the latest comment", "", ""

    issue = closure.fetch_issue(item.repo, item.number)
    if issue is None or closure.is_closed(issue):
        return "the issue could not be read, or is closed", "", ""
    filed = waiting.json_answer(
        closure._run(["gh", "api", f"repos/{item.repo}/issues/{item.number}"], env=env_for(item.repo))
    )
    if not isinstance(filed, dict) or not trusted_issues([filed], owners=True):
        return "its author could not be read, or is neither the fleet nor an owner", "", ""
    title, body = issue.get("title", ""), issue.get("body", "")
    if no_verdict.input_key(title, body, owner_input(item).inputs()) != facts["input"]:
        return "the issue or the owner's input has changed", "", ""

    head = _head_of_default_branch(item.repo)
    if head is None:
        return "the default branch could not be read", "", ""
    if head[1] != facts["sha"]:
        return "the default branch has changed", "", ""
    unmet = [c for _, c in pending if not _met(item.repo, c)]
    if unmet:
        return f"{unmet[0]} is not read as met", "", ""

    verified = "\n".join(f"- {v}" for v in facts["verified"]) or "- (none besides the pending items)"
    met = "\n".join(f"- {i} -- met: {c}" for i, c in pending)
    read = (
        f"`{head[0]}` is still at `{head[1]}`, the commit the closer checked, and the issue and the owner's "
        f"input are unchanged.\n\nVerified by the closer then:\n{verified}\n\nPending then, read as met now:\n"
        f"{met}"
    )
    return "", read, body


def _gate_blocks(item: Item, body: str) -> str:
    """Why one of the gates a closer CLOSE passes blocks this close, "" when none does. A gate that cannot be read
    blocks."""
    if closure.live_instance_gate(body, item.repo) is not None:
        return "a live instance has not moved, or could not be read"
    if closure.owner_blocks_close(item.repo, item.number) is not None:
        return "an owner comment blocks the close, or could not be read"
    owed = closure.unanswered_owner_scope(item.repo, item.number)
    if owed is COULD_NOT_READ or owed:
        return "owner-only scope is unanswered, or could not be read"
    return ""


def close(item: Item, body: str, read: str) -> str | None:
    """The one close-by-code step: passes the gates, posts `read` and closes through the CLOSED transition. None when
    a gate blocks or a write fails: the closer's."""
    why = _gate_blocks(item, body)
    if why:
        log(f"close by code: {item.repo}#{item.number} left to the closer: {why}")
        return None
    if not closure.post_issue_comment(
        item.repo,
        item.number,
        (
            "Closure check: **CLOSE** -- closing this issue, settled by code with no closer run.\n\n"
            f"{read}\n\n(via {PRODUCT_NAME})"
        ),
    ):
        return None
    if not apply_route("closer", "CLOSE", item.repo, item.number):
        return None
    labelled = apply_label(item.repo, item.number, "closed-by-fleet")
    return f"CLOSE: closed by code{'' if labelled else '  (label FAILED)'}"


def close_if_met(repo: str, number: int) -> str | None:
    """Closes an open issue, filed by the fleet or an owner, whose condition code reads as met, and returns the
    outcome; None when the issue goes on as it would without this step."""
    try:
        filed = waiting.json_answer(closure._run(["gh", "api", f"repos/{repo}/issues/{number}"], env=env_for(repo)))
        if not isinstance(filed, dict) or str(filed.get("state")).lower() != "open" or filed.get("pull_request"):
            return None
        if not trusted_issues([filed], owners=True):
            return None
        title, body = filed.get("title") or "", filed.get("body") or ""
        read = (merged_check.red_check_met(repo, number, title, body)
                or extensions.close_condition(repo, title, body))
        if read is None:
            return None
        return close(Item(repo, number), body, read)
    except pool.AgentDeferred:
        raise
    except Exception as e:  # noqa: BLE001 -- anything unexpected goes to the closer, never to "done"
        log(f"close by code: {repo}#{number} left to the closer: {e!r}")
        return None


def attempt(item: Item, rec: dict) -> str | None:
    """Closes the issue on the recorded facts and returns the outcome; None when the closer must run instead."""
    try:
        why, read, body = _why_not(item, rec)
        if why:
            log(f"close by code: {item.repo}#{item.number} left to the closer: {why}")
            return None
        return close(item, body, read)
    except pool.AgentDeferred:
        raise
    except Exception as e:  # noqa: BLE001 -- anything unexpected goes to the closer, never to "done"
        log(f"close by code: {item.repo}#{item.number} left to the closer: {e!r}")
        return None
