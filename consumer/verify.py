"""Post-merge live verification, dispatched from poll.py's merged-PR handling beside the
closure check. When the merged PR's linked issue has live done-when items (see
live_done_when.classify_issue_body), a verifier agent runs against the merged state with
the owner's live-test credentials, its verification record is posted on the issue as the
evidence comment, and the closer is then invoked with that evidence.

The merge event, or the issue's met wait on its PR, is the trigger; the waiting re-check re-runs one that was
cut off. Idempotent on redelivery: an evidence comment carrying this PR's marker means verification
happened, not the closer handoff, so while the issue is still `waiting` the closer runs on the posted record
(never the verifier again).
"""
from __future__ import annotations

import sys
import subprocess
from pathlib import Path

from consumer import capability_gap, intake, no_verdict, pool, run_item
from consumer.reads import COULD_NOT_READ
from consumer.environment_brief import with_safety_rule
from consumer.closure import check_issue_closure, fetch_issue, fleet_evidence_for, is_closed, post_issue_comment
from consumer.credentials import agent_env_for, env_for, with_browser
from consumer.dispatch import (
    AGENT_TIMEOUT_SECONDS, agent_timeout_for, ORCHESTRATOR_HOME, agent_output_path, checkout_pr, cleanup,
    install_dependencies, read_result_text, run_bounded, killed, kill_reason, write_dispatch_status,
)
from consumer.issue_ref import find_referenced_issue
from consumer.issue_state import STATE_WAITING, current_issue_labels
from consumer.epic_state import STATE_EPIC
from consumer.live_done_when import (
    UNJUDGEABLE, UNVERIFIABLE, ItemResult, VerificationRecord, classify_issue_body, format_record, parse_record,
    record_in,
)
from consumer import paid_gate, self_verify
from consumer.repos import load_enabled_repos
from consumer.owner_comments import fetch_raw_comments, owner_input, trusted_comments
from consumer.transition import Item

PR_MARKER_TEMPLATE = "<!-- biffo-verifier: repo={repo} pr={pr} -->"


def log(msg: str) -> None:
    print(msg, flush=True)


def marker_for(repo_full_name: str, pr_number: int) -> str:
    return PR_MARKER_TEMPLATE.format(repo=repo_full_name, pr=pr_number)


def already_verified(repo_full_name: str, issue_number: int, pr_number: int) -> str | bool | None:
    """The posted record (after the marker) if an evidence comment for this PR exists, else False; None if
    comments are unreadable."""
    comments = fetch_raw_comments(repo_full_name, issue_number)
    if comments is None:
        return None
    marker = marker_for(repo_full_name, pr_number)
    bodies = [b for b in ((c.get("body") or "") for c in trusted_comments(comments)) if marker in b]
    return (bodies[-1].split(marker, 1)[1].strip() or marker) if bodies else False


# A live item that asks for a test to pass against dev is checked by running it, not by looking for a link to a run
# someone else made (the spec existed, and the verifier recorded [fail] only
# because no green run was linked, never running it).
RUN_SPECS_LINE = (
    "\n\nWhen a live item asks for a test or spec to pass against dev, run it yourself against dev, setting the env "
    "vars it needs from your live credentials, and record the command and its result (pass, or fail with the "
    "output) as the evidence. A missing link to someone else's run is not a failure."
)


# A failure of the system under test is a `[fail]`, never `[unverifiable]`: dev
# end-to-end checks once recorded `[unverifiable]` for checks whose evidence was a real defect ("both dev Scout
# runs as founder ended `failed` in synthesis with 0 candidates"; the PRD writer timed out at 120s), so the closer said
# UNVERIFIED and the defect never reached the implementer.
FAIL_NOT_UNVERIFIABLE_LINE = (
    "\n\nWhen a live step cannot proceed because the system under test errors or fails (a run ends `failed`, a 5xx, a "
    "timeout, data the feature should produce is missing), that item is `fail`, with what failed as the evidence. "
    "`unverifiable` is only for when YOU lack access, credentials, a tool or a URL to check it, or when what you must "
    "observe is not due yet (the next scheduled run or publish): never end your run to wait for it, and never wait "
    "for it past your run's deadline; name `check(time_reached, <ISO-8601 UTC time>)` in a `### Blocked by` block."
)


@with_safety_rule
def build_verifier_brief(issue_title: str, issue_body: str, items: list[str], workdir: Path,
                         install_status: str = "", owner_comments_text: str = "", fleet_evidence: str = "") -> str:
    from consumer.abilities import brief_section

    status_line = f"\n\nDependency install status: {install_status}" if install_status else ""
    item_lines = "\n".join(f"- {i}" for i in items)
    return (
        f"The repository to verify is checked out at: {workdir}\n\n"
        f"Verify the live done-when items of this issue against the deployed or merged state:\n\n"
        f"Title: {issue_title}\n\nBody:\n{issue_body}{owner_comments_text}{fleet_evidence}\n\n"
        f"Live items to verify (record a pass/fail/unverifiable result for each):\n{item_lines}"
        f"{RUN_SPECS_LINE}{FAIL_NOT_UNVERIFIABLE_LINE}{brief_section('verifier')}{status_line}"
    )


def run_verifier(workdir: Path, brief: str, repo_full_name: str, timeout: int | None = None,
                 result: dict | None = None) -> tuple[str | None, str]:
    """Returns (record_text_or_None, full_text). record_text is the re-formatted record
    parsed from the agent's output, None when it produced no parseable record: the record is
    the verifier's verdict, and result["cause"] then names why (one of no_verdict.CAUSES)."""
    result = {} if result is None else result
    timeout = timeout or agent_timeout_for(repo_full_name)
    output_path = agent_output_path("verifier")
    try:
        try:
            run = run_bounded(
                [sys.executable, "-m", "consumer.runner", "verifier", brief, str(output_path), str(workdir)],
                cwd=ORCHESTRATOR_HOME,
                env=with_browser(agent_env_for(repo_full_name, include_live_test=True)),
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as e:
            log(f"verify: verifier {kill_reason(e, timeout)}")
            result["cause"] = no_verdict.cause_of_kill(e)
            return None, killed("verifier", e)
        if run.returncode != 0 or not output_path.exists():
            result["cause"] = no_verdict.NO_OUTPUT
            return None, "(the verifier produced no output at all)"
        full_text = read_result_text(output_path)
        # The record is read up to its last result line: a line the agent adds after it (seen: `VERDICT: fail`,
        # biffo-fleet#1282) is not part of the record and no longer discards it. A result or evidence line after an
        # unrecognised one does: the record is never passed on without it.
        record = record_in(full_text, reject_cut=True)
        if record is None or not record.results:
            result["cause"] = no_verdict.NO_VERDICT_LINE
            return None, full_text
        if self_verify.is_fleet_repo(repo_full_name):
            # There `[unjudgeable]` is self-verification's alone and calls for this agent (closure.verifier_ran()):
            # from the agent itself it is `unverifiable`, or its record would dispatch it again.
            record = VerificationRecord(tuple(
                ItemResult(r.item, UNVERIFIABLE, r.evidence) if r.status == UNJUDGEABLE else r
                for r in record.results))
        return format_record(record), full_text
    finally:
        cleanup(output_path.parent)


def verify_from_merged_pr(repo_full_name: str, pr_number: int, pr_body: str | None, base_ref: str, head_ref: str | None = None,
                          unverified: str = "", issue_number: int | None = None) -> str | None:
    """Returns None when this PR's issue has no live done-when items (caller then runs the
    ordinary closure check), else a human-readable outcome string (verification and closer
    handoff were handled here, or were skipped as already done). `unverified` (what the prosecutor could not
    check, closure.unverified_at_merge()) goes to the closer with the record. An issue, its comments or its labels that
    could not be read defer the step (pool.RecordUnread): never "not an issue", "not yet verified" or "still waiting"."""
    if issue_number is None:  # no waiting item was named: the issue the PR names
        issue_number = find_referenced_issue(pr_body, head_ref)
    if issue_number is None:
        return None
    issue = fetch_issue(repo_full_name, issue_number, strict=True)
    if issue is COULD_NOT_READ:  # not "not an issue": the closure check would run in place of the verifier
        pool.defer(f"{repo_full_name}#{issue_number}: the issue could not be read", pool.RecordUnread)
    if issue is None:
        return None
    if is_closed(issue):
        return f"issue #{issue_number} is closed: post-merge step not run"
    body = issue.get("body", "") or ""
    held = capability_gap.held_for_owner(repo_full_name, issue_number, issue.get("title", ""), body, "verifier")
    if held:  # a held review finding: no agent, the closer included
        return f"post-merge step not run: issue #{issue_number}: {held}"
    cls = classify_issue_body(body)
    items = list(cls.live_items) + list(cls.post_merge_items)
    if not items:
        return None

    done = already_verified(repo_full_name, issue_number, pr_number)
    if done is None:  # a returned string is acted on as an outcome and not redelivered: defer, never guess
        pool.defer(f"{repo_full_name}#{issue_number}: its comments could not be read to dedupe the verification",
                   pool.RecordUnread)
    title = issue.get("title", "")
    if done:
        labels = current_issue_labels(repo_full_name, issue_number)
        if labels is None:  # not "still waiting": the closer would run again on a handed-on issue
            pool.defer(f"{repo_full_name}#{issue_number}: its labels could not be read", pool.RecordUnread)
        if STATE_WAITING not in labels:
            return f"issue #{issue_number}: already verified for PR #{pr_number} and handed on -- skipped (redelivery)"
        closer = check_issue_closure(repo_full_name, issue_number, title, body, base_ref,
                                     extra_evidence=_with(done, unverified),
                                     trigger=run_item.VERIFIER)
        return f"issue #{issue_number}: already verified for PR #{pr_number}, closer not yet run; closer: {closer}"

    if self_verify.is_fleet_repo(repo_full_name):
        # Self-verification mode: the evidence is the fleet's own subsequent dispatches.
        record_text = self_verify.self_verify(
            items, repo_full_name, pr_number, load_enabled_repos() | {repo_full_name})
        if record_text is COULD_NOT_READ:  # no record: not a "not yet observed" one over comments it never read
            pool.defer(f"{repo_full_name}#{issue_number}: the comments self-verification judges by could not be read",
                       pool.RecordUnread)
        if record_text is None:
            return None
        evidence = f"{marker_for(repo_full_name, pr_number)}\n{record_text}"
        if not post_issue_comment(repo_full_name, issue_number, evidence):
            return f"issue #{issue_number}: evidence comment FAILED to post -- closer not invoked"
        closer = check_issue_closure(repo_full_name, issue_number, title, body, base_ref,
                                     extra_evidence=_with(record_text, unverified),
                                     trigger=run_item.VERIFIER)
        return f"issue #{issue_number}: self-verified, evidence posted; closer: {closer}"
    undelivered = delivery_gate(repo_full_name, issue_number)
    if undelivered is not None:
        return f"issue #{issue_number}: {undelivered}"
    items, held, held_note = paid_gate.gate(repo_full_name, issue_number, items)
    if held is not None:
        return f"issue #{issue_number}: {held}"
    fp = paid_gate.fingerprint_safe(repo_full_name, issue_number) if any(paid_gate.is_paid(i) for i in items) else None
    # The verifier checks every live item itself; owner comments reach it only as context (owner_input()).
    workdir = checkout_pr(repo_full_name, base_ref)
    write_dispatch_status(workdir, repo_full_name, issue_number, "verifying live")
    try:
        install_status = install_dependencies(workdir, env_for(repo_full_name), repo_full_name=repo_full_name,
                                              number=issue_number)
        owner = owner_input(Item(repo_full_name, issue_number))
        owner_text = owner.section()
        brief = build_verifier_brief(title, body, items, workdir, install_status, owner_text,
                                     fleet_evidence_for(title, body) + held_note)
        settled = no_verdict.settle(
            Item(repo_full_name, issue_number), "verifier", no_verdict.input_key(title, body, owner.inputs()),
            lambda timeout, result: run_verifier(workdir, brief, repo_full_name, timeout=timeout, result=result),
            resume=no_verdict.RESUME_CLOSER)
        record_text, full_text = settled.value
    finally:
        cleanup(workdir)

    if settled.waiting:
        # Nothing was verified: the issue waits, and no closure check runs on it meanwhile.
        return f"issue #{issue_number}: {settled.waiting}"
    record_text = _with_core_state(record_text, repo_full_name, issue_number)
    beside = beside_record(full_text)  # posted too: a redelivery runs the closer on the comment alone
    evidence = f"{marker_for(repo_full_name, pr_number)}\n{record_text}{beside}{paid_gate.run_marker(fp, record_text)}"
    if not post_issue_comment(repo_full_name, issue_number, evidence):
        return f"issue #{issue_number}: evidence comment FAILED to post -- closer not invoked"
    closer = check_issue_closure(repo_full_name, issue_number, title, body, base_ref,
                                 extra_evidence=_with(record_text + beside, unverified),
                                 trigger=run_item.VERIFIER)
    return f"issue #{issue_number}: verified, evidence posted; closer: {closer}"


def _with(evidence: str, unverified: str) -> str:
    return f"{evidence}\n\n{unverified}" if unverified else evidence


ISSUE_MARKER_TEMPLATE = "<!-- biffo-verifier: repo={repo} issue={issue} -->"


def missing_section(verifier_text: str) -> str:
    """The verifier's `### Missing capability` line, for the closer that reads its record: the record is
    re-formatted (format_record) and would drop it, and the closer routes on it. "" when there is none."""
    from consumer.abilities import SECTION, parse_missing

    missing = parse_missing(verifier_text)
    return f"\n\nThe verifier's missing capability:\n{SECTION}\n{missing.line}" if missing is not None else ""


def beside_record(verifier_text: str) -> str:
    """What the verifier said beside its record that the closer routes on: its missing capability and its
    `### Blocked by` condition. "" when it said neither."""
    from consumer.precondition import verifier_section

    return missing_section(verifier_text) + verifier_section(verifier_text)


def delivery_gate(repo_full_name: str, issue_number: int) -> str | None:
    """None when no live check may be held back: every merged PR that closes the issue is delivered (checks.delivered),
    or none is merged. A delivery that cannot be read (the merged PRs, or a `checks.delivered` answer whose evidence
    starts "error:") is never "delivered": the step is left for redelivery (pool.RecordUnread), so nothing runs now
    and the check is not stranded without a wait. Otherwise the issue now waits on `delivered(repo, merge_sha)` (the
    closer re-runs when it is met) and the returned outcome says so; "NONE: ..." when the delivery path itself is broken. A live check must not run,
    and no paid run start, while the change is undelivered. Never raises, except pool.RecordUnread."""
    from consumer import pool

    try:
        from consumer import checks, self_deploy, waiting

        # The fleet's own repo is held back only while a release is pending the poller's restart.
        if self_verify.is_fleet_repo(repo_full_name) and not self_deploy.release_pending():
            return None
        shas = waiting._merged_referencing_pr_commits(repo_full_name, issue_number)
        if shas is waiting.COULD_NOT_READ:  # not "nothing undelivered"
            pool.defer(f"{repo_full_name}#{issue_number}: its delivery could not be read", pool.RecordUnread)
        pending = []
        unread = None
        for sha in shas:
            res = checks.delivered(repo_full_name, sha)
            if res.get("failed"):
                return f"NONE: the delivery path is broken: {res['evidence']}"
            if not res.get("ok"):
                if str(res.get("evidence", "")).startswith("error:"):
                    unread = unread or (sha, res["evidence"])  # neither delivered nor pending: unknown
                else:
                    pending.append((sha, res["evidence"]))
        if unread is not None:  # not "delivered": nothing runs now, the step is redelivered
            pool.defer(f"{repo_full_name}#{issue_number}: the delivery of {unread[0][:10]} could not be read "
                       f"({unread[1]})", pool.RecordUnread)
        if not pending:
            return None
        sha, why = pending[0]
        refusals: list[str] = []
        ok = waiting.wait_or_keep(Item(repo_full_name, issue_number), [], waiting.CLOSER_PENDING_REASON,
                                  checks=[("delivered", (repo_full_name, sha))], on_refusal=refusals.append)
        if not ok and refusals:
            # The wait was refused: if the change is delivered by now (a transient read, or a deploy landing
            # meanwhile), verification proceeds; any other refusal stands as before.
            if checks.delivered(repo_full_name, sha).get("ok"):
                return None
            ok = waiting.wait_or_keep(Item(repo_full_name, issue_number), [], waiting.CLOSER_PENDING_REASON,
                                      checks=[("delivered", (repo_full_name, sha))])
        return (f"WAITING: the change at {sha[:10]} is not delivered yet ({why}); waiting on "
                f"delivered({repo_full_name}, {sha[:10]}), no live check run" if ok
                else "NONE: the wait on delivery FAILED to record")
    except pool.AgentDeferred:
        raise
    except Exception:  # noqa: BLE001 -- an unreadable delivery state does not block verification
        return None


def core_state_note(repo_full_name: str, issue_number: int) -> str:
    """"Core-side state unverified" (with why) when a merged change for the issue is in a plugin that reports no
    reconcile status, so its record says the live check ran against unverified Core state; "" otherwise. Never raises."""
    try:
        from consumer import checks, waiting

        if self_verify.is_fleet_repo(repo_full_name):
            return ""
        shas = waiting._merged_referencing_pr_commits(repo_full_name, issue_number)
        if shas is waiting.COULD_NOT_READ:
            return ""
        for sha in shas:
            res = checks.delivered(repo_full_name, sha)
            if res.get("core_state") == "unverified":
                return (f"{checks.CORE_STATE_UNVERIFIED}: the plugin reports no reconcile, so a failure that matches "
                        "stale Core state (seeded workflow or agent rows) is a wait on the reconcile, not a code gap.")
    except Exception:  # noqa: BLE001
        pass
    return ""


def _with_core_state(record_text: str, repo_full_name: str, issue_number: int) -> str:
    """The verifier's record with core_state_note() under it: every verifier run's record passes through here, so the
    posted comment and the closer's evidence both carry it."""
    note = core_state_note(repo_full_name, issue_number)
    return f"{record_text.rstrip()}\n\n{note}\n" if note else record_text


def verify_live_issue(repo_full_name: str, issue_number: int, issue_title: str, issue_body: str,
                      base_ref: str, extra_evidence: str = "", fallback_items=(), result: dict | None = None) -> str:
    """Verifier lane for an issue whose remaining work is live-only (triage VERIFY, or the
    closer's UNVERIFIED on live items): run the verifier against the default branch, record
    its evidence on the issue, then hand off to the closer. Not tied to a merged PR.

    Returns an outcome string; "NONE: ..." when nothing was run or no trustworthy record
    came back (the caller decides the fallback: route_none()). `result["full_text"]` is the
    verifier's own output when it ran, so the caller can read its `### Missing capability`.
    A missing capability or `### Blocked by` condition the verifier names alongside its record goes to
    the closer with the record (beside_record()): the record is re-formatted and would drop them.
    """
    undelivered = delivery_gate(repo_full_name, issue_number)
    if undelivered is not None:
        return undelivered
    cls = classify_issue_body(issue_body)
    items = list(cls.live_items) + list(cls.post_merge_items)
    judged: tuple = ()  # the fleet's own results, kept beside the agent's
    judged_note = ""
    if self_verify.is_fleet_repo(repo_full_name) and self_verify.needs_running_commit(items):
        # "The poller runs the merged commit" is the fleet's own code's to check, never an agent's.
        found = self_verify.current_record(repo_full_name, issue_number, issue_body)
        if found is not None:
            results = record_in(found[1]).results
            unjudged = [r for r in results if r.status == UNJUDGEABLE]
            if not unjudged:
                outcome = _close_on_self_record(
                    repo_full_name, issue_number, issue_title, issue_body, base_ref, found, extra_evidence)
                return outcome if outcome.startswith("NONE") else f"VERIFY: {outcome}"
            # What that code cannot judge is the agent's.
            judged = tuple(r for r in results if r.status != UNJUDGEABLE)
            items = [r.item for r in unjudged]
            judged_note = "\n\nThe fleet's own code on these items:\n" + "\n".join(
                f"- {r.item}: {r.evidence}" for r in unjudged)
    if not items:
        # Triage judged the issue live-only but its prose has no parseable Done-when /
        # Verified-after-merge list: verify the issue's own ask.
        items = [str(i) for i in fallback_items if str(i).strip()]
    if not items:
        return "NONE: no live items to verify"
    items, held, held_note = paid_gate.gate(repo_full_name, issue_number, items)
    if held is not None:
        return held
    fp = paid_gate.fingerprint_safe(repo_full_name, issue_number) if any(paid_gate.is_paid(i) for i in items) else None
    marker = ISSUE_MARKER_TEMPLATE.format(repo=repo_full_name, issue=issue_number)
    workdir = checkout_pr(repo_full_name, base_ref)
    write_dispatch_status(workdir, repo_full_name, issue_number, "verifying live")
    try:
        install_status = install_dependencies(workdir, env_for(repo_full_name), repo_full_name=repo_full_name,
                                              number=issue_number)
        owner = owner_input(Item(repo_full_name, issue_number))
        owner_text = owner.section()
        brief = build_verifier_brief(issue_title, issue_body, items, workdir, install_status, owner_text,
                                     fleet_evidence_for(issue_title, issue_body) + held_note + judged_note)
        settled = no_verdict.settle(
            Item(repo_full_name, issue_number), "verifier",
            no_verdict.input_key(issue_title, issue_body, owner.inputs()),
            lambda timeout, result: run_verifier(workdir, brief, repo_full_name, timeout=timeout, result=result),
            resume=no_verdict.RESUME_CLOSER)
        record_text, full = settled.value
        if result is not None:
            result["full_text"] = full
    finally:
        cleanup(workdir)
    if settled.waiting:
        return settled.waiting
    if judged:
        record_text = format_record(VerificationRecord(judged + parse_record(record_text).results))
    record_text = _with_core_state(record_text, repo_full_name, issue_number)
    beside = beside_record(full)
    if not post_issue_comment(
            repo_full_name, issue_number, f"{marker}\n{record_text}{beside}{paid_gate.run_marker(fp, record_text)}"):
        return "NONE: evidence comment FAILED to post -- closer not invoked"
    evidence = (f"{extra_evidence}\n\n{record_text}" if extra_evidence else record_text) + beside
    closer = check_issue_closure(repo_full_name, issue_number, issue_title, issue_body, base_ref, extra_evidence=evidence,
                                 trigger=run_item.VERIFIER)
    return f"VERIFY: verified, evidence posted; closer: {closer}"


def self_verify_now(repo_full_name: str, issue_number: int, issue_title: str, issue_body: str, base_ref: str,
                    extra_evidence: str = "") -> str | None:
    """Self-verification of the issue's live items as things stand now: the record is posted on the issue and the
    closer runs on it. None when there is no record to make (no live items, or no merged PR can be read)."""
    found = self_verify.current_record(repo_full_name, issue_number, issue_body)
    if found is None:
        return None
    return _close_on_self_record(
        repo_full_name, issue_number, issue_title, issue_body, base_ref, found, extra_evidence)


def _close_on_self_record(repo_full_name: str, issue_number: int, issue_title: str, issue_body: str, base_ref: str,
                          found: tuple[int, str], extra_evidence: str) -> str:
    """Posts self_verify.current_record()'s `found` on the issue and runs the closer on it."""
    pr_number, record_text = found
    if not post_issue_comment(repo_full_name, issue_number, f"{marker_for(repo_full_name, pr_number)}\n{record_text}"):
        return "NONE: evidence comment FAILED to post -- closer not invoked"
    evidence = f"{extra_evidence}\n\n{record_text}" if extra_evidence else record_text
    closer = check_issue_closure(repo_full_name, issue_number, issue_title, issue_body, base_ref, extra_evidence=evidence,
                                 trigger=run_item.VERIFIER)
    return f"self-verified, evidence posted; closer: {closer}"


REEVALUATION_KEY = "unjudgeable-reevaluation"


def _held_by_no_heading(repo_full_name: str, issue_number: int):
    """True when a fleet record on the item says `[unverifiable]` only because this code could not judge the item:
    the form written before `unjudgeable` existed. COULD_NOT_READ when the item's comments could not be read: never
    "not held" (the caller skips the item and says so)."""
    comments = fetch_raw_comments(repo_full_name, issue_number)
    if comments is None:
        return COULD_NOT_READ
    for comment in trusted_comments(comments):
        record = record_in(comment.get("body") or "")
        if record is not None and any(r.status == UNVERIFIABLE and r.evidence == self_verify.NO_HEADING
                                      for r in record.results):
            return True
    return False


def reevaluate_unjudged_items() -> list[str]:
    """One-time startup pass: each open `waiting` issue of the fleet's own repo that was held because its live item
    could never be verified is self-verified again and its closer run, without an owner comment. The release is
    recorded in the item's `attempts` and finished once the closer reached a verdict, so each item is re-evaluated
    once and one cut off midway again at the next start. Returns one line per item."""
    from consumer import budget, waiting
    from consumer.escalate import _default_branch

    repo = self_verify.FLEET_REPO
    if repo not in load_enabled_repos():
        return []
    out: list[str] = []
    rows = waiting._gh_json(repo, ["issue", "list", "--repo", repo, "--state", "open", "--label", STATE_WAITING,
                                   "--limit", "200", "--json", "number,labels"])
    if not isinstance(rows, list):  # not "no waiting issues": logged, and left for the next startup
        log(f"verify: could not read the waiting issues of {repo}: none is re-evaluated this startup")
    for row in rows if isinstance(rows, list) else []:
        number = int(row["number"])
        if STATE_EPIC in {label.get("name") for label in row.get("labels") or []} \
                or intake.may_work_issue(repo, number, row.get("labels") or []) is not True:
            continue
        try:
            held = _held_by_no_heading(repo, number)
            if held is COULD_NOT_READ:
                out.append(f"{repo}#{number}: its comments could not be read: not re-evaluated this startup")
                continue
            if not held:
                continue
            item = Item(repo, number)
            issue, branch = fetch_issue(repo, number), _default_branch(repo)
            if issue is None or not branch:
                out.append(f"{repo}#{number}: could not read the issue or its default branch")
                continue
            if not budget.begin_release(item, REEVALUATION_KEY, agent="triage"):
                continue
            reached: list[str] = []

            def step(number=number, issue=issue, branch=branch, reached=reached) -> str:
                outcome = self_verify_now(repo, number, issue.get("title", ""), issue.get("body", "") or "", branch)
                if outcome is not None and "NONE" not in outcome:
                    reached.append(outcome)
                return outcome or "no merged PR could be read: not re-evaluated"

            _, rec = waiting.find_record(item)
            outcome = waiting._next_step(item, waiting.as_unknown(rec) or {}, step)
            if reached:
                budget.finish_release(item, REEVALUATION_KEY)
            out.append(f"{repo}#{number}: {outcome}")
        except Exception as e:  # noqa: BLE001 -- one item must not stop the rest
            out.append(f"{repo}#{number}: left alone ({e!r})")
    return out


def route_none(repo_full_name: str, issue_number: int, outcome: str, result: dict | None = None,
               issue_title: str = "") -> str:
    """The verifier could not produce a record for a live-only issue (`outcome` is verify_live_issue()'s "NONE: ...",
    `result` its `result`). The issue goes to `needs-human`; a missing ability no agent has (the verifier's
    `### Missing capability`) is the cause when one is named."""
    from consumer.abilities import fault, gap_ability, parse_missing
    from consumer.escalate import item_cause
    from consumer.routes import apply_route

    full_text = (result or {}).get("full_text") or ""
    missing = parse_missing(full_text)
    ability = gap_ability(missing, ("verifier",))
    detail = f"{outcome}\n\n{full_text}".strip()
    if ability is not None:
        ok = apply_route("verifier", "NONE", repo_full_name, issue_number,
                         fault=fault(ability, missing, "verifier", detail))
        return f"needs-human: the fleet lacks `{ability.name}`" if ok else "label FAILED"
    named = f" (names `{missing.name}`, not in the abilities vocabulary)" if missing is not None else ""
    ok = apply_route("verifier", "NONE", repo_full_name, issue_number, cause=item_cause(f"{outcome}{named}", issue_title), detail=detail)
    return "needs-human" if ok else "label FAILED"
