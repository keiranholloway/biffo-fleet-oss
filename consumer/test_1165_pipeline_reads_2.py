"""#1165 (part 2): a GitHub or git read that fails is never acted on as "absent", "no", "none", "not waiting" or "not behind".

The readers named below return COULD_NOT_READ, and each caller defers the message (pool.RecordUnread), retries it
(retry.failed), remembers it, or takes the documented safe outcome, when the read fails. The table test covers each
reader and caller once. The separate tests cover what must not happen: a builder sent over an unreadable rollup, the
liveness report closed over a list that could not be read, an owner comment on a PR that could not be read dropped,
and an approval trailer read without the trust filter."""

from __future__ import annotations

import hashlib
import hmac
import json
import subprocess
import unittest
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

from consumer._testing import no_review_open_module
from consumer import build, ci_evidence, decide as D, dispatch, liveness, merge_order, no_verdict
from consumer import approval_trailers, owner_comments, poll, pool, waiting
from consumer.reads import COULD_NOT_READ
from consumer.transition import Item

REPO = "o/r"


def failed(stderr="HTTP 502"):
    return subprocess.CompletedProcess([], 1, stdout="", stderr=stderr)


def ok(stdout):
    return subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")


def unread(fn, *args, **kwargs):
    """What `fn` gives when its read fails: its return value, or "DEFERRED" for the pool.RecordUnread it raised."""
    try:
        return fn(*args, **kwargs)
    except pool.RecordUnread:
        return "DEFERRED"
    finally:
        pool.clear_deferred()  # a deferral marks this thread; each row is its own message


def signed(payload: dict, event: str | None = None) -> tuple[str, str, dict]:
    body = json.dumps(payload)
    signature = "sha256=" + hmac.new(b"s", body.encode(), hashlib.sha256).hexdigest()
    attributes = {"x-hub-signature-256": {"StringValue": signature}, "x-github-delivery": {"StringValue": "d1"}}
    if event:
        attributes["x-github-event"] = {"StringValue": event}
    return "s", body, attributes


def setUpModule():
    no_review_open_module()


class ReadersAndCallersTest(unittest.TestCase):
    """One row per fixed reader or caller: a failed read gives COULD_NOT_READ, a deferral, or the safe outcome."""

    def test_a_failed_read_is_never_absent(self):
        rows = []

        def row(name, got, want):
            rows.append((name, got, want))

        # 1. waiting.awaits_merge
        for why, labels in (("gh failed", None), ("no token", RuntimeError("no token"))):
            with patch("consumer.waiting.current_issue_labels",
                       **({"side_effect": labels} if isinstance(labels, Exception) else {"return_value": labels})):
                row(f"awaits_merge: labels unreadable ({why})", waiting.awaits_merge(REPO, 3, 9), COULD_NOT_READ)
        with patch("consumer.waiting.current_issue_labels", return_value=set()):
            row("awaits_merge: a real empty label set stays False", waiting.awaits_merge(REPO, 3, 9), False)
        with patch("consumer.poll.waiting.awaits_merge", return_value=COULD_NOT_READ), \
                patch("consumer.poll.find_referenced_issue", return_value=3), \
                patch("consumer.poll.load_enabled_repos", return_value={REPO}), \
                patch("consumer.poll.waiting.recheck_waiters") as recheck, \
                patch("consumer.poll.after_merge") as after, patch("consumer.poll.check_merged_pr") as merged:
            payload = {"action": "closed", "repository": {"full_name": REPO},
                       "pull_request": {"number": 9, "merged": True, "body": "Refs #3", "title": "t",
                                        "head": {"sha": "abc", "ref": "fix/3"}, "base": {"ref": "main"}}}
            row("handle_message: awaits_merge unreadable defers",
                unread(poll.handle_message, *signed(payload, "pull_request")), "DEFERRED")
            for mock in (recheck, after, merged):
                mock.assert_not_called()
        with patch("consumer.poll.waiting.awaits_merge", return_value=COULD_NOT_READ), \
                patch("consumer.open_pr_dependency.depend_on_open_pr") as depend, \
                patch("consumer.poll.submit_background"):
            poll.release_issue(REPO, 3, "ctx", 9)
            depend.assert_not_called()  # no wait is written over a post-merge wait that may be there

        # 2. owner_reply
        item = Item(REPO, 5, "pr")
        with patch("consumer.poll.fetch_pr", return_value=None):
            row("owner_reply: PR unreadable defers",
                unread(poll.owner_reply, item, {"body": "x"}, {"labels": {"needs-human"}}), "DEFERRED")
        with patch("consumer.poll.fetch_pr", side_effect=RuntimeError("no token")):
            row("owner_reply: PR, no token, defers",
                unread(poll.owner_reply, item, {"body": "x"}, {"labels": {"needs-human"}}), "DEFERRED")
        with patch("consumer.poll.current_issue_labels", return_value=None):
            row("owner_reply: labels unreadable and no payload defers",
                unread(poll._owner_reply_labels, Item(REPO, 5), None), "DEFERRED")
            row("owner_reply: labels unreadable, the payload's stand",
                poll._owner_reply_labels(Item(REPO, 5), {"needs-human"}), {"needs-human"})
        with patch("consumer.poll.current_issue_view", return_value=None):
            row("owner_reply: closed state unreadable and no payload defers",
                unread(poll._issue_closed, Item(REPO, 5), {}), "DEFERRED")
            row("owner_reply: closed state unreadable, the payload's stands",
                poll._issue_closed(Item(REPO, 5), {"state": "CLOSED"}), True)
        with patch("consumer.poll.current_issue_labels", return_value={"needs-human"}), \
                patch("consumer.poll.current_issue_view", return_value=(False, {"needs-human"})), \
                patch("consumer.poll._issue_row", return_value=None), \
                patch("consumer.poll._stalled_choice", return_value=None):
            row("owner_reply: no title or default branch, unreadable, defers",
                unread(poll.owner_reply, Item(REPO, 5), {"body": "x"}), "DEFERRED")

        # 3. _is_waiting
        with patch("consumer.poll.current_issue_labels", return_value=None):
            row("_is_waiting: labels unreadable", poll._is_waiting(REPO, 3), COULD_NOT_READ)
        with patch("consumer.poll.current_issue_labels", side_effect=RuntimeError("no token")):
            row("_is_waiting: no token", poll._is_waiting(REPO, 3), COULD_NOT_READ)
        with patch("consumer.poll.current_issue_labels", return_value=set()):
            row("_is_waiting: no labels is not waiting", poll._is_waiting(REPO, 3), False)
        with patch("consumer.poll.current_issue_labels", return_value={"waiting"}):
            row("_is_waiting: waiting", poll._is_waiting(REPO, 3), True)
        with patch("consumer.poll.waiting.migrate_issue", return_value=False), \
                patch("consumer.poll._is_waiting", return_value=COULD_NOT_READ), \
                patch("consumer.poll.check_ready_for_triage") as triage, \
                patch("consumer.liveness.is_liveness_issue", return_value=False):
            row("dispatch_issue_triage: labels unreadable defers",
                unread(poll.dispatch_issue_triage, REPO, 3, "t", "b", "main"), "DEFERRED")
            triage.assert_not_called()

        # 4. rebase_if_conflicting, handle_push_message, redispatch_pr, the resume job, _release_ended
        with patch("consumer.poll.fetch_pr", return_value=None):
            row("rebase_if_conflicting: PR unreadable defers",
                unread(poll.rebase_if_conflicting, REPO, 5, None, None, None), "DEFERRED")
            row("redispatch_pr: PR unreadable", poll.redispatch_pr(REPO, 5, "ctx"), COULD_NOT_READ)
            row("_release_ended: PR unreadable is not ended", poll._release_ended(REPO, 5), False)
        with patch("consumer.poll.fetch_pr", return_value={"state": "CLOSED"}):
            row("redispatch_pr: a closed PR stays None", poll.redispatch_pr(REPO, 5, "ctx"), None)
            row("_release_ended: a closed PR is ended", poll._release_ended(REPO, 5), True)
        push = {"repository": {"full_name": REPO, "default_branch": "main"}, "ref": "refs/heads/main"}
        for why, result in (("gh failed", failed()), ("bad json", ok("not json"))):
            with patch("consumer.poll.load_enabled_repos", return_value={REPO}), \
                    patch("consumer.poll.subprocess.run", return_value=result), \
                    patch("consumer.poll.env_for", return_value={}), \
                    patch("consumer.poll.rebase_if_conflicting") as rebase:
                row(f"handle_push_message: PR list unreadable ({why}) defers",
                    unread(poll.handle_push_message, *signed(push, "push")), "DEFERRED")
                rebase.assert_not_called()
        with patch("consumer.poll.fetch_pr", return_value=None), \
                patch("consumer.poll.waiting.forget_entries"), patch("consumer.poll._startup_waiting_job"), \
                patch("consumer.poll._startup_backstop_job"), patch("consumer.poll.redispatch_pr") as redispatch, \
                patch("consumer.poll.usage_limit.remember_pr") as remember, \
                patch("consumer.precondition.reroute_needs_human"), \
                patch("consumer.poll.load_enabled_repos", return_value=set()):
            poll._usage_limit_resume_job([[REPO, 5]])
            row("_usage_limit_resume_job: PR unreadable is remembered again", remember.call_args_list,
                [unittest.mock.call(REPO, 5)])
            redispatch.assert_not_called()
        with patch("consumer.poll.fetch_pr", return_value={"state": "OPEN", "labels": []}), \
                patch("consumer.poll.waiting.forget_entries"), patch("consumer.poll._startup_waiting_job"), \
                patch("consumer.poll._startup_backstop_job"), \
                patch("consumer.poll.redispatch_pr", return_value=COULD_NOT_READ), \
                patch("consumer.poll.usage_limit.remember_pr") as remember, \
                patch("consumer.precondition.reroute_needs_human"), \
                patch("consumer.poll.load_enabled_repos", return_value=set()):
            poll._usage_limit_resume_job([[REPO, 5]])
            row("_usage_limit_resume_job: a redispatch that could not read is remembered again",
                remember.call_args_list, [unittest.mock.call(REPO, 5)])

        # redispatch_pr's callers
        with patch("consumer.waiting.find_record", return_value=(1, {"targets": [], "reason": "r"})), \
                patch("consumer.waiting.transition", return_value=True), patch("consumer.waiting._clear"), \
                patch("consumer.poll.redispatch_pr", return_value=COULD_NOT_READ), \
                patch("consumer.waiting._write_record"), \
                patch("consumer.waiting.retry.failed") as retried, patch("consumer.waiting.retry.done") as done:
            row("waiting._release_pr: PR unreadable is retried, not re-dispatched",
                waiting._release_pr(Item(REPO, 5, "pr"), "ctx"), "release failed, retried by the check pass")
            retried.assert_called_once()
            done.assert_not_called()
        with patch("consumer.poll.redispatch_pr", return_value=COULD_NOT_READ), \
                patch("consumer.decide.current_labels", return_value={"needs-human"}), \
                patch("consumer.transition.transition", return_value=True), patch("consumer.escalate._post"):
            from consumer import precondition

            row("precondition._return_to_flow: PR unreadable defers",
                unread(precondition._return_to_flow, Item(REPO, 5, "pr"), "why", "evidence"), "DEFERRED")
        retried_items = []
        with patch("consumer.merge_order.queue", return_value=[{"number": 5, "labels": [], "mergeStateStatus": "CLEAN",
                                                                "headRefOid": "a"}]), \
                patch("consumer.merge_order.waiting.clear_waits"), \
                patch("consumer.poll.redispatch_pr", return_value=COULD_NOT_READ), \
                patch("consumer.merge_order.retry.failed", side_effect=lambda i, w: retried_items.append(i)):
            row("merge_order._advance: PR unreadable is retried, not re-dispatched",
                merge_order.advance(REPO, "startup"), "#5: could not be read, retried by the check pass")
            row("merge_order._advance: PR unreadable defers in a handler",
                unread(merge_order.advance, REPO, "delivery d1", True), "DEFERRED")
        row("merge_order._advance: retried once", retried_items, [Item(REPO, 5, "pr")])

        # 5. merge_order
        with patch("consumer.merge_order.subprocess.run", return_value=failed()), \
                patch("consumer.merge_order.env_for", return_value={}):
            row("merge_order._open_prs: gh failed", merge_order._open_prs(REPO), COULD_NOT_READ)
            row("merge_order.queue: propagates", merge_order.queue(REPO), COULD_NOT_READ)
            row("merge_order.ahead_of: could not read", merge_order.ahead_of(REPO, 5), COULD_NOT_READ)
            row("merge_order.advance: not advanced, no deferral outside a handler", merge_order.advance(REPO), None)
            row("merge_order.advance: a handler defers", unread(merge_order.advance, REPO, "d", True), "DEFERRED")
        with patch("consumer.merge_order.subprocess.run", return_value=ok("not json")), \
                patch("consumer.merge_order.env_for", return_value={}):
            row("merge_order._open_prs: bad json", merge_order._open_prs(REPO), COULD_NOT_READ)
        with patch("consumer.merge_order.subprocess.run", return_value=ok("[]")), \
                patch("consumer.merge_order.env_for", return_value={}):
            row("merge_order._open_prs: a real empty list stays []", merge_order._open_prs(REPO), [])
        with patch("consumer.merge_order.queue", return_value=COULD_NOT_READ):
            row("merge_order._cap_target: unreadable falls back to the timer", merge_order._cap_target(REPO, 5), None)
        with patch("consumer.merge_order.ahead_of", return_value=COULD_NOT_READ), ExitStack() as stack:
            P = "consumer.decide."
            for name, kwargs in (("pr_diff", {"return_value": ""}), ("current_head_sha", {"return_value": "abc"}),
                                 ("open_high_severity_codeql_alerts", {"return_value": []}),
                                 ("squash_body_with_trailers", {"return_value": None}), ("post_comment", {}),
                                 ("merge", {"return_value": False}),
                                 ("merge_block_reason", {"return_value": (D.ACTION_BEHIND, "b")})):
                stack.enter_context(patch(P + name, **kwargs))
            update = stack.enter_context(patch(P + "update_branch", return_value=True))
            row("decide: the merge order unreadable defers, the branch is not updated out of turn",
                unread(D.decide, REPO, 5, "SURVIVES", "abc"), "DEFERRED")
            update.assert_not_called()

        # 6. liveness (see LivenessTest)

        # 7. no_verdict._waits_again
        record = {"no_verdict": {"prosecutor": {"runs": 2, "gap": 44}}}
        with patch("consumer.waiting.read_target", return_value=COULD_NOT_READ):
            row("no_verdict._waits_again: target unreadable keeps the wait",
                no_verdict._waits_again(record, (REPO, 44)), True)
        with patch("consumer.waiting.read_target", return_value={"state": "closed"}):
            row("no_verdict._waits_again: a closed target ends it",
                no_verdict._waits_again(record, (REPO, 44)), False)

        # 8. decide readers
        with patch("consumer.decide._run", return_value=failed()), patch("consumer.decide.env_for", return_value={}):
            row("failed_check_details: rollup unreadable", D.failed_check_details(REPO, 5), COULD_NOT_READ)
            row("read_merge_state: unreadable", D.read_merge_state(REPO, 5), COULD_NOT_READ)
            row("settle_merge_state: unreadable", D.settle_merge_state(REPO, 5), COULD_NOT_READ)
            row("behind_base: unreadable", D.behind_base(REPO, 5), COULD_NOT_READ)
            row("merge_block_reason: merge state unreadable defers", unread(D.merge_block_reason, REPO, 5), "DEFERRED")
        with patch("consumer.decide._run", return_value=ok("not json")), patch("consumer.decide.env_for", return_value={}):
            row("failed_check_details: rollup bad json", D.failed_check_details(REPO, 5), COULD_NOT_READ)
            row("read_merge_state: bad json", D.read_merge_state(REPO, 5), COULD_NOT_READ)
        with patch("consumer.decide._run", return_value=ok("[]")), patch("consumer.decide.env_for", return_value={}):
            row("failed_check_details: a real empty rollup stays []", D.failed_check_details(REPO, 5), [])
        with patch("consumer.decide._run", return_value=ok(json.dumps({"mergeStateStatus": "", "reviewDecision": ""}))), \
                patch("consumer.decide.env_for", return_value={}):
            row("read_merge_state: a readable empty state stays ('', '')", D.read_merge_state(REPO, 5), ("", ""))
        view = ok(json.dumps({"baseRefName": "main", "headRefOid": "abc"}))
        with patch("consumer.decide._run", return_value=view), patch("consumer.decide.env_for", return_value={}), \
                patch("consumer.decide._api_json", return_value=None):
            row("behind_base: comparison unreadable", D.behind_base(REPO, 5), COULD_NOT_READ)
        with patch("consumer.decide._run", return_value=view), patch("consumer.decide.env_for", return_value={}), \
                patch("consumer.decide._api_json", return_value={"behind_by": 0}):
            row("behind_base: a readable zero stays False", D.behind_base(REPO, 5), False)
        with patch("consumer.decide._run", return_value=view), patch("consumer.decide.env_for", return_value={}), \
                patch("consumer.decide._api_json", return_value={"behind_by": 2}):
            row("behind_base: behind", D.behind_base(REPO, 5), True)
        rollup = [{"name": "ci", "status": "COMPLETED", "conclusion": "FAILURE",
                   "detailsUrl": "https://github.com/o/r/actions/runs/1/job/11"}]
        with patch("consumer.decide._run", return_value=ok(json.dumps(rollup))), \
                patch("consumer.decide.env_for", return_value={}), patch("consumer.decide._api_json", return_value=None):
            [entry] = D.failed_check_details(REPO, 5)
            row("failed_check_details: a job that could not be read is unknown", entry.get("unknown"), True)
        with patch("consumer.decide.read_merge_state", return_value=("BLOCKED", "")), \
                patch("consumer.decide.failed_check_details", return_value=[{"name": "ci", "job_id": 11,
                                                                            "runner_lost": None, "unknown": True}]):
            row("merge_block_reason: an unknown failed job defers", unread(D.merge_block_reason, REPO, 5), "DEFERRED")
        with patch("consumer.decide.read_merge_state", return_value=("BLOCKED", "")), \
                patch("consumer.decide.failed_check_details", return_value=COULD_NOT_READ):
            row("merge_block_reason: rollup unreadable defers (no wait)", unread(D.merge_block_reason, REPO, 5),
                "DEFERRED")
        with patch("consumer.decide.read_merge_state", return_value=("BLOCKED", "")), \
                patch("consumer.decide.failed_check_details", return_value=[{"name": "ci", "runner_lost": None}]), \
                patch("consumer.decide.base_branch_name", return_value="main"), \
                patch("consumer.decide.required_check_contexts", return_value={"ci"}), \
                patch("consumer.decide.behind_base", return_value=COULD_NOT_READ):
            row("merge_block_reason: distance unreadable defers", unread(D.merge_block_reason, REPO, 5), "DEFERRED")
        with patch("consumer.decide.read_merge_state", side_effect=[("BLOCKED", ""), COULD_NOT_READ]), \
                patch("consumer.decide.failed_check_details", return_value=[]), \
                patch("consumer.decide.never_reported_required_checks", return_value=[]), \
                patch("consumer.decide._nothing_pending", return_value=True):
            row("merge_block_reason: the second state read unreadable defers",
                unread(D.merge_block_reason, REPO, 5), "DEFERRED")
        with patch("consumer.decide.failed_check_details", return_value=COULD_NOT_READ), \
                patch("consumer.decide.base_branch_name", return_value="main"), \
                patch("consumer.decide.required_check_contexts", return_value={"ci"}), \
                patch("consumer.decide.work_on") as work:
            row("rerun_lost_runners: rollup unreadable defers",
                unread(D.rerun_lost_runners, REPO, 5, "abc", "s", "c"), "DEFERRED")
            work.assert_not_called()
        with patch("consumer.decide.failed_check_details", return_value=COULD_NOT_READ):
            row("ci_failure_brief: rollup unreadable is an empty brief", D.ci_failure_brief(REPO, 5), "")
        for name, kwargs in (("behind_base unreadable", {"behind": COULD_NOT_READ, "details": []}),
                             ("rollup unreadable", {"behind": False, "details": COULD_NOT_READ}),
                             ("unknown job", {"behind": False, "details": [{"name": "ci", "runner_lost": None,
                                                                            "unknown": True}]})):
            with patch("consumer.decide.current_head_sha", return_value="abc"), \
                    patch("consumer.decide.behind_base", return_value=kwargs["behind"]), \
                    patch("consumer.decide.failed_check_details", return_value=kwargs["details"]), \
                    patch("consumer.decide.rerun_jobs") as rerun, patch("consumer.decide.update_branch") as update:
                row(f"build.recover_no_diff: {name} defers, no needs-human",
                    unread(build.recover_no_diff, REPO, 5), "DEFERRED")
                rerun.assert_not_called()
                update.assert_not_called()
        with patch("consumer.decide.behind_base", return_value=COULD_NOT_READ), \
                patch("consumer.decide.update_branch") as update:
            row("build.update_from_base: unreadable defers, the builder is not sent",
                unread(build.update_from_base, REPO, 5), "DEFERRED")
            update.assert_not_called()
        with patch("consumer.merged_check.failed_check_details", return_value=COULD_NOT_READ), \
                patch("consumer.merged_check.file_red_check_issue") as file:
            from consumer import merged_check

            row("check_merged_pr: rollup unreadable files nothing",
                merged_check.check_merged_pr(REPO, 3, "abc", "main"), "the check rollup could not be read, not checked")
            file.assert_not_called()

        # 9. dispatch.fetch_claim_text
        with patch("consumer.closure.fetch_issue", return_value=COULD_NOT_READ):
            row("fetch_claim_text: issue unreadable defers, never the PR title",
                unread(dispatch.fetch_claim_text, REPO, "pr title", "Refs #12"), "DEFERRED")
        with patch("consumer.closure.fetch_issue", return_value=None):
            row("fetch_claim_text: a real 'not an issue' keeps the PR title",
                dispatch.fetch_claim_text(REPO, "pr title", "Refs #12"), "pr title")
        with patch("consumer.closure.fetch_issue", return_value={"title": "T", "body": "B"}):
            row("fetch_claim_text: the issue's text", dispatch.fetch_claim_text(REPO, "pr title", "Refs #12"), "T\n\nB")

        # 10. implement claims
        from consumer import implement
        from consumer.issue_state import STATE_IN_PROGRESS

        with patch("consumer.issue_state.current_issue_labels", return_value=None), \
                patch("consumer.transition._labels_of", return_value=None), \
                patch("consumer.implement.apply_route") as route, patch("consumer.implement.post_comment_on_issue") as post, \
                patch("consumer.transition.transition") as transition, patch("consumer.budget.record_outcome"), \
                patch("consumer.implement.log") as log:
            implement._release_claim("TEMPLATE_ROUTED", REPO, 5)
            implement.requeue_interrupted(REPO, 5, "push")
            row("implement: unreadable labels route and release nothing",
                (route.called, post.called, transition.called), (False, False, False))
            row("implement: the unreadable claim is logged", log.call_count, 2)
        with patch("consumer.issue_state.current_issue_labels", return_value={STATE_IN_PROGRESS}), \
                patch("consumer.implement.apply_route") as route:
            implement._release_claim("TEMPLATE_ROUTED", REPO, 5)
            row("implement._release_claim: a readable claim is still released", route.call_count, 1)
        with patch("consumer.issue_state.current_issue_labels", return_value=set()), \
                patch("consumer.implement.apply_route") as route:
            implement._release_claim("TEMPLATE_ROUTED", REPO, 5)
            row("implement._release_claim: readable labels without the claim release nothing", route.call_count, 0)

        # 11. owner_input
        with patch("consumer.owner_comments._issue_of_pr", return_value=COULD_NOT_READ), \
                patch("consumer.owner_comments.fetch_raw_comments", return_value=[]), \
                patch("consumer.owner_comments.fleet_bot_login", return_value="bot"):
            row("owner_input: a PR's linked issue unreadable defers",
                unread(owner_comments.owner_input, Item(REPO, 5, "pr")), "DEFERRED")
        with patch("consumer.owner_comments._run", return_value=failed()), \
                patch("consumer.owner_comments.env_for", return_value={}):
            row("_issue_of_pr: unreadable", owner_comments._issue_of_pr(REPO, 5), COULD_NOT_READ)
        with patch("consumer.owner_comments._run", return_value=ok(json.dumps({"body": "no ref", "headRefName": "x"}))), \
                patch("consumer.owner_comments.env_for", return_value={}):
            row("_issue_of_pr: a real 'no linked issue' stays None", owner_comments._issue_of_pr(REPO, 5), None)

        # 12. collect_trailers
        with patch("consumer.approval_trailers.fetch_raw_comments", return_value=None):
            row("collect_trailers: comments unreadable", approval_trailers.collect_trailers(REPO, [5]), COULD_NOT_READ)
        with patch("consumer.approval_trailers.fetch_raw_comments", side_effect=RuntimeError("no token")):
            row("collect_trailers: no token", approval_trailers.collect_trailers(REPO, [5]), COULD_NOT_READ)
        with patch("consumer.approval_trailers.fetch_raw_comments", return_value=None), \
                patch("consumer.decide.default_squash_body", return_value="d"):
            row("squash_body_with_trailers: comments unreadable defers",
                unread(D.squash_body_with_trailers, REPO, 5, None), "DEFERRED")
        with patch("consumer.approval_trailers.fetch_raw_comments", return_value=[]), \
                patch("consumer.approval_trailers.fleet_bot_login", return_value="bot"):
            row("collect_trailers: none stays []", approval_trailers.collect_trailers(REPO, [5]), [])

        # 13. ci_evidence
        with patch("consumer.ci_evidence._api", return_value=None):
            found_unread: list = []
            row("ci_evidence._test_counts: a log that could not be read",
                ci_evidence._test_counts(REPO, [{"id": 1, "name": "pytest", "status": "completed",
                                                 "app": {"slug": "github-actions"}}], ["test_a"], found_unread), {})
            row("ci_evidence._test_counts: names the unread job", found_unread, ["pytest"])

        for name, got, want in rows:
            with self.subTest(name):
                if want is COULD_NOT_READ:
                    self.assertIs(got, COULD_NOT_READ)
                elif want is None:
                    self.assertIsNone(got)
                else:
                    self.assertEqual(got, want)
        self.assertGreaterEqual(len(rows), 60)


class CiEvidenceBriefTest(unittest.TestCase):
    """A job log that could not be read is written into the brief as such, never as "not found in these runs' logs"."""

    def brief(self, log):
        runs = [{"id": 1, "name": "pytest", "status": "completed", "conclusion": "success",
                 "app": {"slug": "github-actions"}}]

        def api(repo, path):
            if "check-runs" in path:
                return json.dumps({"check_runs": runs})
            if path.startswith("actions/jobs/"):
                return log
            return None

        with patch("consumer.ci_evidence._api", side_effect=api):
            return ci_evidence.ci_evidence(REPO, "abc", "test_widget", heading="CI at {sha}", look_back=False)

    def test_an_unreadable_log_is_not_a_test_that_was_not_found(self):
        text = self.brief(None)
        self.assertIn("test_widget: could not be read", text)
        self.assertNotIn("not found in these runs' logs", text)

    def test_a_readable_log_without_the_test_is_not_found(self):
        self.assertIn("test_widget: not found in these runs' logs", self.brief("nothing relevant"))


class UnreadableRollupSendsNoBuilderTest(unittest.TestCase):
    """An unreadable rollup (or a job that could not be read) is never a code failure: no builder, no needs-human."""

    def test_merge_block_reason_defers_and_gives_no_action(self):
        for why, details in (("rollup", COULD_NOT_READ),
                             ("job", [{"name": "ci", "job_id": 11, "runner_lost": None, "unknown": True}])):
            with self.subTest(why), \
                    patch("consumer.decide.read_merge_state", return_value=("BLOCKED", "")), \
                    patch("consumer.decide.failed_check_details", return_value=details), \
                    patch("consumer.decide.base_branch_name", return_value="main"), \
                    patch("consumer.decide.required_check_contexts", return_value={"ci"}):
                with self.assertRaises(pool.RecordUnread):
                    D.merge_block_reason(REPO, 5)

    def test_decide_sends_no_builder_and_posts_no_wait_over_an_unreadable_rollup(self):
        with patch("consumer.decide.pr_diff", return_value=""), \
                patch("consumer.decide.current_head_sha", return_value="abc"), \
                patch("consumer.decide.open_high_severity_codeql_alerts", return_value=[]), \
                patch("consumer.decide.squash_body_with_trailers", return_value=None), \
                patch("consumer.decide.merge", return_value=False), \
                patch("consumer.decide.read_merge_state", return_value=("BLOCKED", "")), \
                patch("consumer.decide.failed_check_details", return_value=COULD_NOT_READ), \
                patch("consumer.decide.work_on") as work, patch("consumer.decide.wait_for_checks") as wait, \
                patch("consumer.decide.needs_human") as needs_human, patch("consumer.decide.post_comment"):
            with self.assertRaises(pool.RecordUnread):
                D.decide(REPO, 5, "SURVIVES", "abc")
        for mock in (work, wait, needs_human):
            mock.assert_not_called()

    def test_the_builder_that_found_no_diff_parks_nothing_over_an_unreadable_rollup(self):
        with patch("consumer.decide.current_head_sha", return_value="abc"), \
                patch("consumer.decide.behind_base", return_value=False), \
                patch("consumer.decide.failed_check_details", return_value=COULD_NOT_READ), \
                patch("consumer.decide.rerun_jobs") as rerun:
            with self.assertRaises(pool.RecordUnread):
                build.recover_no_diff(REPO, 5)
        rerun.assert_not_called()

    def test_a_readable_empty_rollup_still_recovers_to_none(self):
        with patch("consumer.decide.current_head_sha", return_value="abc"), \
                patch("consumer.decide.behind_base", return_value=False), \
                patch("consumer.decide.failed_check_details", return_value=[]):
            self.assertIsNone(build.recover_no_diff(REPO, 5))


class LivenessTest(unittest.TestCase):
    """A scan that could not read a list reports nothing clear: the open report is not closed."""

    def scan(self, listing, existing=99):
        edits = []
        with patch("consumer.liveness.in_progress_count", return_value=0), \
                patch("consumer.liveness._list", return_value=listing), \
                patch("consumer.liveness._list_prs", return_value=listing), \
                patch("consumer.liveness._list_items", return_value=[]), \
                patch("consumer.liveness.lease.held_names", return_value=[]), \
                patch("consumer.liveness.queue_oldest_age_seconds", return_value=None), \
                patch("consumer.liveness.capability_gap.list_open_issues",
                      return_value=[{"number": existing, "title": liveness.TITLE}] if existing else []), \
                patch("consumer.liveness._edit", side_effect=lambda r, n, a: edits.append((n, a)) or True), \
                patch("consumer.liveness.capability_gap.file_capability_gap", return_value=existing or 1):
            outcome = liveness.scan([REPO], now=1000.0)
        return outcome, edits

    def test_a_failed_list_does_not_close_the_report(self):
        outcome, edits = self.scan(COULD_NOT_READ)
        self.assertEqual(edits, [])
        self.assertNotIn("closed #99", outcome)
        self.assertIn(REPO, outcome)
        self.assertIn("could not be scanned", outcome)

    def test_a_clear_scan_still_closes_it(self):
        outcome, edits = self.scan([])
        self.assertEqual(outcome, "nothing stuck, closed #99")
        self.assertEqual(edits[0][1][0], "close")

    def test_the_report_body_names_what_could_not_be_scanned(self):
        body = liveness.format_report(["- o/r#1 -- stuck"], [f"{REPO} (its open PRs)"])
        self.assertIn("Not scanned", body)
        self.assertIn(f"{REPO} (its open PRs)", body)
        self.assertNotIn("Not scanned", liveness.format_report(["- o/r#1 -- stuck"]))

    def test_a_failed_list_with_other_findings_reports_them_and_the_gap(self):
        with patch("consumer.liveness.in_progress_count", return_value=0), \
                patch("consumer.liveness._list", return_value=COULD_NOT_READ), \
                patch("consumer.liveness._list_prs", return_value=[]), \
                patch("consumer.liveness._list_items", return_value=[]), \
                patch("consumer.liveness.lease.held_names", return_value=["issue-o__r#3"]), \
                patch("consumer.liveness.lease.held_since", return_value=0), \
                patch("consumer.liveness.queue_oldest_age_seconds", return_value=None), \
                patch("consumer.liveness.capability_gap.list_open_issues", return_value=[]), \
                patch("consumer.liveness.capability_gap.file_capability_gap", return_value=5) as filed:
            outcome = liveness.scan([REPO], now=10 * 3600.0)
        self.assertIn("reported in #5", outcome)
        body = filed.call_args.args[1]
        self.assertIn("claim (lease) held", body)
        self.assertIn(f"{REPO} (its `ready` issues)", body)

    def test_the_real_readers_return_could_not_read(self):
        with patch("consumer.liveness.subprocess.run", return_value=failed()), \
                patch("consumer.liveness.env_for", return_value={}):
            self.assertIs(liveness._list(REPO, "ready"), COULD_NOT_READ)
            self.assertIs(liveness._list_prs(REPO), COULD_NOT_READ)
            self.assertEqual(liveness._list_items(REPO, "waiting"), [])
        with patch("consumer.liveness.subprocess.run", return_value=ok("[]")), \
                patch("consumer.liveness.env_for", return_value={}):
            self.assertEqual(liveness._list(REPO, "ready"), [])


class OwnerCommentOnAnUnreadablePrTest(unittest.TestCase):
    def test_the_comment_is_redelivered_not_skipped(self):
        with patch("consumer.poll.fetch_pr", return_value=None), \
                patch("consumer.poll.dispatch_pr") as dispatch_pr:
            with self.assertRaises(pool.RecordUnread):
                poll.owner_reply(Item(REPO, 5, "pr"), {"body": "x"}, {"labels": {"needs-human"}})
        dispatch_pr.assert_not_called()

    def test_the_deferral_is_not_swallowed_by_the_owner_reply_handler(self):
        payload = {"action": "created", "repository": {"full_name": REPO, "default_branch": "main"},
                   "issue": {"number": 5, "title": "t", "body": "b", "labels": [{"name": "needs-human"}],
                             "pull_request": {}},
                   "comment": {"body": "do it", "user": {"login": "owner", "type": "User"},
                               "author_association": "OWNER"}}
        secret, body, attributes = signed(payload, "issue_comment")
        with patch("consumer.poll.load_enabled_repos", return_value={REPO}), \
                patch("consumer.poll._is_bot_actor", return_value=False), \
                patch("consumer.poll.fetch_pr", return_value=None), \
                patch("consumer.decide.current_labels", return_value={"needs-human"}):
            with self.assertRaises(pool.RecordUnread):
                poll.handle_issue_comment_message(secret, body, attributes)


class CollectTrailersTrustTest(unittest.TestCase):
    """collect_trailers keeps fetch_owner_comments' trust filter: only an owner's comment, never the fleet's own or a
    stranger's, supplies a trailer."""

    @staticmethod
    def comment(body, login, assoc):
        return {"body": body, "author": {"login": login}, "authorAssociation": assoc, "createdAt": "2031-01-01T00:00:00Z"}

    def test_only_owner_comments_supply_trailers(self):
        comments = [self.comment("Infra-Destroy: owner reason", "owner", "OWNER"),
                    self.comment("Infra-Destroy: stranger", "stranger", "NONE"),
                    self.comment("Breaking-Change-Approved: bot", "fleet-bot", "OWNER")]
        with patch("consumer.approval_trailers.fetch_raw_comments", return_value=comments), \
                patch("consumer.approval_trailers.fleet_bot_login", return_value="fleet-bot"):
            self.assertEqual(approval_trailers.collect_trailers(REPO, [5]), [("Infra-Destroy", "owner reason")])

    def test_same_filter_as_fetch_owner_comments(self):
        comments = [self.comment("Infra-Destroy: owner reason", "owner", "OWNER"),
                    self.comment("Infra-Destroy: stranger", "stranger", "NONE")]
        with patch("consumer.owner_comments.fetch_raw_comments", return_value=comments), \
                patch("consumer.owner_comments.fleet_bot_login", return_value="fleet-bot"), \
                patch("consumer.approval_trailers.fetch_raw_comments", return_value=comments), \
                patch("consumer.approval_trailers.fleet_bot_login", return_value="fleet-bot"):
            kept = owner_comments.fetch_owner_comments(REPO, 5)
            self.assertEqual(approval_trailers.extract_trailers(kept), approval_trailers.collect_trailers(REPO, [5]))

    def test_one_unreadable_number_makes_the_whole_read_unreadable(self):
        good = [self.comment("Infra-Destroy: r", "owner", "OWNER")]
        with patch("consumer.approval_trailers.fetch_raw_comments", side_effect=[good, None]), \
                patch("consumer.approval_trailers.fleet_bot_login", return_value="fleet-bot"):
            self.assertIs(approval_trailers.collect_trailers(REPO, [5, 3]), COULD_NOT_READ)

    def test_the_implementer_defers_rather_than_commit_without_the_owners_approval(self):
        from pathlib import Path

        from consumer import implement

        def run(args, **kwargs):
            return MagicMock(returncode=0, stdout="M a.py\n" if args[:2] == ["git", "status"] else "", stderr="")

        with patch("consumer.implement.collect_trailers", return_value=COULD_NOT_READ), \
                patch("consumer.implement._run", side_effect=run), patch("consumer.implement.untrack_dispatch_status"):
            with self.assertRaises(pool.RecordUnread):
                implement._commit_push_and_open_pr(Path("/w"), "b", REPO, 5, "t", "main", "body", "", None, "", "", {})


if __name__ == "__main__":
    unittest.main()


class PrWorkingDeferralTest(unittest.TestCase):
    """A deferral inside _pr_working() (a read that failed, a drain) leaves the event for redelivery: the PR gets back
    the state it had, rather than sitting in WORKING with nothing working on it."""

    def test_a_deferral_puts_back_the_prior_state(self):
        from consumer import pool, poll

        with patch.object(poll._decide_module, "current_labels", return_value={"fleet-waiting"}), \
                patch("consumer.poll.PR_STATE_LABELS", {"fleet-waiting", "fleet-working"}), \
                patch("consumer.poll._enter_working"), \
                patch("consumer.poll.transition") as transition:
            with self.assertRaises(pool.RecordUnread):
                with poll._pr_working("o/r", 7):
                    pool.defer("o/r#7: a read failed", pool.RecordUnread)
        pool.clear_deferred()
        self.assertEqual([c.args[1] for c in transition.call_args_list], ["fleet-waiting"])
