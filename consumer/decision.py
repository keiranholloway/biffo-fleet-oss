"""Turn an already-found reserved decision into 2-4 named options plus a recommendation.

`propose_decision()` runs the decider agent (.claude/agents/decider.md) and returns the
formatted comment text -- callable on its own (e.g. from a future route_blocked() DECISION
branch) without depending on the triage or planner call sites. `post_decision_proposal()` is
the thin wrapper those two call sites share: propose, post, park at `needs-human`.

No decider verdict (or an unparseable proposal) means None / nothing posted, so the caller
falls back to its existing diagnosis path. No state or `decision-option-*` labels are added.
"""
from __future__ import annotations
from consumer.branding import PRODUCT_NAME

import re
import sys
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from consumer.credentials import env_for
from consumer.decision_options import RECOMMENDED_MARKER, DecisionOptions, parse_decision_options
from consumer.dispatch import AGENT_TIMEOUT_SECONDS, agent_timeout_for, ORCHESTRATOR_HOME, agent_output_path, checkout_pr, cleanup, read_result_text, run_bounded, killed, kill_reason, write_dispatch_status
from consumer.issue_state import STATE_NEEDS_HUMAN
from consumer.owner_comments import owner_input
from consumer.transition import Item, transition
from verdict.decider_tokens import extract as extract_decider_verdict

DECISION_COMMENT_MARKER = "Reserved-decision options proposed"
GITHUB_COMMENT_LIMIT = 65536  # characters GitHub accepts in one comment


def with_detail(comment: str, detail: str) -> str:
    """Appends `detail` (e.g. a pre-push hook's output) to a decision comment in a <details> block,
    untruncated up to GitHub's comment size limit."""
    detail = (detail or "").strip()
    if not detail:
        return comment
    head, tail = "\n\n<details><summary>Full failure detail</summary>\n\n```\n", "\n```\n\n</details>"
    room = GITHUB_COMMENT_LIMIT - len(comment) - len(head) - len(tail) - 100
    if room <= 0:
        return comment
    if len(detail) > room:
        detail = detail[-room:]  # the tail of a hook's output is the part that names the failing check
    return f"{comment}{head}{detail}{tail}"


def log(msg: str) -> None:
    print(msg, flush=True)


def build_decider_brief(context: str, reserved_text: str, workdir: Path, owner_comments_text: str = "") -> str:
    return (
        f"The repository to read is checked out at: {workdir}\n\n"
        f"Propose options for the decision this item reserves for a human. If the owner's comments or the "
        f"resolved decisions below already answer the question, do not ask it again: propose options only for "
        f"what is genuinely new (for example why an agent failed to carry out the ruling), or give no proposal.\n\n"
        f"Never offer an option that acts on a fleet work directory (a `.../work/implementer-<id>` checkout): "
        f"those directories are deleted when the dispatch ends.\n\n"
        f"Item (title + body):\n{context}{owner_comments_text}\n\n"
        f"Reserved-decision text already found (take it as given, do not re-diagnose):\n{reserved_text}"
    )


# A fleet checkout (`~/.cache/<fleet>/work/implementer-<id>`) is deleted when its dispatch ends: no option may send
# the owner to one.
_FLEET_WORKDIR = re.compile(r"(?:/work/|\b)(?:implementer|builder|rebaser|decider|prosecutor|closer)-[a-z0-9_]{6,}\b"
                            r"|biffo-fleet[\w.-]*/work\b")


def run_decider(workdir: Path, brief: str, repo_full_name: str) -> DecisionOptions | None:
    """Runs consumer/runner/ (decider); returns the parsed proposal only if the final verdict is
    OPTIONS and the proposal satisfies the parser's contract, else None."""
    output_path = agent_output_path("decider")
    try:
        try:
            run = run_bounded(
                [sys.executable, "-m", "consumer.runner", "decider", brief, str(output_path), str(workdir)],
                cwd=ORCHESTRATOR_HOME,
                env=env_for(repo_full_name),
                timeout=agent_timeout_for(repo_full_name),
            )
        except subprocess.TimeoutExpired as e:
            log(f"decision: decider {kill_reason(e, agent_timeout_for(repo_full_name))}; not retrying")
            return None
        if run.returncode != 0 or not output_path.exists():
            return None
        text = read_result_text(output_path)
        if extract_decider_verdict(text) != "OPTIONS":
            return None
        parsed = parse_decision_options(text)
        if parsed and any(_FLEET_WORKDIR.search(f"{o.name}\n{o.body}") for o in parsed.options):
            log("decision: a proposed option names a fleet work directory, which does not outlive its dispatch; dropped")
            return None
        return parsed
    finally:
        cleanup(output_path.parent)


def format_decision_comment(proposal: DecisionOptions) -> str:
    blocks = []
    for opt in proposal.options:
        title = f"### Option: {opt.name}" + (f" {RECOMMENDED_MARKER}" if opt.recommended else "")
        body = opt.body.replace(RECOMMENDED_MARKER, "").strip()
        blocks.append(f"{title}\n{body}")
    return (
        f"{DECISION_COMMENT_MARKER} -- labelled needs-human; this needs your decision.\n\n"
        f"**Decision:** {proposal.decision}\n\n"
        + "\n\n".join(blocks)
        + f"\n\n(via {PRODUCT_NAME}'s decider)"
    )


def _propose(repo_full_name: str, number: int, context: str, reserved_text: str,
             workdir: Path | None, default_branch: str | None, kind: str) -> DecisionOptions | None:
    own_workdir = None
    if workdir is None:
        if default_branch is None:
            raise ValueError("propose_decision needs workdir or default_branch")
        own_workdir = workdir = checkout_pr(repo_full_name, default_branch)
    write_dispatch_status(workdir, repo_full_name, number, "deciding")
    try:
        owner_text = owner_input(Item(repo_full_name, number, kind)).section()
        return run_decider(workdir, build_decider_brief(context, reserved_text, workdir, owner_text), repo_full_name)
    finally:
        if own_workdir is not None:
            cleanup(own_workdir)


def propose_decision(repo_full_name: str, number: int, context: str, reserved_text: str,
                     workdir: Path | None = None, default_branch: str | None = None, kind: str = "issue") -> str | None:
    """Runs the decider and returns the comment text, or None if it produced no usable
    proposal. Posts nothing and labels nothing. Pass `workdir` (a checkout the caller
    already has) or `default_branch` (checked out here, and cleaned up here)."""
    proposal = _propose(repo_full_name, number, context, reserved_text, workdir, default_branch, kind)
    return format_decision_comment(proposal) if proposal else None


def _post_comment(repo_full_name: str, number: int, body: str) -> bool:
    result = run_bounded(
        ["gh", "issue", "comment", str(number), "--repo", repo_full_name, "--body", body],
        env=env_for(repo_full_name),
    )
    return result.returncode == 0


def _newer_owner_comment(repo_full_name: str, number: int, since: str, kind: str = "issue") -> dict | None:
    """The newest owner comment on the item if it is newer than `since` (an ISO-8601 UTC
    timestamp, as GitHub writes createdAt), else None. Never raises."""
    try:
        comments = owner_input(Item(repo_full_name, number, kind)).comments
    except Exception:  # noqa: BLE001
        return None
    newest = max(comments, key=lambda c: c.get("createdAt") or "", default=None)
    if newest and (newest.get("createdAt") or "") > since:
        return newest
    return None


def post_decision_proposal(repo_full_name: str, number: int, context: str, reserved_text: str,
                           workdir: Path | None = None, default_branch: str | None = None, kind: str = "issue",
                           detail: str = "", since: str | None = None) -> str | None:
    """propose + post + park at needs-human. Returns an outcome string, or None when the
    decider gave no proposal or the comment could not be posted (nothing parked; the caller
    falls back to its existing diagnosis path).

    Immediately before posting, the owner's comments are read: if the newest is newer than
    `since` (when the outcome that called for a decision happened; default: when this call
    started), the owner has already answered -- nothing is posted and the comment goes to
    poll.owner_reply() as if it had just arrived."""
    since = since or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    from consumer import waiting

    answer = waiting.unacted_answer(Item(repo_full_name, number, kind)) if kind == "issue" else None
    if answer is not None:
        # The owner answered and no agent but triage has run since: asking again only loops the owner.
        log(f"decision: {repo_full_name}#{number} has an owner answer from {answer['at']} not yet acted on -- no proposal posted")
        return "proposal skipped, the owner's answer is not yet acted on"
    proposal = _propose(repo_full_name, number, context, reserved_text, workdir, default_branch, kind)
    if proposal is None:
        return None
    comment = format_decision_comment(proposal)
    newer = _newer_owner_comment(repo_full_name, number, since, kind)
    if newer is not None:
        from consumer.poll import owner_reply

        log(f"decision: owner already answered {repo_full_name}#{number} at {newer.get('createdAt')} -- proposal not posted")
        handled = owner_reply(Item(repo_full_name, number, kind), {**newer, "html_url": newer.get("url")},
                              context="owner answered before proposal")
        return f"proposal skipped, owner already answered: {handled}"
    comment = with_detail(comment, detail)
    if not _post_comment(repo_full_name, number, comment):
        return None
    labelled = transition(Item(repo_full_name, number, kind), STATE_NEEDS_HUMAN)
    return f"options proposed, {'labelled needs-human' if labelled else 'label FAILED'}"
