"""#1165, the low-harm rows: a GitHub or git read that fails is never acted on as "absent", "no diff", "none" or "not held".

Each reader returns COULD_NOT_READ (or a failure reason, "error:" evidence, a "(could not be read)" line), and each
caller defers the message (pool.RecordUnread), puts the claim back, or logs "could not read" distinctly from the real
absence. One table covers each fixed reader or caller; a real absence is in the table too, so it stays an answer."""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from consumer import budget, checks, decide as D, event_state, implement, merged_check, no_verdict, poll, pool
from consumer import build, open_pr_dependency as opd, precondition, referenced_specs, self_deploy, verify, waiting
from consumer import escalate, liveness, owner_comments, prosecutor_remaining_scope, refused_work, routes, self_verify
from consumer.extensions.biffo import core_upgrade, template_routing
from consumer.reads import COULD_NOT_READ
from consumer.test_self_deploy import cp, payload
from consumer.transition import Item

REPO = "o/r"


def failed(stderr="HTTP 502", code=1):
    return subprocess.CompletedProcess([], code, stdout="", stderr=stderr)


def ok(stdout=""):
    return subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")


def unread(fn, *args, **kwargs):
    """What `fn` gives when its read fails: its return value, or "DEFERRED" for the pool.RecordUnread it raised."""
    try:
        return fn(*args, **kwargs)
    except pool.RecordUnread:
        return "DEFERRED"
    finally:
        pool.clear_deferred()  # a deferral marks this thread; each row is its own message


@contextlib.contextmanager
def _held_work(*_a):
    yield True


def logged(module, fn, *args, **kwargs):
    """(what `fn` returned, what it logged through `module.log`)."""
    lines: list[str] = []
    with patch.object(module, "log", side_effect=lambda m, *a, **k: lines.append(str(m))):
        return fn(*args, **kwargs), "\n".join(lines)


class ReadersAndCallersTest(unittest.TestCase):
    def test_a_failed_read_is_never_absent(self):
        rows = []

        def row(name, got, want):
            rows.append((name, got, want))

        # 1. implement._commit_push_and_open_pr, build._commit_and_push: a failed git read is not "no diff"
        def git(status=(0, "M a.py\n"), ahead=(0, "0\n")):
            def run(args, **kwargs):
                if args[:2] == ["git", "status"]:
                    return MagicMock(returncode=status[0], stdout=status[1], stderr="fatal: index")
                if args[:2] == ["git", "rev-list"]:
                    return MagicMock(returncode=ahead[0], stdout=ahead[1], stderr="fatal: bad revision")
                return MagicMock(returncode=0, stdout="", stderr="")
            return run

        def commit(run):
            with patch("consumer.implement._run", side_effect=run):
                return implement._commit_push_and_open_pr(Path("/w"), "b", REPO, 5, "t", "main", "", "", None, "", "", {})
        row("implement: git status failed", commit(git(status=(128, "")))[1].startswith("git status failed:"), True)
        row("implement: git rev-list failed", commit(git(status=(0, ""), ahead=(128, "")))[1].startswith("git rev-list failed:"), True)
        row("implement: a real empty diff stays NO_DIFF", commit(git(status=(0, "")))[1], implement.NO_DIFF_REASON)
        with patch("consumer.build._run", side_effect=git(status=(128, ""))):
            row("build: git status failed", build._commit_and_push(Path("/w"), "b", REPO, {})[1].startswith("git status failed:"), True)
        with patch("consumer.build._run", side_effect=git(status=(0, ""))):
            row("build: a real empty diff stays", build._commit_and_push(Path("/w"), "b", REPO, {}), (False, "no real diff to commit"))

        # 2. implement.abandoned_branch_lease: merge-base above 1 is an error, never "not an ancestor"
        def lease(base_rc):
            def run(args, **kwargs):
                if args[:2] == ["git", "rev-parse"]:
                    return MagicMock(returncode=0, stdout="abc1234567\n", stderr="")
                if args[:2] == ["git", "merge-base"]:
                    return MagicMock(returncode=base_rc, stdout="", stderr="")
                return MagicMock(returncode=0, stdout="[]", stderr="")  # gh pr list: no open PR
            with patch("consumer.implement._run", side_effect=run), patch("consumer.implement.log"):
                return implement.abandoned_branch_lease(Path("/w"), "fleet/issue-1", REPO, {})
        row("abandoned_branch_lease: merge-base error is a plain push", lease(128), [])
        row("abandoned_branch_lease: a real non-ancestor is replaced", len(lease(1)), 1)

        # 3. implement._open_pr_wait_failed: unread labels log and write nothing
        with patch("consumer.triage._blocked_outcome", side_effect=pool.AgentDeferred("x")), \
                patch("consumer.issue_state.current_issue_labels", return_value=None), \
                patch("consumer.transition.transition") as moved:
            try:
                implement._open_pr_wait_failed(REPO, 5, "t", "b", ["#9"], [False])
                got = "returned"
            except pool.AgentDeferred:
                got = "reraised"
            row("_open_pr_wait_failed: unread labels re-raise", got, "reraised")
            row("_open_pr_wait_failed: unread labels write nothing", moved.called, False)
        pool.clear_deferred()

        # 4. waiting.fleet_fix_pending and its callers
        fleet = ("example-owner/biffo-fleet", 5)
        with patch("consumer.waiting._is_fleet_repo", return_value=True), \
                patch("consumer.waiting.read_target", return_value=COULD_NOT_READ):
            row("fleet_fix_pending: target unreadable", waiting.fleet_fix_pending(fleet), COULD_NOT_READ)
        with patch("consumer.waiting._is_fleet_repo", return_value=True), \
                patch("consumer.waiting.read_target", return_value={"state": "open", "labels": [], "is_pr": False}):
            row("fleet_fix_pending: an open target is not pending", waiting.fleet_fix_pending(fleet), False)
        with patch("consumer.waiting.read_target", return_value={"state": "closed", "labels": [], "is_pr": False}), \
                patch("consumer.waiting.fleet_fix_pending", return_value=COULD_NOT_READ), \
                patch("consumer.implement._release_claim"):
            row("_route_blocked_by: fix unreadable defers",
                unread(implement._route_blocked_by, REPO, 3, f"### Blocked by\n\n`{fleet[0]}#5`"), "DEFERRED")
        for why, pending in (("unreadable is pending", COULD_NOT_READ), ("not pending", False)):
            cond = MagicMock(kind="item", value=fleet)
            with patch("consumer.precondition.parse", return_value=cond), \
                    patch("consumer.precondition.release_closed_blocker", return_value=None), \
                    patch("consumer.precondition._read_blocker", return_value={"state": "closed"}), \
                    patch("consumer.waiting.fleet_fix_pending", return_value=pending), \
                    patch("consumer.precondition._wait", return_value=True) as wait:
                got = precondition._resolve(Item(REPO, 3), "implementer", "BLOCKED", "c", "d", False)
                row(f"precondition._resolve: fix {why}", wait.called, pending is COULD_NOT_READ)

        # 5. referenced_specs: an unreadable spec is listed, not omitted
        with patch("consumer.referenced_specs.subprocess.run", return_value=failed()), \
                patch("consumer.referenced_specs.env_for", return_value={}):
            section = referenced_specs.fetch_referenced_specs_section(REPO, 1, "see #7")
        row("referenced_specs: unreadable spec is listed", "o/r#7: (could not be read)" in section, True)
        with patch("consumer.referenced_specs.subprocess.run",
                   return_value=ok('{"title": "T", "body": "B", "state": "OPEN", "stateReason": ""}')), \
                patch("consumer.referenced_specs.env_for", return_value={}):
            section = referenced_specs.fetch_referenced_specs_section(REPO, 1, "see #7")
        row("referenced_specs: a readable spec is shown", "could not be read" not in section and "B" in section, True)

        # 6. open_pr_dependency
        def held(result):
            with patch("consumer.open_pr_dependency._run", return_value=result), \
                    patch("consumer.open_pr_dependency.env_for", return_value={}), patch("consumer.reads.sleep"):
                return opd._pr_held_live(REPO, 9)
        row("_pr_held_live: gh failed", held(failed()), COULD_NOT_READ)
        row("_pr_held_live: bad json", held(ok("nope")), COULD_NOT_READ)
        row("_pr_held_live: an issue (HTTP 404) is not held", held(failed("gh: Not Found (HTTP 404)")), False)
        row("_pr_held_live: held", held(ok('{"labels": [{"name": "needs-human"}]}')), True)
        with patch("consumer.open_pr_dependency._pr_held_live", return_value=COULD_NOT_READ), \
                patch("consumer.waiting.wait_on") as wait:
            row("depend_on_open_pr: hold unreadable defers", unread(opd.depend_on_open_pr, REPO, 3, 9), "DEFERRED")
            row("depend_on_target: hold unreadable defers", unread(opd.depend_on_target, REPO, 3, "#9"), "DEFERRED")
            row("depend_on_open_pr/target: no wait written", wait.called, False)

        def symbol(grep, log=(0, "")):
            def run(args, env=None):
                code, out = grep if "grep" in args else log
                return MagicMock(returncode=code, stdout=out, stderr="")
            with patch("consumer.open_pr_dependency._run", side_effect=run):
                return opd.symbol_only_in_pr("/w", "main", "fix", "sym")
        row("symbol_only_in_pr: git grep error", symbol((128, "")), COULD_NOT_READ)
        row("symbol_only_in_pr: git log error", symbol((1, ""), (128, "")), COULD_NOT_READ)
        row("symbol_only_in_pr: absent and introduced", symbol((1, ""), (0, "abc add sym")), True)
        row("symbol_only_in_pr: absent and not introduced", symbol((1, ""), (0, "")), False)
        row("symbol_only_in_pr: on the default branch", symbol((0, "")), False)
        prs = [{"number": 4, "headRefName": "fix", "labels": []}]
        with patch("consumer.open_pr_dependency.symbol_only_in_pr", return_value=COULD_NOT_READ):
            row("find_prs_introducing_symbols: unread", opd.find_prs_introducing_symbols("/w", "main", prs, ["s"]), COULD_NOT_READ)
        with patch("consumer.open_pr_dependency.list_open_prs", return_value=prs), \
                patch("consumer.open_pr_dependency._run", return_value=ok()), \
                patch("consumer.open_pr_dependency.env_for", return_value={}), \
                patch("consumer.open_pr_dependency.find_prs_introducing_symbols", return_value=COULD_NOT_READ), \
                patch("consumer.open_pr_dependency.depend_on_open_pr") as depend:
            row("route_missing_symbols: unread defers", unread(opd.route_missing_symbols, REPO, 3, "/w", "main", ["s"], on_failed=None), "DEFERRED")
            row("route_missing_symbols: no wait written", depend.called, False)

        def view(result):
            with patch("consumer.open_pr_dependency._run", return_value=result), \
                    patch("consumer.open_pr_dependency.env_for", return_value={}), patch("consumer.reads.sleep"):
                return opd._view_issue(REPO, 9)
        row("_view_issue: gh failed", view(failed()), COULD_NOT_READ)
        row("_view_issue: no such issue stays None", view(failed("GraphQL: Could not resolve to an Issue with the number of 9.")), None)
        from consumer import closure
        for text in ("GraphQL: Could not resolve to an Issue with the number of 9. (repository.issue)",
                     "GraphQL: Could not resolve to an issue or pull request with the number of 9. (repository.issue)"):
            row(f"closure._issue_answer: no such issue is None ({text[:40]}...)", closure._issue_answer(failed(text)), None)
        row("closure._issue_answer: any other failure is unread", closure._issue_answer(failed("HTTP 502")), COULD_NOT_READ)

        def release(search, views=None):
            def run(args, env=None):
                return search if args[1:3] == ["issue", "list"] else (views or failed())
            with patch("consumer.open_pr_dependency._run", side_effect=run), patch("consumer.reads.sleep"), \
                    patch("consumer.open_pr_dependency.env_for", return_value={}), patch("consumer.open_pr_dependency.log"):
                return opd.resolve_release_prerequisites(REPO, 1, "see #7 for sdk-v1.8.0", ["sdk-v1.8.0"])
        row("resolve_release_prerequisites: search and view failed", release(failed()), COULD_NOT_READ)
        row("resolve_release_prerequisites: a real nothing", release(ok("[]"), ok('{"number": 7, "title": "x", "state": "CLOSED"}')), [])
        triage_patches = [
            patch("consumer.triage.cleanup"), patch("consumer.triage.write_dispatch_status"),
            patch("consumer.triage.checkout_pr"), patch("consumer.triage.owner_input", return_value=MagicMock(comments=[], section=lambda: "")),
            patch("consumer.triage.fetch_referenced_specs_section", return_value=""),
            patch("consumer.triage.load_enabled_repos", return_value=[]), patch("consumer.triage.route_to_open_pr", return_value=None),
            patch("consumer.triage.run_triage_check", return_value=("BLOCKED_ON", "### Unresolved prerequisite: sdk-v1.8.0")),
            patch("consumer.waiting.find_record", return_value=(None, None)),
            patch("consumer.discard_pr.resolved_discards", return_value=[]),
            patch("consumer.triage.epic_issue_labels", return_value=set()),
            patch("consumer.issue_state.current_issue_labels", return_value=set()),
        ]
        with contextlib.ExitStack() as stack:
            for p in triage_patches:
                stack.enter_context(p)
            ask = stack.enter_context(patch("consumer.triage.decide"))
            resolved = stack.enter_context(patch("consumer.triage.resolve_release_prerequisites", return_value=COULD_NOT_READ))
            from consumer import triage
            row("triage: unreadable prerequisites defer", unread(triage.check_ready_for_triage, REPO, 3, "t", "b", "main"), "DEFERRED")
            row("triage: it was the prerequisites that were unread", resolved.called, True)
            row("triage: the owner is not asked", ask.called, False)

        # 7. decide
        def ci(head, suites):
            with patch("consumer.decide.current_head_sha", return_value=head), \
                    patch("consumer.decide._api_json", return_value=suites), patch("consumer.decide.log"):
                return D._head_with_ci_running(REPO, 5)
        row("_head_with_ci_running: head unreadable", ci(None, None), COULD_NOT_READ)
        row("_head_with_ci_running: suites unreadable", ci("abc", None), COULD_NOT_READ)
        row("_head_with_ci_running: running", ci("abc", {"check_suites": [{"status": "in_progress"}]}), "abc")
        row("_head_with_ci_running: finished", ci("abc", {"check_suites": [{"status": "completed"}]}), None)
        with patch("consumer.decide._head_with_ci_running", return_value=COULD_NOT_READ), \
                patch("consumer.decide.post_comment") as posted:
            row("work_on: CI unreadable defers the builder", unread(D.work_on, REPO, 5, D.ACTION_FIX, "s", comment="c"), "DEFERRED")
            row("work_on: nothing posted", posted.called, False)
        with patch("consumer.waiting.find_record", return_value=(COULD_NOT_READ, COULD_NOT_READ)), \
                patch("consumer.decide.needs_human") as parked, patch("consumer.waiting.wait_for_merge_retry") as retried:
            row("retry_clean_merge: record unreadable defers", unread(D.retry_clean_merge, REPO, 5, "sha", "SURVIVES", "s", "r"), "DEFERRED")
            row("retry_clean_merge: no reset, no park", (parked.called, retried.called), (False, False))

        # 8. poll and no_verdict
        def dispatch(**patches):
            stack = contextlib.ExitStack()
            for target, value in {"consumer.poll._claimed_work": _held_work, "consumer.poll.current_issue_labels": None,
                                  "consumer.liveness.is_liveness_issue": False, **patches}.items():
                stack.enter_context(patch(target, **({"new": value} if target.endswith("_claimed_work") else {"return_value": value})))
            return stack
        with dispatch(), patch("consumer.owner_only.is_owner_only", return_value=True), patch("consumer.owner_only.hold") as hold:
            row("dispatch_issue: owner-only, labels unreadable defers", unread(poll.dispatch_issue, REPO, 3, "t", "b", "main"), "DEFERRED")
            row("dispatch_issue: owner-only, nothing held", hold.called, False)
        live = {"consumer.owner_only.is_owner_only": False, "consumer.closure_gaps.fetch_requeued_gaps": [],
                "consumer.live_done_when.is_live_only": False, "consumer.live_done_when.needs_live_retriage": True}
        with dispatch(**live):
            row("dispatch_issue: re-triage, labels unreadable defers", unread(poll.dispatch_issue, REPO, 3, "t", "b", "main"), "DEFERRED")
        with dispatch(**live, **{"consumer.poll.current_issue_labels": {"ready"}}), \
                patch("consumer.poll.budget.triaged_ready", return_value=COULD_NOT_READ), \
                patch("consumer.triage.check_ready_for_triage") as triaged:
            row("dispatch_issue: triage record unreadable defers", unread(poll.dispatch_issue, REPO, 3, "t", "b", "main"), "DEFERRED")
            row("dispatch_issue: no paid triage run", triaged.called, False)
        for why, loaded in (("unparseable record", (None, waiting.RECORD_UNKNOWN, [])), ("read raised", OSError("x"))):
            with patch("consumer.budget._load", **({"side_effect": loaded} if isinstance(loaded, Exception) else {"return_value": loaded})), \
                    patch("consumer.budget.log"):
                row(f"triaged_ready: {why}", budget.triaged_ready(REPO, 3, "body"), COULD_NOT_READ)
        with patch("consumer.budget._load", return_value=(None, {}, [])):
            row("triaged_ready: a real empty record is False", budget.triaged_ready(REPO, 3, "body"), False)
        with patch("consumer.poll._ready_issues_oldest_first", return_value=None):
            got, text = logged(poll, poll.claim_next_ready, REPO)
        row("claim_next_ready: unreadable listing is logged as such", "could not read the ready issues" in text, True)
        with patch("consumer.poll._ready_issues_oldest_first", return_value=[]):
            got, text = logged(poll, poll.claim_next_ready, REPO)
        row("claim_next_ready: a real empty listing says none", "no ready issues" in text, True)
        with patch("consumer.waiting.find_record", return_value=(COULD_NOT_READ, COULD_NOT_READ)):
            row("waits_on_a_gap: record unreadable", no_verdict.waits_on_a_gap(Item(REPO, 3)), COULD_NOT_READ)
        edit = {"action": "edited", "changes": {"body": {}}, "repository": {"full_name": REPO, "default_branch": "main"},
                "issue": {"number": 3, "title": "t", "body": "b", "labels": [{"name": "waiting"}]}, "sender": {"login": "x"}}
        import json as _json
        with patch("consumer.poll.verify", return_value=True), patch("consumer.poll.load_enabled_repos", return_value={REPO}), \
                patch("consumer.poll._is_bot_actor", return_value=False), \
                patch("consumer.poll.no_verdict.waits_on_a_gap", return_value=COULD_NOT_READ), \
                patch("consumer.poll._recheck_waiting") as rechecked:
            row("handle_issue_message: gap record unreadable defers",
                unread(poll.handle_issue_message, "s", _json.dumps(edit), {"x-github-delivery": {"StringValue": "d"}, "x-github-event": {"StringValue": "issues"}}), "DEFERRED")
            row("handle_issue_message: not re-checked", rechecked.called, False)
        with patch("consumer.poll.load_enabled_repos", return_value={REPO}), patch("consumer.poll.waiting._gh_json", return_value=None):
            got, text = logged(poll, poll._release_answered_items)
        row("_release_answered_items: unreadable listing is logged", ("could not be read" in text, got), (True, []))
        with patch("consumer.poll.load_enabled_repos", return_value={REPO}), patch("consumer.poll.waiting._gh_json", return_value=None):
            got, text = logged(poll, poll.release_stateless_prs)
        row("release_stateless_prs: unreadable listing is logged", ("could not be read" in text, got), (True, []))

        # 10. merged_check
        with patch("consumer.merged_check._run", return_value=failed()), patch("consumer.merged_check.env_for", return_value={}):
            got, text = logged(merged_check, merged_check.find_merged_pr_by_sha, REPO, "a" * 40)
        row("find_merged_pr_by_sha: failure is logged as unread", (got, "could not read" in text), (None, True))
        details = [{"name": "lint", "detail": "d"}]
        with patch("consumer.merged_check.failed_check_details", return_value=details), \
                patch("consumer.merged_check.required_check_contexts", return_value={"build"}), \
                patch("consumer.merged_check.find_open_tracking_issue", return_value=False), \
                patch("consumer.merged_check.file_red_check_issue", return_value=True) as filed:
            merged_check.check_merged_pr(REPO, 5, "sha", "main")
            row("check_merged_pr: a non-required failure is still filed", filed.called, True)

        # 11. checks
        issues = '[{"number": 2, "title": "plugin staleness at `abcdef1`", "author": {"login": "x"}, "user": {"login": "x"}}]'
        with patch("consumer.checks._gh", return_value=failed()):
            row("_open_resync_issue: listing unreadable may be open", checks._open_resync_issue("o/inst", ["plug"]), True)
        with patch("consumer.checks._gh", return_value=ok("[]")):
            row("_open_resync_issue: a real none", checks._open_resync_issue("o/inst", ["plug"]), False)
        for why, compared, want in (("unreadable", None, True), ("not contained", False, False)):
            with patch("consumer.checks._gh", return_value=ok(issues)), patch("consumer.checks._compare", return_value=compared), \
                    patch("consumer.checks.trusted_issues", side_effect=lambda rows, **kw: rows):
                row(f"_open_resync_issue: compare {why}", checks._open_resync_issue("o/inst", ["plug"], "o/plug", "f" * 40), want)

        def release_published(answers):
            def run(args, repo=None, *a, **k):
                for key, result in answers.items():
                    if key in args[1]:
                        return result
                return failed("HTTP 404")
            with patch("consumer.checks._gh", side_effect=run):
                return checks.release_published(REPO, "v1")

        def waiting_answer(result):
            with patch("consumer.checks.release_published", return_value=result):
                return waiting.check_met(("release_published", (REPO, "v1")))
        row("release_published: release unreadable is error:", release_published({"releases/tags": failed()})["evidence"].startswith("error:"), True)
        row("release_published: releases unreadable is error:",
            release_published({"releases/tags": failed("HTTP 404"), "releases?": failed()})["evidence"].startswith("error:"), True)
        row("release_published: tag unreadable is error:",
            release_published({"releases/tags": failed("HTTP 404"), "releases?": ok("[]"), "git/ref": failed()})["evidence"].startswith("error:"), True)
        row("release_published: a real absence stays absent",
            release_published({"releases/tags": failed("HTTP 404"), "releases?": ok('[{"id": 1}]')})["evidence"].endswith(": absent"), True)
        row("release_published: a real absent tag stays absent",
            "absent" in release_published({"releases/tags": failed("HTTP 404"), "releases?": ok("[]"), "git/ref": failed("HTTP 404")})["evidence"], True)
        tag_only = {"releases/tags": failed("HTTP 404"), "releases?": ok("[]"), "git/ref": ok("{}")}
        listing = ok('[{"name": "publish.yml"}]')
        with patch("consumer.dev_dispatch._workflow_doc", return_value={"on": {"push": {"tags": ["v*"]}}}):
            got = release_published({**tag_only, "contents/": listing, "actions/runs": failed()})
            row("release_published: runs unreadable is error:", got["evidence"].startswith("error:"), True)
            row("release_published: unreadable runs are UNKNOWN", waiting_answer(got), waiting.UNKNOWN)
            got = release_published({**tag_only, "contents/": listing, "actions/runs": ok('{"workflow_runs": []}')})
            row("release_published: a real no-run is pending", waiting_answer(got), False)
        row("release_published: workflows unreadable is error:",
            release_published({**tag_only, "contents/": failed()})["evidence"].startswith("error:"), True)
        row("release_published: no workflows directory is the release itself",
            release_published({**tag_only, "contents/": failed("HTTP 404")})["ok"], True)
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "events.json"
            with patch.dict(os.environ, {"FLEET_EVENT_STATE_PATH": str(state)}):
                row("event_received: no state file is none recorded", checks.event_received("push", REPO)["evidence"].endswith("none recorded"), True)
                state.write_text("{not json")
                row("event_received: unreadable state file is error:", checks.event_received("push", REPO)["evidence"].startswith("error:"), True)
                row("event_state.last_received: unreadable", event_state.last_received(REPO, "push"), COULD_NOT_READ)
                state.write_text("{}")
                row("event_state.last_received: never received", event_state.last_received(REPO, "push"), None)

        # 12. verify
        with patch("consumer.verify.fetch_raw_comments", return_value=None):
            row("_held_by_no_heading: comments unreadable", verify._held_by_no_heading(REPO, 3), COULD_NOT_READ)
        with patch("consumer.verify.load_enabled_repos", return_value={verify.self_verify.FLEET_REPO}):
            with patch("consumer.waiting._gh_json", return_value=None):
                got, text = logged(verify, verify.reevaluate_unjudged_items)
                row("reevaluate_unjudged_items: unreadable listing is logged", ("could not read" in text, got), (True, []))
            with patch("consumer.waiting._gh_json", return_value=[{"number": 3, "labels": []}]), \
                    patch("consumer.verify._held_by_no_heading", return_value=COULD_NOT_READ), \
                    patch("consumer.verify.fetch_issue") as fetched:
                got = verify.reevaluate_unjudged_items()
                row("reevaluate_unjudged_items: unreadable comments are skipped with a line",
                    (len(got), "could not be read" in got[0], fetched.called), (1, True, False))

        # 13. self_deploy._deploy: an unread diff never skips the dependency sync
        def deploy(diff):
            def fake(*args, cwd=None):
                if args[:2] == ("rev-parse", "HEAD"):
                    return cp(out="old\n")
                if args[:2] == ("rev-parse", "--abbrev-ref"):
                    return cp(out="main\n")
                if args[0] == "rev-parse":
                    return cp(out="new\n")
                return diff if args[0] == "diff" else cp()
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                old = base / "deploy.releases" / "old"
                old.mkdir(parents=True)
                (base / "deploy").symlink_to(old)
                return _deployed(fake, old, base)

        def _deployed(fake, old, base):
            with patch.object(self_deploy, "DEPLOY_DIR", old), patch.object(self_deploy, "_git", fake), \
                    patch.object(self_deploy, "_prepare_release", return_value=base / "release"), \
                    patch.object(self_deploy, "_discard_release"), patch.object(self_deploy, "_file_issue"), \
                    patch.object(self_deploy, "sync_dependencies", return_value="boom") as sync, \
                    patch.object(self_deploy.subprocess, "run", return_value=cp(1, "", "red")), \
                    patch.object(self_deploy, "_log"):
                return self_deploy.deploy(payload()), sync.called
        row("self_deploy: diff failed syncs anyway", deploy(cp(128, "", "fatal")), ("deps-failed", True))
        row("self_deploy: no manifest changed does not sync", deploy(cp(0, "consumer/poll.py\n")), ("tests-red", False))
        row("self_deploy: a changed manifest syncs", deploy(cp(0, "pyproject.toml\n")), ("deps-failed", True))

        # 14. core_upgrade.run_upgrade, template_routing
        def upgrade(refs=(0, "biffo/core-upgrade-1\n"), tree=(0, "a.py\n")):
            def run(args, cwd=None, env=None, timeout=None):
                if args[:2] == ["git", "for-each-ref"]:
                    return MagicMock(returncode=refs[0], stdout=refs[1], stderr="fatal: refs")
                if args[:2] == ["git", "diff-tree"]:
                    return MagicMock(returncode=tree[0], stdout=tree[1], stderr="fatal: tree")
                if args[:2] == ["git", "log"]:
                    return MagicMock(returncode=0, stdout="chore: upgrade\n", stderr="")
                return MagicMock(returncode=0, stdout="", stderr="")
            with patch("consumer.extensions.biffo.core_upgrade.run_bounded", side_effect=run), \
                    patch("consumer.extensions.biffo.core_upgrade.env_for", return_value={}), \
                    patch("consumer.extensions.biffo.core_upgrade.install_dependencies", return_value="x"), \
                    patch("consumer.extensions.biffo.core_upgrade.cleanup"), \
                    patch("consumer.extensions.biffo.core_upgrade.rebase.find_remaining_conflict_markers", return_value=[]):
                return core_upgrade.run_upgrade(Path("/w"), REPO, "dev")
        row("run_upgrade: for-each-ref failed is not ALREADY_DONE", upgrade(refs=(128, ""))[0], None)
        row("run_upgrade: for-each-ref says why", "for-each-ref" in upgrade(refs=(128, ""))[1], True)
        row("run_upgrade: diff-tree failed is not 'no files'", upgrade(tree=(128, ""))[0], None)
        row("run_upgrade: a real no-branch stays ALREADY_DONE", upgrade(refs=(0, ""))[0], "ALREADY_DONE")
        row("run_upgrade: a clean upgrade is DONE", upgrade()[0], "DONE")
        row("template body: unchecked says so",
            "could not be checked" in template_routing.format_template_issue_body(REPO, 3, ["a"], "p", unchecked=True), True)
        row("template body: checked is unchanged",
            "could not be checked" in template_routing.format_template_issue_body(REPO, 3, ["a"], "p"), False)

        for name, got, want in rows:
            with self.subTest(name):
                if want is COULD_NOT_READ:
                    self.assertIs(got, COULD_NOT_READ)
                elif want is None:
                    self.assertIsNone(got)
                else:
                    self.assertEqual(got, want)
        self.assertGreaterEqual(len(rows), 85)


class RemainingReadersTest(unittest.TestCase):
    """The readers #1199 left: liveness, escalate, routes, self_deploy/checks and owner_comments, and the other places
    with the same cause. A real answer is in the table beside each failed read."""

    def test_a_failed_read_is_never_an_answer(self):
        rows = []

        def row(name, got, want):
            rows.append((name, got, want))

        # 1. liveness: unread comments of a wait target are noted, never "no question and options"
        def dead(comments, state="open", labels=("needs-human",), pr=None):
            data = {"state": state, "labels": [{"name": n} for n in labels], "pull_request": pr}
            with patch("consumer.waiting._gh_json", side_effect=[data, comments]), \
                    patch("consumer.liveness._note_unread") as noted:
                return liveness._target_dead((REPO, 4)), noted.called
        row("_target_dead: comments unread", dead(None), (None, True))
        row("_target_dead: a real empty thread is bare", dead([]),
            ("a bare `needs-human` item (no question and options)", False))
        row("_target_dead: closed-unmerged needs no comments", dead(None, "closed", (), {"merged_at": None}),
            ("a closed-unmerged PR", False))
        with patch("consumer.liveness.in_progress_count", return_value=None), \
                patch("consumer.liveness._list_prs", return_value=[]), \
                patch("consumer.liveness._list_items", return_value=[]), \
                patch("consumer.liveness.lease.held_names", return_value=[]), \
                patch("consumer.liveness.queue_oldest_age_seconds", return_value=None):
            unscanned: list[str] = []
            liveness.find_stuck([REPO], now=1000.0, unread=unscanned)
        row("find_stuck: unread in-progress count is noted", unscanned, [f"{REPO} (its in-progress count)"])
        with patch("consumer.liveness.find_stuck", return_value=[]), \
                patch("consumer.liveness.capability_gap.list_open_issues", return_value=None):
            row("liveness.scan: unread open issues are not 'no report'",
                "could not be looked up" in liveness.scan([REPO]), True)

        # 2. escalate: an unread default branch defers; no fixed options, no label
        def parked(fn, branch):
            with patch("consumer.escalate._default_branch", return_value=branch), \
                    patch("consumer.waiting.find_record", return_value=(1, {})), \
                    patch("consumer.waiting.update_record", return_value=True) as written, \
                    patch("consumer.escalate.item_context", return_value="c"), \
                    patch("consumer.decision.propose_decision", return_value=None), \
                    patch("consumer.decision.post_decision_proposal", return_value=None), \
                    patch("consumer.precondition.take_recommended", return_value=None), \
                    patch("consumer.escalate.transition", return_value=True) as moved, \
                    patch("consumer.escalate._post") as post, \
                    patch("consumer.escalate.post_issue_comment", return_value=True) as comment:
                got = unread(fn)
                return got if got == "DEFERRED" else "ran", moved.called or post.called or comment.called or written.called
        item = Item(REPO, 3)
        row("_decider_proposal: branch unread", parked(lambda: escalate._decider_proposal(item, "k", "d"), None),
            ("DEFERRED", False))
        row("fail: branch unread writes nothing", parked(lambda: escalate.fail(item, "closer", "NOT_CLOSE", "c"), None),
            ("DEFERRED", False))
        row("fail: a read branch parks", parked(lambda: escalate.fail(item, "closer", "NOT_CLOSE", "c"), "main"),
            ("ran", True))
        decide = lambda: escalate.decide(item, reserved="r", fallback_comment="f")  # noqa: E731
        row("decide: branch unread writes nothing", parked(decide, None), ("DEFERRED", False))
        row("decide: a read branch parks", parked(decide, "main"), ("ran", True))

        # 3. routes: an unread PR on a release route defers before anything is written
        def routed(fn, pr):
            with patch("consumer.poll.fetch_pr", return_value=pr), patch("consumer.poll.release_issue") as release, \
                    patch("consumer.budget.record_outcome") as charged, \
                    patch("consumer.precondition.resolve", return_value="waited") as resolved, \
                    patch("consumer.escalate._default_branch", return_value="main"), \
                    patch("consumer.decision.post_decision_proposal") as proposed:
                got = unread(fn)
                if got == "DEFERRED":
                    return got, any(m.called for m in (release, charged, resolved, proposed))
                return "ran", release.call_args.args[1] if release.called else None
        finish = lambda: routes.finish_route("builder", "COULD_NOT_FIX", REPO, 9)  # noqa: E731
        row("finish_route: PR unread", routed(finish, None), ("DEFERRED", False))
        row("finish_route: the PR's issue is released", routed(finish, {"headRefName": "fleet/issue-4"}), ("ran", 4))
        row("finish_route: a PR with no issue releases none", routed(finish, {"body": "", "headRefName": "x"}),
            ("ran", None))
        row("apply_route: PR unread defers first",
            routed(lambda: routes.apply_route("rebaser", "COULD_NOT_RESOLVE", REPO, 9), None), ("DEFERRED", False))
        row("decide: PR unread defers before the decider",
            routed(lambda: escalate.decide(Item(REPO, 9, "pr"), reserved="r", fallback_comment="f", agent="builder",
                                           outcome="BOUNDS_EXTENSION_NEEDED"), None), ("DEFERRED", False))

        # 4. ancestry: merge-base above 1 is "could not read", never "does not contain"
        def running(result, sha="abc"):
            with patch.object(self_deploy, "RUNNING_SHA", "f" * 40), patch.object(self_deploy, "_git", return_value=result), \
                    patch.object(self_deploy, "_log"):
                return self_deploy.running_includes(sha)
        broken = cp(128, "", "fatal: not a git repository")
        row("running_includes: git error", running(broken), COULD_NOT_READ)
        row("running_includes: not an ancestor", running(cp(1)), False)
        row("running_includes: an ancestor", running(cp()), True)
        row("running_includes: a commit the clone lacks", running(cp(128, "", "fatal: Not a valid commit name abc")), False)
        row("running_includes: the running commit missing is unread",
            running(cp(128, "", f"fatal: Not a valid commit name {'f' * 40}")), COULD_NOT_READ)
        with patch.object(self_deploy, "DEPLOY_DIR", Path(__file__).resolve().parent), patch.object(self_deploy, "_log"):
            row("ancestry: real git, an absent commit", self_deploy.ancestry("0" * 40, "HEAD") in (False,), True)
        with patch("consumer.checks._delivery_path", return_value=("fleet", "")), \
                patch("consumer.self_deploy.running_includes", return_value=COULD_NOT_READ):
            row("delivered: running fleet unread is error:", checks.delivered(REPO, "abc")["evidence"].startswith("error:"), True)

        def ran(*results):
            with patch("consumer.run_journal.run_commits", return_value=["c" * 40, "d" * 40]), \
                    patch.object(self_deploy, "_git", side_effect=[cp(), *results]), patch.object(self_deploy, "_log"):
                got = checks.agent_ran("closer", "abc")
                return got["ok"], got["evidence"].startswith("error:")
        row("agent_ran: git error is error:", ran(broken, cp(1)), (False, True))
        row("agent_ran: another run still shows it", ran(broken, cp()), (True, False))
        row("agent_ran: no later run", ran(cp(1), cp(1)), (False, False))
        with patch("consumer.checks.subprocess.run", return_value=broken), patch.object(self_deploy, "_log"):
            row("_git_contains: git error", checks._git_contains(Path("/w"), "abc"), COULD_NOT_READ)
        fleet = (self_deploy.FLEET_REPO, 5)
        for is_pr in (True, False):
            waiting._unreadable_targets.clear()
            with patch("consumer.waiting.read_target", return_value={"state": "closed", "labels": [], "is_pr": is_pr}), \
                    patch("consumer.waiting._gh_json", return_value={"merged_at": "t", "merge_commit_sha": "abc"}), \
                    patch("consumer.waiting._fleet_issue_delivery", return_value=["abc"]), \
                    patch("consumer.self_deploy.running_includes", return_value=COULD_NOT_READ):
                row(f"is_met: running unread (pr={is_pr}) is unmet and retried",
                    (waiting.is_met(fleet), fleet in waiting._unreadable_targets), (False, True))
        waiting._unreadable_targets.clear()
        with patch("consumer.self_verify.running_includes", return_value=COULD_NOT_READ):
            judged = self_verify.build_record(["The poller runs the merged commit."], [], ["abc"]).results[0]
        row("build_record: running unread says so", "could not be read" in judged.evidence, True)
        row("build_record: running unread never passes", judged.status, self_verify.UNVERIFIABLE)

        # 5. owner_comments: unread linked PRs, linked comments, own answers or body defer
        def linked(result):
            with patch("consumer.owner_comments._run", return_value=result), \
                    patch("consumer.owner_comments.env_for", return_value={}):
                return owner_comments._linked_prs(REPO, 7)
        row("_linked_prs: gh failed", linked(failed()), COULD_NOT_READ)
        row("_linked_prs: unparseable", linked(ok("nope")), COULD_NOT_READ)
        row("_linked_prs: really none", linked(ok("[]")), [])

        def briefed(prs=(), comments=lambda repo, n: [], answers=(), source=ok("")):
            def run(args, env=None):
                if args[:3] == ["gh", "pr", "list"]:
                    return failed() if prs is None else ok(json.dumps([{"number": n, "headRefName": "fleet/issue-7"}
                                                                       for n in prs]))
                return source
            with patch("consumer.owner_comments._run", side_effect=run), \
                    patch("consumer.owner_comments.env_for", return_value={}), \
                    patch("consumer.owner_comments.fetch_raw_comments", side_effect=comments), \
                    patch("consumer.owner_comments.item_answers", return_value=answers if answers is COULD_NOT_READ else []), \
                    patch("consumer.waiting.find_record", return_value=(None, None)):
                got = unread(owner_comments.owner_input, Item(REPO, 7))
                return got if got == "DEFERRED" else "briefed"
        row("owner_input: linked PRs unread", briefed(prs=None), "DEFERRED")
        row("owner_input: a linked PR's comments unread", briefed(prs=[9], comments=lambda r, n: None if n == 9 else []),
            "DEFERRED")
        row("owner_input: its answers unread", briefed(answers=COULD_NOT_READ), "DEFERRED")
        row("owner_input: its body unread", briefed(source=failed()), "DEFERRED")
        row("owner_input: everything read", briefed(prs=[9]), "briefed")

        # The same cause elsewhere
        runs = {"check_runs": [{"name": "extra", "status": "completed", "conclusion": "failure"}]}
        with patch("consumer.waiting._gh_json", return_value=runs), patch("consumer.poll.fetch_pr", return_value=None):
            row("checks_conclusion: PR unread", precondition.checks_conclusion(Item(REPO, 9, "pr"), "abc"), COULD_NOT_READ)
        with patch("consumer.prosecutor_remaining_scope.already_filed", return_value=False), \
                patch("consumer.closure.fetch_issue", return_value=COULD_NOT_READ), \
                patch("consumer.prosecutor_remaining_scope.file_scope_issue") as filed, patch("builtins.print"):
            got = prosecutor_remaining_scope.dispatch_prosecutor_remaining_scope(
                REPO, 9, "### Remaining scope\nGuard\nImplement a guard.\n", "", 4)
        row("remaining scope: parent unread files nothing", ("nothing filed" in got, filed.called), (True, False))
        with patch("consumer.refused_work.bundle_path", return_value=Path(__file__)), \
                patch("consumer.refused_work.run_bounded", side_effect=[ok(), failed(code=128)]), \
                patch("consumer.refused_work.log") as said:
            refused_work.restore(Path("/w"), REPO, 3, "b", only_onto_head=True)
        row("refused_work.restore: merge-base error is logged", "could not read" in str(said.call_args), True)

        for name, got, want in rows:
            with self.subTest(name):
                if want is COULD_NOT_READ:
                    self.assertIs(got, COULD_NOT_READ)
                else:
                    self.assertEqual(got, want)


if __name__ == "__main__":
    unittest.main()
