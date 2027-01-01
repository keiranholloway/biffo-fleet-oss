"""Given an issue nothing has triaged yet, decide whether it is well-specified enough to
hand to the implementer, or has a real, specific problem that needs a human first --
before any code is written, before the single-concurrency claim, before an implementer
ever checks anything out.

Mirrors consumer/closure.py's shape closely (checkout, run agent, extract, act on
verdict) -- kept as a separate module because triage and closure are genuinely different
lifecycle stages (is this ready to start vs. is this actually finished), not because the
code needs to differ much.

Deliberately runs AFTER the mechanical, cheap pre-filters (label and
state reads) -- no point spending an LLM judgement call on something a
label/state read would already have excluded or resolved for free.
"""
from __future__ import annotations
from consumer import run_item
from consumer.branding import PRODUCT_NAME

import sys
import re
import subprocess
from pathlib import Path

from consumer import fences, fleet_events, no_verdict, pool
from consumer.reads import COULD_NOT_READ
from consumer.environment_brief import with_safety_rule
from consumer.ci_evidence import default_branch_ci_evidence
from consumer.closure import check_issue_closure
from consumer.credentials import agent_env_for, env_for
from consumer.cross_repo import dispatch_cross_repo
from consumer.decision import post_decision_proposal
from consumer.dispatch import AGENT_TIMEOUT_SECONDS, agent_timeout_for, ORCHESTRATOR_HOME, run_bounded, killed, kill_reason, agent_output_path, checkout_pr, cleanup, read_result_text, write_dispatch_status
from consumer.epic import TRIAGE_EPIC_MARKER, dispatch_planner, resolve_target_repos
from consumer.epic_state import STATE_EPIC, current_issue_labels as epic_issue_labels, mark_as_epic
from consumer.escalate import decide
from consumer.routes import apply_route
from consumer.open_pr_dependency import (
    depend_on_open_pr, depend_on_target, parse_blocked_on, parse_blocked_targets, parse_missing_symbols,
    route_missing_symbols,
    resolve_release_prerequisites,
    parse_unresolved_prerequisites, route_to_open_pr,
)
from consumer.referenced_specs import fetch_referenced_specs_section
from consumer.owner_comments import owner_input
from consumer.transition import Item
from consumer import waiting
from consumer.repos import load_enabled_repos


def _target_met(repo_full_name: str, target: str) -> bool:
    """A named blocker that is already closed or merged is no wait (fails closed: unreadable is not met)."""
    resolved = waiting.resolve_target(repo_full_name, target)
    return resolved is not None and waiting.is_met(resolved, repo_full_name)


def log(msg: str) -> None:
    print(msg, flush=True)


def _run(args: list[str], cwd: Path | None = None, env: dict | None = None, timeout: int | None = None) -> subprocess.CompletedProcess:
    return run_bounded(args, cwd=cwd, env=env, timeout=timeout)


def resolve_bare_repo_name(name: str, enabled_repos) -> str | None:
    """Resolves a bare repo name (no owner) to its `owner/repo` if EXACTLY one enabled repo
    has that name (case-insensitive); zero or several matches -> None (never guess).
    """
    matches = [r for r in enabled_repos if r.split("/", 1)[-1].lower() == name.strip().lower()]
    return matches[0] if len(matches) == 1 else None


def find_bare_repo_mentions(text: str, enabled_repos) -> list[str]:
    """Every enabled `owner/repo` whose bare name appears in `text` and resolves
    unambiguously (exactly one enabled repo carries that bare name). Deterministic, done by
    the consumer so the agent never has to guess an owner.
    """
    found = set()
    for bare in {r.split("/", 1)[-1] for r in enabled_repos}:
        if re.search(rf"(?<![\w.-]){re.escape(bare)}(?![\w-])", text, re.IGNORECASE):
            resolved = resolve_bare_repo_name(bare, enabled_repos)
            if resolved:
                found.add(resolved)
    return sorted(found)


ASK_HEADER = re.compile(r"^###\s*Ask\b[^\n]*\n", re.MULTILINE | re.IGNORECASE)
_BLOCK_END = re.compile(r"^(?:###\s|VERDICT:)", re.MULTILINE | re.IGNORECASE)


def extract_ask(full_text: str) -> str | None:
    """The `### Ask` block a NOT_READY verdict must carry: the exact question for the human,
    plus options where there are any. None if absent or empty.
    """
    for header in reversed(list(ASK_HEADER.finditer(full_text))):
        body = fences.block_after(header, _BLOCK_END)
        if body.strip():
            return body.strip()
    return None


RESERVED_DECISION_HEADER = re.compile(r"^###\s*Reserved decision\b[^\n]*\n", re.MULTILINE | re.IGNORECASE)


def extract_reserved_decision(full_text: str) -> str | None:
    """The `### Reserved decision` block triage writes only when NOT_READY criterion 1
    (the issue's own text reserves a decision for a human) fired: the quoted text. None if
    absent or empty -- the other NOT_READY reasons never carry it. No second LLM call."""
    for header in reversed(list(RESERVED_DECISION_HEADER.finditer(full_text))):
        body = fences.block_after(header, _BLOCK_END)
        if body.strip():
            return body.strip()
    return None


@with_safety_rule
def build_triage_brief(
    issue_title: str,
    issue_body: str,
    workdir: Path,
    owner_comments_text: str = "",
    referenced_specs_text: str | list[str] = "",
    resolved_repos: list[str] | None = None,
    ci_evidence: str = "",
) -> str:
    """States the issue's full stated need (title + body, not trimmed) and the absolute
    path to the checked-out subject repo at its current default branch -- there is no
    diff or prior decision to hand over, same shape as closure.build_closure_brief().

    owner_comments_text (see consumer/owner_comments.py) carries any comments a human repo
    owner/maintainer actually posted on the issue -- never the fleet's own comments, never
    every comment unfiltered -- as a separate, clearly labelled section: a real correction
    posted as a comment (confirming a release, naming a corrected fix sequence) must not be
    invisible to triage just because it landed after the body was written. Empty string
    (the default) omits the section entirely, exactly as before this existed.

    ci_evidence is the default branch's CI results (ci_evidence.default_branch_ci_evidence), the closer's own
    section: without it triage can ask the owner how to clear an audit failure while `dev`'s
    `JS (lint, types, test, audit)` is passing.
    """
    if isinstance(referenced_specs_text, (list, tuple)):
        # Both branches added a 5th positional parameter (referenced specs text vs. resolved
        # repos); a list in that slot is the resolved-repos form, kept working for callers.
        resolved_repos, referenced_specs_text = list(referenced_specs_text), ""
    return (
        f'The repository to check is checked out at: {workdir}\n\n'
        f'Decide whether this issue is ready to hand to an implementer:\n\n'
        f'Title: {issue_title}\n\n'
        f'Body:\n{issue_body}'
        f'{owner_comments_text}'
        f'{referenced_specs_text}{ci_evidence}\n\n'
        f'{_resolved_repos_section(resolved_repos)}'
        "Check whether the issue's own text reserves a decision for a human, and whether "
        "everything concrete it names actually exists in this checkout. "
        "If the issue is correctly waiting on a named prerequisite (an issue, a release, a "
        "deploy), that is BLOCKED_ON, never NOT_READY. Never ask the owner whether to wait. "
        "If the code or fix lives in a still-open PR (e.g. a symbol or file the issue needs exists "
        "only on that PR's branch), that is BLOCKED_ON with `### Blocked on: #N`; if you cannot "
        "name the PR, list each missing symbol or file as `### Missing symbol: <name>` and the "
        "fleet will check the open PRs' diffs itself."
    )


def _resolved_repos_section(resolved_repos: list[str] | None) -> str:
    if not resolved_repos:
        return ""
    lines = "\n".join(f"- {r}" for r in resolved_repos)
    return (
        "Enabled repos whose bare name appears in the issue and resolves unambiguously "
        "(exactly one enabled match) -- treat each as explicitly named, even without owner/:\n"
        f"{lines}\n\n"
    )


def run_triage_check(workdir: Path, brief: str, repo_full_name: str, timeout: int | None = None,
                     result: dict | None = None) -> tuple[str | None, str]:
    """Runs consumer/runner/ (triage) and bin/extract_verdict.py triage from ORCHESTRATOR_HOME,
    exactly as run_closure_check() in closure.py does for the closer -- with the correct
    GH_TOKEN for repo_full_name's owner in its environment, plus read-only CloudWatch
    Logs/Metrics access when configured (agent_env_for) -- because an issue can look plausible until you check whether the live
    symptom it cites has actually been measured, which the checkout alone can't answer. `timeout`
    overrides the repo's wall-clock cap; with no token, result["cause"] names why (one of no_verdict.CAUSES).
    """
    result = {} if result is None else result
    timeout = timeout or agent_timeout_for(repo_full_name)
    output_path = agent_output_path("triage")
    try:
        try:
            run = _run(
                [sys.executable, "-m", "consumer.runner", "triage", brief, str(output_path), str(workdir)],
                cwd=ORCHESTRATOR_HOME,
                env=agent_env_for(repo_full_name),
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as e:
            log(f"triage: triage agent {kill_reason(e, timeout)}")
            result["cause"] = no_verdict.cause_of_kill(e)
            return None, killed("triage agent", e)
        if run.returncode != 0 or not output_path.exists():
            result["cause"] = no_verdict.NO_OUTPUT
            return None, "(the triage agent produced no output at all)"

        full_text = read_result_text(output_path)

        extract = _run(
            ["python3", str(ORCHESTRATOR_HOME / "bin" / "extract_verdict.py"), "triage", str(output_path)],
            cwd=ORCHESTRATOR_HOME,
        )
        if extract.returncode != 0:
            result["cause"] = no_verdict.NO_VERDICT_LINE
            return None, full_text
        return extract.stdout.strip(), full_text
    finally:
        cleanup(output_path.parent)


def post_issue_comment(repo_full_name: str, issue_number: int, body: str) -> bool:
    result = _run(
        ["gh", "issue", "comment", str(issue_number), "--repo", repo_full_name, "--body", body],
        env=env_for(repo_full_name),
    )
    return result.returncode == 0


def _post_comment_for_decide(repo_full_name: str, issue_number: int, body: str) -> bool:
    return post_issue_comment(repo_full_name, issue_number, body)


def _needs_human_outcome(labelled: bool) -> str:
    if labelled:
        return "labelled needs-human, this needs your attention"
    return "tried to label needs-human but the label FAILED; this still needs your attention"


def _blocked_outcome(repo_full_name: str, issue_number: int, issue_title: str, issue_body: str,
                     targets: list[str], ok: list[bool], full_text: str, workdir, claimed: bool = False) -> str:
    """The BLOCKED_ON outcome. A wait that could not be recorded is a fault, never an outcome: the
    issue must leave triage with a state, so unless it already carries one other than `ready` (wait_on's
    own refusal escalates) it goes to needs-human with a comment naming the target(s). `ready` alone is
    no route: the next claim pass would triage the issue again for as long as the write keeps failing.
    `claimed`: the caller is the implementer's open-PR check, holding the claim, so in-progress is no route
    either (releasing the claim would put the issue back to `ready`). Labels or owner answers that cannot be read
    leave the step for redelivery (pool.RecordUnread)."""
    names = ", ".join(targets)
    if all(ok):
        return f"BLOCKED_ON: {names} (wait recorded)"
    from consumer.issue_state import IN_PROGRESS_LABELS, RECOGNISED_STATE_LABELS, STATE_READY, current_issue_labels

    labels = current_issue_labels(repo_full_name, issue_number)
    if labels is None:  # not "no state": it may already carry one, and would be parked over it
        pool.defer(f"{repo_full_name}#{issue_number}: its labels could not be read", pool.RecordUnread)
    no_route = {STATE_READY} | (IN_PROGRESS_LABELS if claimed else set())
    if labels is not None and labels & (RECOGNISED_STATE_LABELS - no_route):
        return f"BLOCKED_ON: {names} (wait FAILED; issue already has a state)"
    failed = [t for t, good in zip(targets, ok) if not good] or targets
    why = (f"the wait on {', '.join(failed)} could not be recorded (the target could not be linked or "
           "the wait record could not be written)")
    item = Item(repo_full_name, issue_number)
    found = f"{'The open-PR check before implementing' if claimed else 'Triage'} found this issue blocked on {names}"
    answer = waiting.unacted_answer(item)
    if answer is COULD_NOT_READ:  # never a new proposal over an answer that may be there
        pool.defer(f"{repo_full_name}#{issue_number}: its owner answers could not be read", pool.RecordUnread)
    labelled = decide(
        # With an owner answer not yet acted on, a proposal is skipped and nothing is labelled: post the fault itself.
        item, context=f"Title: {issue_title}\n\n{issue_body}", propose=answer is None,
        reserved=f"{found}, but {why}. Decide what it should wait on, or release it.",
        fallback_comment=(f"{found}, but {why}. Labelled needs-human so it is "
                          "not left without a state; fix or remove the dependency and the fleet will pick it up again."
                          f"\n\n(via {PRODUCT_NAME})"),
        agent=None if claimed else "triage", outcome=None if claimed else "NOT_READY", workdir=workdir,
        post_comment=_post_comment_for_decide)
    return f"BLOCKED_ON: {names} (wait FAILED), {labelled.describe()}"


def format_not_ready_comment(full_text: str, labelled: bool = True, ask: str | None = None) -> str:
    ask_section = f"**What we need from you:**\n\n{ask}\n\n" if ask else ""
    return (
        f"Triage check: **NOT_READY** -- {_needs_human_outcome(labelled)}.\n\n"
        f"{ask_section}"
        f"<details><summary>Full reasoning</summary>\n\n{full_text}\n\n</details>\n\n"
        f"(via {PRODUCT_NAME}'s triage check -- a fresh read of the issue and the current "
        "checkout, before any implementer is dispatched)"
    )


def format_epic_comment(full_text: str) -> str:
    return (
        f"{TRIAGE_EPIC_MARKER} -- recognised as a tracker for multiple pieces of work, "
        f"not a single bounded unit.\n\n"
        f"<details><summary>Full reasoning</summary>\n\n{full_text}\n\n</details>\n\n"
        "Dispatching the planner for a decomposition proposal now -- see "
        f"consumer/epic.py. (via {PRODUCT_NAME}'s triage check)"
    )


def _held_wait(repo_full_name: str, issue_number: int) -> str | None:
    """Triage may add waits but never drop one it did not create: an item still waiting on an open item stays
    `waiting` on it when triage reads the body as READY. None when nothing is open. A record that cannot be read is
    never "nothing open" (a held item would be released to `ready`): the step is left for redelivery
    (pool.RecordUnread)."""
    from consumer import waiting

    try:
        open_ = waiting.open_waits(Item(repo_full_name, issue_number))
    except Exception:  # noqa: BLE001
        open_ = COULD_NOT_READ
    if open_ is COULD_NOT_READ:
        pool.defer(f"{repo_full_name}#{issue_number}: its record could not be read, so its waits are unknown",
                   pool.RecordUnread)
    if not open_:
        return None
    return f"READY: left waiting -- recorded wait on open {', '.join(open_)} is kept"


def _existing_labels(repo_full_name: str, issue_number: int) -> set:
    """The issue's labels. Labels that cannot be read are never "no labels" (an epic would then take the triage token
    instead of the planner): the triage is left for redelivery (pool.RecordUnread)."""
    try:
        labels = epic_issue_labels(repo_full_name, issue_number)
    except Exception:  # noqa: BLE001 -- no credentials for the repo
        labels = None
    if labels is None:
        pool.defer(f"{repo_full_name}#{issue_number}: its labels could not be read", pool.RecordUnread)
    return set(labels)


def _check_ready_for_triage(repo_full_name: str, issue_number: int, issue_title: str, issue_body: str, default_branch: str,
                           keep_ready: bool = False) -> str:
    """The whole pipeline: checkout the current default branch, run the triage agent, act
    only on a confident verdict.

    READY sets the issue to `ready`, the entry point the existing claim/implement
    pipeline already picks up automatically (issue_state.claim_ready_issue(),
    poll.dispatch_issue()) -- no separate trigger needed. NOT_READY comments with the
    specific finding and routes to `needs-human`, mirroring check_issue_closure()'s own
    NOT_CLOSE handling: a real, confirmed problem is not left to sit silently. EPIC marks
    the issue with epic_state.mark_as_epic() and immediately dispatches the planner
    inline (consumer.epic.dispatch_planner) -- event-driven, not swept: this call already
    runs off a real `issues.opened` webhook, so there's no reason to wait for a periodic
    sweep to notice what this function already knows right now (periodic sweeps are avoided
    unless there are gaps and reasons it cannot be done inline). CROSS_REPO files
    the real fix in the repo the issue itself named and closes this one -- zero human
    involvement: NOT_READY otherwise always routed to
    needs-human regardless of why, even when the issue's own text said no decision was
    reserved for a human at all. LOOKS_DONE hands triage's own findings to the closer
    (consumer.closure.check_issue_closure) for independent verification: triage's own reasoning can say outright "the resync ... looks
    done", but NOT_READY would have parked it at needs-human anyway. Only if the closer,
    armed with that evidence, still can't confirm it does this reach needs-human -- a
    genuinely earned stop condition, not a default. A run without a verdict, with a NOT_READY that has no
    `### Ask`, or with a BLOCKED_ON that has neither a `### Blocked on:` target nor an
    `### Unresolved prerequisite:`, and no other route, is routed by no_verdict.settle(): counted, retried once,
    then the issue waits on a fleet gap.
    """
    from consumer.discard_pr import resolved_discards
    discarded = resolved_discards(repo_full_name, issue_number, issue_title, issue_body)
    if discarded is COULD_NOT_READ:  # not "none discarded": triage would wait on a PR the owner said to discard
        pool.defer(f"{repo_full_name}#{issue_number}: the owner's decision could not be read", pool.RecordUnread)
    workdir = None

    def wait_failed(targets: list[str], ok: list[bool]) -> str:
        return _blocked_outcome(repo_full_name, issue_number, issue_title, issue_body, targets, ok, "", workdir)

    blocked = route_to_open_pr(repo_full_name, issue_number, issue_title, issue_body, exclude=discarded,
                               on_failed=wait_failed)
    if blocked:
        return blocked

    from consumer.owner_only import hold, is_owner_only
    if is_owner_only(issue_body):
        # Deterministic: the body says there is nothing to build, so no triage judgement and never `ready`.
        return hold(repo_full_name, issue_number, issue_title, issue_body, default_branch)

    from consumer.live_done_when import is_live_only
    if is_live_only(issue_body):
        # Deterministic: the body's own Done-when has only live items and no code change, so
        # the implementer can never act on it -- route to the verifier lane without asking.
        from consumer.verify import verify_live_issue
        outcome = verify_live_issue(repo_full_name, issue_number, issue_title, issue_body, default_branch,
                                    extra_evidence="Triage (deterministic): every open Done-when item is live; no code change remains.",
                                    fallback_items=(issue_title,))
        if not outcome.startswith("NONE"):
            return outcome
        return f"VERIFY: left untouched ({outcome})"

    workdir = checkout_pr(repo_full_name, default_branch)
    write_dispatch_status(workdir, repo_full_name, issue_number, "triaging")
    try:
        owner = owner_input(Item(repo_full_name, issue_number))
        owner_comments_text = owner.section()
        referenced_specs_text = fetch_referenced_specs_section(repo_full_name, issue_number, issue_body)
        resolved = find_bare_repo_mentions(f"{issue_title}\n{issue_body}\n{owner_comments_text}", load_enabled_repos())
        ci = default_branch_ci_evidence(repo_full_name, default_branch, f"{issue_title}\n{issue_body}\n{owner_comments_text}")
        brief = build_triage_brief(issue_title, issue_body, workdir, owner_comments_text, referenced_specs_text, resolved, ci)
        routed: dict = {}  # what unusable() read or did for the run it accepted

        def unusable(value) -> bool:
            """True for a run settle() counts as one without a verdict: no token, or a NOT_READY with no
            `### Ask`, or a BLOCKED_ON with no `### Blocked on:` target and no `### Unresolved prerequisite:`,
            that is not routed without one (an epic goes to the planner, a missing symbol that an open PR adds
            to a wait on that PR)."""
            routed.clear()
            token, full_text = value
            if token is None:
                return True
            if token == "NOT_READY":
                if extract_ask(full_text) is not None:
                    return False
                lacks = "an ask"
            elif token == "BLOCKED_ON":
                if parse_blocked_targets(full_text, repo_full_name) or parse_unresolved_prerequisites(full_text):
                    return False
                lacks = "a target or an unresolved prerequisite"
            else:
                return False
            labels = _existing_labels(repo_full_name, issue_number)
            if STATE_EPIC in labels:
                routed["labels"] = labels
                return False
            routed["symbol"] = route_missing_symbols(
                repo_full_name, issue_number, workdir, default_branch, parse_missing_symbols(full_text),
                on_failed=wait_failed)
            if routed["symbol"]:
                return False
            log(f"triage: {repo_full_name}#{issue_number} {token} without {lacks}, counted as no verdict")
            return True

        settled = no_verdict.settle(
            Item(repo_full_name, issue_number), "triage",
            no_verdict.input_key(issue_title, issue_body, owner.inputs()),
            lambda timeout, result: run_triage_check(workdir, brief, repo_full_name, timeout=timeout, result=result),
            missing=unusable, resume=no_verdict.RESUME_TRIAGE)
        token, full_text = settled.value
        if settled.waiting:
            return settled.waiting
        if token:
            fleet_events.stage(repo_full_name, issue_number, fleet_events.TRIAGED)

        # An issue that already carries `epic` always goes to the planner, whatever the agent
        # answered: the owner's approval of the decomposition is never skipped by a triage judgement.
        existing_labels = routed.get("labels") or _existing_labels(repo_full_name, issue_number)
        if STATE_EPIC in existing_labels and token != "EPIC":
            print(f"triage: {repo_full_name}#{issue_number} already carries `epic`; token {token} overridden -> planner", flush=True)
            plan_outcome = dispatch_planner(
                repo_full_name, issue_number, issue_title, issue_body, default_branch,
                target_repos=resolve_target_repos(repo_full_name, f"{issue_title}\n{issue_body}\n{full_text}"),
            )
            return f"EPIC: already labelled epic (triage said {token}), planner: {plan_outcome}"

        if token in ("BLOCKED_ON", "NOT_READY"):
            via_symbol = routed.get("symbol") or route_missing_symbols(
                repo_full_name, issue_number, workdir, default_branch, parse_missing_symbols(full_text),
                on_failed=wait_failed)
            if via_symbol:
                return via_symbol

        if token == "BLOCKED_ON":
            targets = parse_blocked_targets(full_text, repo_full_name)
            pr_nums = set(parse_blocked_on(full_text))  # `### Blocked on: #N` (this-repo PR/issue)
            log_blocked = [t for t in targets if t.startswith("#") and int(t[1:]) in pr_nums]
            if log_blocked:
                print(f"triage: BLOCKED_ON local targets {log_blocked}", flush=True)
            if not targets:
                # unusable() counted or routed a run that has neither a target nor an unresolved prerequisite.
                # A prerequisite that cannot be resolved to a concrete issue is the only
                # BLOCKED_ON that becomes an ask -- and the ask names what is unresolvable.
                unresolved = parse_unresolved_prerequisites(full_text)
                # Triage could not name the producing issue: try to resolve the release/deploy
                # to one deterministically before ever asking the owner.
                targets = resolve_release_prerequisites(
                    repo_full_name, issue_number, f"{issue_title}\n{issue_body}\n{owner_comments_text}", unresolved)
                if targets is COULD_NOT_READ:  # not "unresolved": the owner is not asked about a prerequisite unread
                    pool.defer(f"{repo_full_name}#{issue_number}: its release prerequisites could not be read",
                               pool.RecordUnread)
                if targets:
                    ok = [depend_on_target(repo_full_name, issue_number, t, "release resolved to its producing issue",
                                           until_closed=True) for t in targets]
                    return _blocked_outcome(repo_full_name, issue_number, issue_title, issue_body, targets, ok,
                                            full_text, workdir)
                ask = ("The issue waits on a prerequisite that could not be resolved to a concrete issue:\n"
                       + "\n".join(f"- {u}" for u in unresolved)
                       + "\n\nPlease name the issue (`#N` or `owner/repo#N`) that produces it.")
                labelled = decide(
                    Item(repo_full_name, issue_number), context=f"Title: {issue_title}\n\n{issue_body}", reserved=ask,
                    fallback_comment=format_not_ready_comment(full_text, True, ask),
                    agent="triage", outcome="NOT_READY", workdir=workdir, post_comment=_post_comment_for_decide)
                return f"NOT_READY: unresolvable prerequisite ({'; '.join(unresolved)}), {labelled.describe()}"
            met = [t for t in targets if _target_met(repo_full_name, t)]
            if met:
                targets = [t for t in targets if t not in met]
                if not targets:
                    labelled = apply_route("triage", "READY", repo_full_name, issue_number)
                    return (f"READY: every blocking target ({', '.join(met)}) is already closed or merged "
                            f"({'labelled ready' if labelled else 'label FAILED'})")
            ok = [depend_on_target(repo_full_name, issue_number, t, "named by triage") for t in targets]
            return _blocked_outcome(repo_full_name, issue_number, issue_title, issue_body, targets, ok, full_text, workdir)

        if token == "NOT_READY":
            ask = extract_ask(full_text)  # never None here: unusable() counted or routed a run without one
            reserved = extract_reserved_decision(full_text) or ask
            from consumer import waiting

            answer = waiting.unacted_answer(Item(repo_full_name, issue_number))
            if answer is COULD_NOT_READ:  # never ask again over an answer that may be there
                pool.defer(f"{repo_full_name}#{issue_number}: its owner answers could not be read", pool.RecordUnread)
            if answer is not None:
                # The owner answered and no agent but triage has run since: it is not asked again.
                print(f"triage: {repo_full_name}#{issue_number} NOT_READY after an unacted owner answer -- proceeding on it", flush=True)
                held = _held_wait(repo_full_name, issue_number)
                if held:
                    return held
                labelled = apply_route("triage", "READY", repo_full_name, issue_number)
                return f"READY: owner's answer already resolves the question ({'labelled ready' if labelled else 'label FAILED'})"
            from consumer import extensions

            bounced = extensions.triage_bounce(repo_full_name, issue_number, issue_body, ask, full_text)
            if bounced is not None:
                return bounced  # a routed issue triage cannot use goes back to the instance, never parked here
            labelled = decide(
                Item(repo_full_name, issue_number), context=f"Title: {issue_title}\n\n{issue_body}", reserved=reserved,
                fallback_comment=format_not_ready_comment(full_text, True, ask),
                agent="triage", outcome="NOT_READY", workdir=workdir, post_comment=_post_comment_for_decide)
            return f"NOT_READY: {labelled.describe()}"

        if token == "EPIC":
            marked = mark_as_epic(repo_full_name, issue_number)
            if not marked:
                return "EPIC: label FAILED, planner not dispatched"
            post_issue_comment(repo_full_name, issue_number, format_epic_comment(full_text))
            plan_outcome = dispatch_planner(
                repo_full_name, issue_number, issue_title, issue_body, default_branch,
                target_repos=resolve_target_repos(repo_full_name, f"{issue_title}\n{issue_body}\n{full_text}"),
            )
            return f"EPIC: marked as epic, planner: {plan_outcome}"

        if token == "CROSS_REPO":
            outcome = dispatch_cross_repo(repo_full_name, issue_number, full_text)
            return f"CROSS_REPO: {outcome}"

        if token == "VERIFY":
            # Triage's VERIFY is authoritative even when the body has no parseable live list
            # (prose-only live issues): the issue itself is the item.
            from consumer.verify import verify_live_issue
            outcome = verify_live_issue(repo_full_name, issue_number, issue_title, issue_body, default_branch,
                                        extra_evidence=full_text, fallback_items=(issue_title,))
            if not outcome.startswith("NONE"):
                return outcome
            return f"VERIFY: left untouched ({outcome})"

        if token == "LOOKS_DONE":
            # The full closer, armed with triage's findings, routes its own outcome: it closes, waits on what is
            # missing (a deploy, an issue), runs the live verifier, or re-queues real gaps -- and asks the owner
            # only when nothing is observable. The cold check stayed silent and triage turned every "could not
            # confirm" into a decision (a real, repeated case).
            from consumer import close_by_code  # lazy: it imports the wait engine

            closure_outcome = close_by_code.close_if_met(repo_full_name, issue_number) or check_issue_closure(
                repo_full_name, issue_number, issue_title, issue_body, default_branch, extra_evidence=full_text,
                trigger=run_item.LOOKS_DONE,
            )
            return f"LOOKS_DONE: {closure_outcome}"

        if keep_ready:
            # The pre-claim re-triage of an issue that is already `ready`: write no label (a write
            # re-fires the ready hand-off); the caller goes on to the claim.
            from consumer.routes import finish_route
            finish_route("triage", "READY", repo_full_name, issue_number)
            return "READY: already ready, no label written"
        held = _held_wait(repo_full_name, issue_number)
        if held:
            return held
        labelled = apply_route("triage", "READY", repo_full_name, issue_number)
        return f"READY: {'labelled ready' if labelled else 'label FAILED'}"
    finally:
        cleanup(workdir)


def check_ready_for_triage(repo_full_name: str, issue_number: int, issue_title: str, issue_body: str,
                           default_branch: str, keep_ready: bool = False) -> str:
    """_check_ready_for_triage(), and a READY verdict is recorded against the issue's body so the issue is not
    triaged again while it stays `ready` with that body (budget.triaged_ready)."""
    from consumer import capability_gap
    held = capability_gap.held_for_owner(repo_full_name, issue_number, issue_title, issue_body, "triage")
    if held:  # no `ready` label, no planner: the owner decides a gap issue
        return held
    outcome = _check_ready_for_triage(repo_full_name, issue_number, issue_title, issue_body, default_branch,
                                      keep_ready=keep_ready)
    if outcome.startswith("READY"):
        from consumer import budget

        budget.record_triaged_ready(repo_full_name, issue_number, issue_body)
    return outcome
