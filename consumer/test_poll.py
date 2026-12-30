import hashlib
import hmac
import json
import unittest
import uuid
from consumer._testing import no_decider
from consumer.transition import Item
from unittest.mock import ANY, MagicMock, patch
from consumer import loop_breaker
from consumer import poll as poll_module

from consumer.decide import (
    ACTION_FIX,
    ACTION_REBASE,
    Decision,
)
from consumer.poll import (
    dispatch_pr,
    dispatch_issue,
    dispatch_issue_triage,
    handle_check_suite_message,
    handle_issue_message,
    handle_message,
    handle_workflow_run_message,
    route_message,
    touch_heartbeat,
)


# A write to `ready` reads the labels first (a no-op write dispatches nothing), and the pre-claim
# re-triage reads them and spends the budget: none of that reaches gh or the record in these tests.
_LABEL_PATCHES = [patch("consumer.transition._labels_of", return_value=set()),
                  patch("consumer.poll.current_issue_labels", return_value={"ready"}),
                  patch("consumer.budget.allow", return_value=True)]


def _start_label_patches():
    for p in _LABEL_PATCHES:
        p.start()
        globals().setdefault("_started", []).append(p)


def _stop_label_patches():
    for p in globals().pop("_started", []):
        p.stop()


SECRET = "test-secret"


def sign(body: str) -> str:
    return "sha256=" + hmac.new(SECRET.encode(), body.encode(), hashlib.sha256).hexdigest()


def attrs(event_type="pull_request", signature=None, delivery="d1"):
    a = {
        "x-github-event": {"StringValue": event_type},
        "x-github-delivery": {"StringValue": delivery},
    }
    if signature is not None:
        a["x-hub-signature-256"] = {"StringValue": signature}
    return a


PR_OPENED_BODY = json.dumps(
    {
        "action": "opened",
        "repository": {"full_name": "owner/repo"},
        "pull_request": {"number": 7, "head": {"sha": "abc123"}, "title": "a test PR"},
    }
)


# A merge's post-merge step reads the PR's last verdict and whether its issue waits on it: neither is read here.
_merge_patches = [patch("consumer.closure.unverified_at_merge", return_value=""),
                  patch("consumer.waiting.awaits_merge", return_value=False)]


def setUpModule():
    loop_breaker.reset()
    for p in _merge_patches:
        p.start()
    _start_label_patches()


def tearDownModule():
    for p in _merge_patches:
        p.stop()
    _stop_label_patches()


def readable_diff(case):
    """The PR's diff reads, and differs on every read, so no verdict stored by another test is reused."""
    p = patch("consumer.poll.pr_diff_fingerprint", side_effect=lambda *_: uuid.uuid4().hex)
    p.start()
    case.addCleanup(p.stop)


class HandleMessageTest(unittest.TestCase):
    def setUp(self):
        readable_diff(self)
        # The loop breaker keeps process-global dispatch counts; every test here dispatches the same head.
        loop_breaker.reset()

    @patch("consumer.poll.decide")
    @patch("consumer.poll.prosecute_pr")
    def test_bad_signature_never_calls_prosecute(self, mock_prosecute, mock_decide):
        result = handle_message(SECRET, PR_OPENED_BODY, attrs(signature="sha256=wrong"))
        self.assertIsNone(result)
        mock_prosecute.assert_not_called()
        mock_decide.assert_not_called()

    @patch("consumer.poll.decide")
    @patch("consumer.poll.prosecute_pr")
    def test_missing_signature_never_calls_prosecute(self, mock_prosecute, mock_decide):
        result = handle_message(SECRET, PR_OPENED_BODY, attrs(signature=None))
        self.assertIsNone(result)
        mock_prosecute.assert_not_called()
        mock_decide.assert_not_called()

    @patch("consumer.poll.decide")
    @patch("consumer.poll.prosecute_pr")
    def test_non_pull_request_event_is_ignored(self, mock_prosecute, mock_decide):
        sig = sign(PR_OPENED_BODY)
        result = handle_message(SECRET, PR_OPENED_BODY, attrs(event_type="issues", signature=sig))
        self.assertIsNone(result)
        mock_prosecute.assert_not_called()
        mock_decide.assert_not_called()

    @patch("consumer.poll.decide")
    @patch("consumer.poll.prosecute_pr")
    def test_unhandled_action_is_ignored(self, mock_prosecute, mock_decide):
        body = json.dumps({"action": "closed", "repository": {}, "pull_request": {}})
        result = handle_message(SECRET, body, attrs(signature=sign(body)))
        self.assertIsNone(result)
        mock_prosecute.assert_not_called()
        mock_decide.assert_not_called()

    @patch("consumer.poll.decide")
    @patch("consumer.poll.prosecute_pr")
    def test_malformed_json_does_not_raise(self, mock_prosecute, mock_decide):
        body = "not json at all"
        result = handle_message(SECRET, body, attrs(signature=sign(body)))
        self.assertIsNone(result)
        mock_prosecute.assert_not_called()
        mock_decide.assert_not_called()

    @patch("consumer.poll.decide")
    @patch("consumer.poll.prosecute_pr")
    def test_missing_head_sha_is_not_dispatched(self, mock_prosecute, mock_decide):
        body = json.dumps(
            {
                "action": "opened",
                "repository": {"full_name": "owner/repo"},
                "pull_request": {"number": 7, "head": {}, "title": "x"},
            }
        )
        result = handle_message(SECRET, body, attrs(signature=sign(body)))
        self.assertIsNone(result)
        mock_prosecute.assert_not_called()
        mock_decide.assert_not_called()

    @patch("consumer.poll.decide")
    @patch("consumer.poll.prosecute_pr")
    def test_missing_title_is_not_dispatched(self, mock_prosecute, mock_decide):
        # A missing claim to scope the prosecution against is exactly as fatal as a
        # missing head sha -- an unscoped brief is the actual gap.
        body = json.dumps(
            {
                "action": "opened",
                "repository": {"full_name": "owner/repo"},
                "pull_request": {"number": 7, "head": {"sha": "abc123"}},
            }
        )
        result = handle_message(SECRET, body, attrs(signature=sign(body)))
        self.assertIsNone(result)
        mock_prosecute.assert_not_called()
        mock_decide.assert_not_called()

    @patch("consumer.poll.load_enabled_repos")
    @patch("consumer.poll.decide")
    @patch("consumer.poll.prosecute_pr")
    def test_valid_opened_event_dispatches_with_correct_args(self, mock_prosecute, mock_decide, mock_enabled):
        mock_enabled.return_value = frozenset({"owner/repo"})
        mock_prosecute.return_value = "SURVIVES"
        result = handle_message(SECRET, PR_OPENED_BODY, attrs(signature=sign(PR_OPENED_BODY)))
        self.assertEqual(result, "SURVIVES")
        mock_prosecute.assert_called_once_with("owner/repo", 7, "abc123", "a test PR", ANY, result=ANY)

    @patch("consumer.poll.load_enabled_repos")
    @patch("consumer.poll.decide")
    @patch("consumer.poll.prosecute_pr")
    def test_synchronize_action_also_dispatches(self, mock_prosecute, mock_decide, mock_enabled):
        mock_enabled.return_value = frozenset({"owner/repo"})
        body = json.dumps(
            {
                "action": "synchronize",
                "repository": {"full_name": "owner/repo"},
                "pull_request": {"number": 7, "head": {"sha": "def456"}, "title": "a synchronize test"},
            }
        )
        mock_prosecute.return_value = "BROKEN"
        result = handle_message(SECRET, body, attrs(signature=sign(body)))
        self.assertEqual(result, "BROKEN")
        mock_prosecute.assert_called_once_with("owner/repo", 7, "def456", "a synchronize test", ANY, result=ANY)

    @patch("consumer.poll.load_enabled_repos")
    @patch("consumer.poll.decide")
    @patch("consumer.poll.prosecute_pr")
    def test_verdict_is_handed_to_decide_with_the_events_head_sha(self, mock_prosecute, mock_decide, mock_enabled):
        mock_enabled.return_value = frozenset({"owner/repo"})
        mock_prosecute.return_value = "SURVIVES"
        handle_message(SECRET, PR_OPENED_BODY, attrs(signature=sign(PR_OPENED_BODY)))
        mock_decide.assert_called_once_with("owner/repo", 7, "SURVIVES", "abc123", pr_title=ANY, pr_body=ANY)

    @patch("consumer.poll.load_enabled_repos")
    @patch("consumer.poll.decide")
    @patch("consumer.poll.prosecute_pr")
    def test_no_progress_verdict_is_still_handed_to_decide(self, mock_prosecute, mock_decide, mock_enabled):
        # None is a real, meaningful outcome (no-progress) -- decide() must see it too,
        # not just the cases where a token was actually reached.
        mock_enabled.return_value = frozenset({"owner/repo"})
        mock_prosecute.return_value = None
        handle_message(SECRET, PR_OPENED_BODY, attrs(signature=sign(PR_OPENED_BODY)))
        mock_decide.assert_called_once_with("owner/repo", 7, None, "abc123", pr_title=ANY, pr_body=ANY)

    @patch("consumer.poll.load_enabled_repos")
    @patch("consumer.poll.decide")
    @patch("consumer.poll.prosecute_pr")
    def test_repo_not_in_allowlist_is_refused(self, mock_prosecute, mock_decide, mock_enabled):
        # The actual gap this closes: without this check, any repo whose webhook happened
        # to point at the shared queue would get prosecuted and potentially auto-merged
        # with zero explicit enablement.
        mock_enabled.return_value = frozenset({"some-other/repo"})
        result = handle_message(SECRET, PR_OPENED_BODY, attrs(signature=sign(PR_OPENED_BODY)))
        self.assertIsNone(result)
        mock_prosecute.assert_not_called()
        mock_decide.assert_not_called()

    @patch("consumer.poll.load_enabled_repos")
    @patch("consumer.poll.decide")
    @patch("consumer.poll.prosecute_pr")
    def test_empty_allowlist_refuses_everything(self, mock_prosecute, mock_decide, mock_enabled):
        mock_enabled.return_value = frozenset()
        result = handle_message(SECRET, PR_OPENED_BODY, attrs(signature=sign(PR_OPENED_BODY)))
        self.assertIsNone(result)
        mock_prosecute.assert_not_called()


@no_decider
class ClosureTriggerTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.budget.latest_progress", return_value=None)
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.poll.verify_from_merged_pr", return_value=None)
        self.mock_verify = p.start()
        self.addCleanup(p.stop)

    def _body(self, pr_body="Refs #169"):
        return json.dumps(
            {
                "action": "opened",
                "repository": {"full_name": "owner/repo"},
                "pull_request": {
                    "number": 7,
                    "head": {"sha": "abc123"},
                    "title": "a test PR",
                    "body": pr_body,
                    "base": {"ref": "dev"},
                },
            }
        )

    def _merged_body(self, merger="owner-human", merger_type="User"):
        return json.dumps({
            "action": "closed",
            "repository": {"full_name": "owner/repo"},
            "pull_request": {"number": 7, "merged": True, "merged_by": {"login": merger, "type": merger_type},
                             "head": {"sha": "abc123", "ref": "h"}, "title": "a test PR",
                             "body": "Refs #169", "base": {"ref": "dev"}},
        })

    @patch("consumer.poll.check_merged_pr", return_value="x")
    @patch("consumer.poll.verify_from_merged_pr", return_value=None)
    @patch("consumer.poll.check_closure_from_merged_pr")
    @patch("consumer.poll.load_enabled_repos")
    def test_human_merge_webhook_runs_closure(self, mock_enabled, mock_closure, *_):
        mock_enabled.return_value = frozenset({"owner/repo"})
        body = self._merged_body()
        handle_message(SECRET, body, attrs(signature=sign(body)))
        mock_closure.assert_called_once_with("owner/repo", "Refs #169", "dev", "h", "", None)

    @patch("consumer.poll.check_merged_pr", return_value="x")
    @patch("consumer.poll.verify_from_merged_pr", return_value=None)
    @patch("consumer.poll.check_closure_from_merged_pr")
    @patch("consumer.poll.load_enabled_repos")
    @patch("consumer.poll.decide")
    @patch("consumer.poll.prosecute_pr")
    def test_fleet_merge_runs_closure_exactly_once(
        self, mock_prosecute, mock_decide, mock_enabled, mock_closure, *_
    ):
        mock_enabled.return_value = frozenset({"owner/repo"})
        mock_prosecute.return_value = "SURVIVES"
        mock_decide.return_value = Decision(merged=True, action=None, reason="SURVIVES: merged")
        poll_module._dispatch_pr("owner/repo", 7, "abc123", "h", "a test PR", "Refs #169", "dev")
        mock_closure.assert_not_called()  # the dispatch no longer closes
        body = self._merged_body(merger="biffo[bot]", merger_type="Bot")
        handle_message(SECRET, body, attrs(signature=sign(body)))
        mock_closure.assert_called_once_with("owner/repo", "Refs #169", "dev", "h", "", None)

    @patch("consumer.transition._write_issue")
    @patch("consumer.poll.check_closure_from_merged_pr")
    @patch("consumer.poll.load_enabled_repos")
    @patch("consumer.poll.decide")
    @patch("consumer.poll.prosecute_pr")
    def test_held_pr_never_triggers_closure_check(self, mock_prosecute, mock_decide, mock_enabled, mock_closure, _mock_state):
        # Any outcome other than a clean, successful merge -- blocked, held, no-progress,
        # a failed merge attempt -- must never run a closure check at all.
        mock_enabled.return_value = frozenset({"owner/repo"})
        mock_prosecute.return_value = "BROKEN"
        mock_decide.return_value = Decision(merged=False, action=ACTION_FIX, reason="BROKEN: fix under the PR's lease, not merged")

        body = self._body()
        handle_message(SECRET, body, attrs(signature=sign(body)))

        mock_closure.assert_not_called()

    @patch("consumer.poll.check_closure_from_merged_pr")
    @patch("consumer.poll.load_enabled_repos")
    @patch("consumer.poll.decide")
    @patch("consumer.poll.prosecute_pr")
    @patch("consumer.waiting.find_record", new=lambda item: (None, None))  # a loop-breaker trip parks this PR
    @patch("consumer.waiting.update_record", new=lambda item, **kw: True)
    def test_missing_base_ref_does_not_trigger_closure_check(self, mock_prosecute, mock_decide, mock_enabled, mock_closure):
        mock_enabled.return_value = frozenset({"owner/repo"})
        mock_prosecute.return_value = "SURVIVES"
        mock_decide.return_value = Decision(merged=True, action=None, reason="SURVIVES: merged")

        body = self._body()
        # No base.ref in this payload at all.
        body_no_base = json.dumps(
            {
                "action": "opened",
                "repository": {"full_name": "owner/repo"},
                "pull_request": {"number": 7, "head": {"sha": "abc123"}, "title": "a test PR", "body": "Refs #169"},
            }
        )
        handle_message(SECRET, body_no_base, attrs(signature=sign(body_no_base)))

        mock_closure.assert_not_called()


class AutoFixTriggerTest(unittest.TestCase):
    def setUp(self):
        readable_diff(self)
        for target in ("consumer.poll.budget.allow", "consumer.poll.transition"):
            p = patch(target, return_value=True)
            p.start()
            self.addCleanup(p.stop)

    def _body(self, action="opened", head_ref="agent/140"):
        return json.dumps(
            {
                "action": action,
                "repository": {"full_name": "owner/repo"},
                "pull_request": {
                    "number": 7,
                    "head": {"sha": "abc123", "ref": head_ref},
                    "title": "a test PR",
                    "body": "no refs here",
                    "base": {"ref": "main"},
                },
            }
        )

    @patch("consumer.poll.resolve_conflict")
    @patch("consumer.poll.fix_broken_pr")
    @patch("consumer.poll.load_enabled_repos")
    @patch("consumer.poll.decide")
    @patch("consumer.poll.prosecute_pr")
    def test_broken_verdict_with_head_ref_auto_dispatches_the_builder(
        self, mock_prosecute, mock_decide, mock_enabled, mock_fix, mock_rebase
    ):
        mock_enabled.return_value = frozenset({"owner/repo"})
        mock_prosecute.return_value = "BROKEN"
        mock_decide.return_value = Decision(merged=False, action=ACTION_FIX, reason="BROKEN: fix under the PR's lease, not merged")

        body = self._body()
        handle_message(SECRET, body, attrs(signature=sign(body)))

        mock_fix.assert_called_once_with(
            "owner/repo", 7, "agent/140", "a test PR", mock_decide.return_value.reason, result={})
        mock_rebase.assert_not_called()

    @patch("consumer.poll.resolve_conflict")
    @patch("consumer.poll.fix_broken_pr")
    @patch("consumer.poll.load_enabled_repos")
    @patch("consumer.poll.decide")
    @patch("consumer.poll.prosecute_pr")
    def test_checks_failed_also_auto_dispatches_the_builder(
        self, mock_prosecute, mock_decide, mock_enabled, mock_fix, mock_rebase
    ):
        # A genuinely failed required check is exactly a "cannot currently pass"
        # state, the same class that already triggers a builder -- must not be a
        # second, separately-gated condition. the builder is briefed with decide()'s own text.
        mock_enabled.return_value = frozenset({"owner/repo"})
        mock_prosecute.return_value = "SURVIVES"
        mock_decide.return_value = Decision(
            merged=False, action=ACTION_FIX, reason="SURVIVES: merge failed (required check(s) failed: ci)",
        )

        body = self._body()
        handle_message(SECRET, body, attrs(signature=sign(body)))

        mock_fix.assert_called_once_with(
            "owner/repo", 7, "agent/140", "a test PR", mock_decide.return_value.reason, result={})
        mock_rebase.assert_not_called()

    @patch("consumer.poll.resolve_conflict")
    @patch("consumer.poll.fix_broken_pr")
    @patch("consumer.poll.load_enabled_repos")
    @patch("consumer.poll.decide")
    @patch("consumer.poll.prosecute_pr")
    def test_a_non_prosecutor_block_reason_also_auto_dispatches_the_builder(
        self, mock_prosecute, mock_decide, mock_enabled, mock_fix, mock_rebase
    ):
        # The actual point of decide() returning a structured `.label` rather than a
        # verdict-shaped string: a SURVIVES verdict that still got given a non-verdict label for
        # some OTHER reason (a CodeQL alert today, some future check tomorrow) must
        # auto-dispatch the builder exactly like a prosecutor's own BROKEN/INERT verdict
        # does -- no new branch in poll.py needed for it.
        mock_enabled.return_value = frozenset({"owner/repo"})
        mock_prosecute.return_value = "SURVIVES"
        mock_decide.return_value = Decision(
            merged=False, action=ACTION_FIX,
            reason="SURVIVES: 4 open high/critical CodeQL alert(s): fix under the PR's lease, not merged",
        )

        body = self._body()
        handle_message(SECRET, body, attrs(signature=sign(body)))

        mock_fix.assert_called_once_with(
            "owner/repo", 7, "agent/140", "a test PR", mock_decide.return_value.reason, result={})
        mock_rebase.assert_not_called()

    @patch("consumer.poll.resolve_conflict")
    @patch("consumer.poll.fix_broken_pr")
    @patch("consumer.poll.load_enabled_repos")
    @patch("consumer.poll.decide")
    @patch("consumer.poll.prosecute_pr")
    def test_inert_verdict_also_auto_dispatches_the_builder(
        self, mock_prosecute, mock_decide, mock_enabled, mock_fix, mock_rebase
    ):
        mock_enabled.return_value = frozenset({"owner/repo"})
        mock_prosecute.return_value = "INERT"
        mock_decide.return_value = Decision(merged=False, action=ACTION_FIX, reason="INERT: fix under the PR's lease, not merged")

        body = self._body()
        handle_message(SECRET, body, attrs(signature=sign(body)))

        mock_fix.assert_called_once_with(
            "owner/repo", 7, "agent/140", "a test PR", mock_decide.return_value.reason, result={})

    @patch("consumer.poll.resolve_conflict")
    @patch("consumer.poll.fix_broken_pr")
    @patch("consumer.poll.load_enabled_repos")
    @patch("consumer.poll.decide")
    @patch("consumer.poll.prosecute_pr")
    def test_broken_verdict_without_head_ref_does_not_dispatch(
        self, mock_prosecute, mock_decide, mock_enabled, mock_fix, mock_rebase
    ):
        # Old payloads/tests never carried head.ref -- must fail safe (no dispatch), not
        # crash or dispatch with a None branch name.
        mock_enabled.return_value = frozenset({"owner/repo"})
        mock_prosecute.return_value = "BROKEN"
        mock_decide.return_value = Decision(merged=False, action=ACTION_FIX, reason="BROKEN: fix under the PR's lease, not merged")

        body = self._body(head_ref=None)
        handle_message(SECRET, body, attrs(signature=sign(body)))

        mock_fix.assert_not_called()

    @patch("consumer.poll.resolve_conflict")
    @patch("consumer.poll.fix_broken_pr")
    @patch("consumer.poll.load_enabled_repos")
    @patch("consumer.poll.decide")
    @patch("consumer.poll.prosecute_pr")
    def test_survives_verdict_never_dispatches_the_builder(
        self, mock_prosecute, mock_decide, mock_enabled, mock_fix, mock_rebase
    ):
        mock_enabled.return_value = frozenset({"owner/repo"})
        mock_prosecute.return_value = "SURVIVES"
        mock_decide.return_value = Decision(merged=True, action=None, reason="SURVIVES: merged")

        body = self._body()
        handle_message(SECRET, body, attrs(signature=sign(body)))

        mock_fix.assert_not_called()


class AutoRebaseTriggerTest(unittest.TestCase):
    def setUp(self):
        readable_diff(self)
        for target in ("consumer.poll.budget.allow", "consumer.poll.transition"):
            p = patch(target, return_value=True)
            p.start()
            self.addCleanup(p.stop)

    def _body(self, head_ref="agent/2273"):
        return json.dumps(
            {
                "action": "opened",
                "repository": {"full_name": "owner/repo"},
                "pull_request": {
                    "number": 7,
                    "head": {"sha": "abc123", "ref": head_ref},
                    "title": "a test PR",
                    "body": "no refs here",
                    "base": {"ref": "main"},
                },
            }
        )

    @patch("consumer.poll.resolve_conflict")
    @patch("consumer.poll.fix_broken_pr")
    @patch("consumer.poll.load_enabled_repos")
    @patch("consumer.poll.decide")
    @patch("consumer.poll.prosecute_pr")
    def test_blocked_conflict_outcome_auto_dispatches_the_rebaser(
        self, mock_prosecute, mock_decide, mock_enabled, mock_fix, mock_rebase
    ):
        mock_enabled.return_value = frozenset({"owner/repo"})
        mock_prosecute.return_value = "SURVIVES"
        mock_decide.return_value = Decision(
            merged=False, action=ACTION_REBASE,
            reason="SURVIVES: merge failed (real git merge conflicts -- needs a rebase or merge from the base branch): rebase under the PR's lease, not merged",
        )

        body = self._body()
        handle_message(SECRET, body, attrs(signature=sign(body)))

        mock_rebase.assert_called_once_with("owner/repo", 7, "agent/2273", "main", "a test PR")
        mock_fix.assert_not_called()

    @patch("consumer.poll.resolve_conflict")
    @patch("consumer.poll.fix_broken_pr")
    @patch("consumer.poll.load_enabled_repos")
    @patch("consumer.poll.decide")
    @patch("consumer.poll.prosecute_pr")
    def test_blocked_behind_outcome_does_not_dispatch_the_rebaser(
        self, mock_prosecute, mock_decide, mock_enabled, mock_fix, mock_rebase
    ):
        # A different blocked-* outcome must not be mistaken for a conflict.
        mock_enabled.return_value = frozenset({"owner/repo"})
        mock_prosecute.return_value = "SURVIVES"
        mock_decide.return_value = Decision(
            merged=False, action=None, reason="SURVIVES: was behind base, updated from it -- a fresh check will follow",
        )

        body = self._body()
        handle_message(SECRET, body, attrs(signature=sign(body)))

        mock_rebase.assert_not_called()

    @patch("consumer.poll.resolve_conflict")
    @patch("consumer.poll.fix_broken_pr")
    @patch("consumer.poll.load_enabled_repos")
    @patch("consumer.poll.decide")
    @patch("consumer.poll.prosecute_pr")
    def test_conflict_outcome_without_head_ref_does_not_dispatch(
        self, mock_prosecute, mock_decide, mock_enabled, mock_fix, mock_rebase
    ):
        mock_enabled.return_value = frozenset({"owner/repo"})
        mock_prosecute.return_value = "SURVIVES"
        mock_decide.return_value = Decision(
            merged=False, action=ACTION_REBASE,
            reason="SURVIVES: merge failed (real git merge conflicts -- needs a rebase or merge from the base branch): rebase under the PR's lease, not merged",
        )

        body = self._body(head_ref=None)
        handle_message(SECRET, body, attrs(signature=sign(body)))

        mock_rebase.assert_not_called()


class DispatchIssueTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.closure_gaps.fetch_raw_comments", return_value=[])
        p.start()
        self.addCleanup(p.stop)

    @patch("consumer.triage.check_ready_for_triage", new=lambda *a, **k: "READY: labelled ready")
    @patch("consumer.poll.implement_issue")
    @patch("consumer.poll.claim_ready_issue")
    @patch("consumer.budget.triaged_ready", new=lambda *a, **k: False)  # the triage record is read: not triaged
    def test_claim_failure_never_dispatches_the_implementer(self, mock_claim, mock_implement):
        # The single-concurrency guard: a second trigger for an issue already in
        # progress (or a repo with something else in progress) must not double-dispatch.
        mock_claim.return_value = False
        outcome = dispatch_issue("owner/repo", 5, "title", "body", "main")
        mock_implement.assert_not_called()
        self.assertEqual(outcome, "not claimed")

    @patch("consumer.triage.check_ready_for_triage", new=lambda *a, **k: "READY: labelled ready")
    @patch("consumer.poll.claim_next_ready")
    @patch("consumer.poll.implement_issue")
    @patch("consumer.poll.claim_ready_issue")
    @patch("consumer.budget.triaged_ready", new=lambda *a, **k: False)  # the triage record is read: not triaged
    def test_successful_claim_dispatches_the_implementer(self, mock_claim, mock_implement, mock_next):
        mock_claim.return_value = True
        mock_implement.return_value = "DONE: opened https://github.com/owner/repo/pull/9"
        outcome = dispatch_issue("owner/repo", 5, "title", "body", "main")
        mock_implement.assert_called_once_with("owner/repo", 5, "title", "body", "main")
        self.assertEqual(outcome, "DONE: opened https://github.com/owner/repo/pull/9")
        mock_next.assert_called_once_with("owner/repo", exclude={5})


LIVE_ONLY_BODY = "## Done when\n- [ ] the verifier runs the E2E live on dev and posts the output\n"
MIXED_BODY = LIVE_ONLY_BODY + "- [ ] unit tests cover the new parser\n"


@no_decider
class DispatchIssueLiveOnlyGuardTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.closure_gaps.fetch_raw_comments", return_value=[])
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.waiting.find_record", return_value=(None, None))  # a readable item with no record
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.waiting.update_record", return_value=True)  # ... whose record can be written
        p.start()
        self.addCleanup(p.stop)

    @patch("consumer.poll.claim_next_ready")
    @patch("consumer.poll.implement_issue")
    @patch("consumer.poll.claim_ready_issue", return_value=True)
    def test_ready_live_only_issue_goes_to_verifier_not_implementer(self, _claim, mock_implement, _next):
        with patch("consumer.verify.verify_live_issue", return_value="VERIFY: verified") as verify:
            outcome = dispatch_issue("o/r", 126, "t", LIVE_ONLY_BODY, "main")
        verify.assert_called_once()
        mock_implement.assert_not_called()
        self.assertEqual(outcome, "VERIFY: verified")

    @patch("consumer.transition._write_issue", return_value=True)
    @patch("consumer.poll.claim_next_ready")
    @patch("consumer.poll.implement_issue")
    @patch("consumer.poll.claim_ready_issue", return_value=True)
    def test_verifier_failure_never_falls_back_to_implementer(self, _claim, mock_implement, _next, state):
        with patch("consumer.verify.verify_live_issue", return_value="NONE: no record"):
            dispatch_issue("o/r", 126, "t", LIVE_ONLY_BODY, "main")
        mock_implement.assert_not_called()
        # needs-human with the verifier's failure; never the implementer.
        state.assert_called_once_with(Item("o/r", 126), "needs-human")

    @patch("consumer.poll.claim_next_ready")
    @patch("consumer.poll.implement_issue", return_value="DONE")
    @patch("consumer.poll.claim_ready_issue", return_value=True)
    def test_mixed_issue_still_goes_to_implementer(self, _claim, mock_implement, _next):
        with patch("consumer.verify.verify_live_issue") as verify, \
             patch("consumer.triage.check_ready_for_triage", return_value="READY: x"):
            dispatch_issue("o/r", 5, "t", MIXED_BODY, "main")
        verify.assert_not_called()
        mock_implement.assert_called_once()


def _ready(n, created, labels=()):
    return {"number": n, "title": f"t{n}", "body": "b", "createdAt": created, "labels": [{"name": l} for l in labels]}


class ClaimNextReadyTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.closure_gaps.fetch_raw_comments", return_value=[])
        p.start()
        self.addCleanup(p.stop)

    @patch("consumer.poll.repo_at_capacity", return_value=False)
    @patch("consumer.poll._default_branch", return_value="main")
    @patch("consumer.poll._ready_issues_oldest_first")
    @patch("consumer.poll.dispatch_issue", return_value="DONE: x")
    def test_skips_ready_issue_carrying_epic(self, mock_dispatch, mock_list, _branch, _cap):
        mock_list.side_effect = [[_ready(3, "2031-01-01", ["ready", "epic"]), _ready(7, "2031-01-02", ["ready"])], []]
        from consumer.poll import claim_next_ready
        claim_next_ready("o/r")
        mock_dispatch.assert_called_once()
        self.assertEqual(mock_dispatch.call_args.args[:2], ("o/r", 7))

    @patch("consumer.poll.repo_at_capacity", return_value=False)
    @patch("consumer.poll._default_branch", return_value="main")
    @patch("consumer.poll._ready_issues_oldest_first")
    @patch("consumer.poll.dispatch_issue")
    def test_dispatches_oldest_ready_issue(self, mock_dispatch, mock_list, _branch, _cap):
        mock_list.side_effect = [[_ready(3, "2031-01-01"), _ready(7, "2031-01-02")], []]
        mock_dispatch.return_value = "DONE: x"
        from consumer.poll import claim_next_ready
        claim_next_ready("o/r")
        self.assertEqual(mock_dispatch.call_args.args[:2], ("o/r", 3))
        self.assertIs(mock_dispatch.call_args.kwargs["handoff"], False)

    @patch("consumer.poll._ready_issues_oldest_first", return_value=[])
    @patch("consumer.poll.dispatch_issue")
    def test_dispatches_nothing_when_none_waiting(self, mock_dispatch, _list):
        from consumer.poll import claim_next_ready
        self.assertIsNone(claim_next_ready("o/r"))
        mock_dispatch.assert_not_called()

    @patch("consumer.poll.repo_at_capacity", side_effect=[False, True])
    @patch("consumer.poll._default_branch", return_value="main")
    @patch("consumer.poll._ready_issues_oldest_first")
    @patch("consumer.poll.dispatch_issue", return_value="not claimed")
    def test_lost_claim_at_cap_stops_without_double_dispatch(self, mock_dispatch, mock_list, _branch, _cap):
        mock_list.return_value = [_ready(3, "2031-01-01"), _ready(7, "2031-01-02")]
        from consumer.poll import claim_next_ready
        claim_next_ready("o/r")
        mock_dispatch.assert_called_once()

    @patch("consumer.poll.repo_at_capacity", side_effect=[False, False, False, False])
    @patch("consumer.poll._default_branch", return_value="main")
    @patch("consumer.poll._ready_issues_oldest_first")
    @patch("consumer.poll.dispatch_issue", side_effect=["not claimed", "DONE: x"])
    def test_lost_race_below_cap_tries_next_issue(self, mock_dispatch, mock_list, _branch, _cap):
        mock_list.side_effect = [[_ready(3, "2031-01-01"), _ready(7, "2031-01-02")], []]
        from consumer.poll import claim_next_ready
        claim_next_ready("o/r")
        self.assertEqual(mock_dispatch.call_count, 2)

    @patch("consumer.triage.check_ready_for_triage", new=lambda *a, **k: "READY: labelled ready")
    @patch("consumer.poll.implement_issue", return_value="DONE: x")
    @patch("consumer.poll.claim_ready_issue", return_value=True)
    @patch("consumer.poll.claim_next_ready")
    @patch("consumer.budget.triaged_ready", new=lambda *a, **k: False)  # the triage record is read: not triaged
    def test_handoff_runs_even_if_implement_raises(self, mock_next, _claim, mock_impl):
        mock_impl.side_effect = RuntimeError("boom")
        with self.assertRaises(RuntimeError):
            dispatch_issue("o/r", 5, "t", "b", "main")
        mock_next.assert_called_once_with("o/r", exclude={5})


class DispatchIssueTriageTest(unittest.TestCase):
    @patch("consumer.poll.check_ready_for_triage")
    @patch("consumer.poll.check_issue_closure")
    def test_legacy_label_on_open_becomes_a_recorded_wait_and_defers_triage(self, mock_secretly_done, mock_triage):
        with patch("consumer.waiting.wait_on", return_value=True) as wait, \
                patch("consumer.waiting.retire_labels", return_value=True) as retire:
            outcome = dispatch_issue_triage("owner/repo", 5, "title", "body", "main", labels=["depends-on:#1"])
        wait.assert_called_once()
        self.assertEqual(wait.call_args.args[0], Item("owner/repo", 5))
        self.assertEqual(wait.call_args.args[1], [("owner/repo", 1)])
        retire.assert_called_once()
        mock_secretly_done.assert_not_called()
        mock_triage.assert_not_called()
        self.assertTrue(outcome.startswith("DEFERRED"))

    @patch("consumer.poll.check_ready_for_triage")
    @patch("consumer.poll.check_issue_closure")
    def test_issue_opened_already_waiting_defers_triage(self, mock_secretly_done, mock_triage):
        with patch("consumer.poll.current_issue_labels", return_value={"waiting"}):
            outcome = dispatch_issue_triage("owner/repo", 5, "title", "body", "main", labels=[])
        mock_secretly_done.assert_not_called()
        mock_triage.assert_not_called()
        self.assertTrue(outcome.startswith("DEFERRED"))

    @patch("consumer.poll.check_ready_for_triage")
    @patch("consumer.poll.check_issue_closure")
    def test_not_secretly_done_falls_through_to_triage(self, mock_secretly_done, mock_triage):
        mock_secretly_done.return_value = "NONE: left untouched"
        mock_triage.return_value = "READY: labelled ready"
        outcome = dispatch_issue_triage("owner/repo", 5, "title", "body", "main")
        mock_secretly_done.assert_called_once_with("owner/repo", 5, "title", "body", "main", quiet=True)
        mock_triage.assert_called_once_with("owner/repo", 5, "title", "body", "main")
        self.assertEqual(outcome, "READY: labelled ready")

    @patch("consumer.poll.check_ready_for_triage")
    @patch("consumer.poll.check_issue_closure")
    def test_secretly_done_short_circuits_triage_entirely(self, mock_secretly_done, mock_triage):
        # The owner's own framing: "if this looks done, it should just hand off to a
        # closer, and if they independently verify, it gets closed -- no humans." Triage's own NOT_READY parked it at needs-human,
        # which a closure check then skips from ever being re-checked.
        mock_secretly_done.return_value = "CLOSE: closed, labelled closed-by-fleet"
        outcome = dispatch_issue_triage("owner/repo", 5, "title", "body", "main")
        mock_triage.assert_not_called()
        self.assertEqual(outcome, "CLOSE: closed, labelled closed-by-fleet")

    @patch("consumer.poll.check_ready_for_triage")
    @patch("consumer.poll.check_issue_closure")
    def test_close_token_with_failed_gh_call_still_short_circuits(self, mock_secretly_done, mock_triage):
        # A CLOSE verdict was already reached and commented -- triage must never also run
        # and post a contradicting NOT_READY/READY comment on top of it, even if the
        # actual `gh issue close` call itself failed.
        mock_secretly_done.return_value = "CLOSE: verdict reached but gh issue close FAILED, left open"
        outcome = dispatch_issue_triage("owner/repo", 5, "title", "body", "main")
        mock_triage.assert_not_called()
        self.assertIn("FAILED", outcome)


class HandleIssueMessageTest(unittest.TestCase):
    def _body(self, action="labeled", label_name="ready", body="issue body text"):
        return json.dumps(
            {
                "action": action,
                "label": {"name": label_name},
                "repository": {"full_name": "owner/repo", "default_branch": "dev"},
                "issue": {"number": 42, "title": "a test issue", "body": body},
            }
        )

    @patch("consumer.poll.dispatch_issue")
    @patch("consumer.poll.load_enabled_repos")
    def test_ready_label_dispatches(self, mock_enabled, mock_dispatch):
        mock_enabled.return_value = frozenset({"owner/repo"})
        body = self._body()
        handle_issue_message(SECRET, body, attrs(event_type="issues", signature=sign(body)))
        mock_dispatch.assert_called_once_with("owner/repo", 42, "a test issue", "issue body text", "dev", context="delivery d1")

    @patch("consumer.poll.dispatch_issue")
    @patch("consumer.poll.load_enabled_repos")
    def test_non_ready_label_is_ignored(self, mock_enabled, mock_dispatch):
        mock_enabled.return_value = frozenset({"owner/repo"})
        body = self._body(label_name="needs-human")
        handle_issue_message(SECRET, body, attrs(event_type="issues", signature=sign(body)))
        mock_dispatch.assert_not_called()

    @patch("consumer.poll.dispatch_issue_triage")
    @patch("consumer.poll.load_enabled_repos")
    def test_opened_action_dispatches_triage_not_the_implementer(self, mock_enabled, mock_triage_dispatch):
        mock_enabled.return_value = frozenset({"owner/repo"})
        body = json.dumps(
            {
                "action": "opened",
                "repository": {"full_name": "owner/repo", "default_branch": "dev"},
                "issue": {"number": 42, "title": "a test issue", "body": "issue body text",
                          "user": {"login": "example-owner", "type": "User"}},
            }
        )
        with patch("consumer.poll.is_repo_maintainer", return_value=True):
            handle_issue_message(SECRET, body, attrs(event_type="issues", signature=sign(body)))
        mock_triage_dispatch.assert_called_once_with(
            "owner/repo", 42, "a test issue", "issue body text", "dev", context="delivery d1", labels=[]
        )

    @patch("consumer.poll.dispatch_issue")
    @patch("consumer.poll.load_enabled_repos")
    def test_epic_approved_label_triggers_nothing(self, mock_enabled, mock_issue_dispatch):
        # Plan approval is a bare affirmation comment now (ADR-0020 path 7); the label is retired.
        mock_enabled.return_value = frozenset({"owner/repo"})
        body = self._body(label_name="epic-approved")
        self.assertIsNone(handle_issue_message(SECRET, body, attrs(event_type="issues", signature=sign(body))))
        mock_issue_dispatch.assert_not_called()

    def _closed(self, repo="owner/repo"):
        body = json.dumps({
            "action": "closed", "sender": {"login": "human", "type": "User"},
            "repository": {"full_name": repo, "default_branch": "dev"},
            "issue": {"number": 42, "title": "t", "body": "b", "labels": []},
        })
        return handle_issue_message(SECRET, body, attrs(event_type="issues", signature=sign(body)))

    @patch("consumer.poll.load_enabled_repos", return_value=frozenset({"owner/repo"}))
    def test_issue_closed_rechecks_its_waiters(self, _en):
        with patch("consumer.waiting.recheck_waiters", return_value=["owner/repo#9: released to ready"]) as recheck:
            self._closed()
        recheck.assert_called_once_with("owner/repo", 42)

    @patch("consumer.poll.load_enabled_repos", return_value=frozenset({"owner/repo"}))
    def test_issue_closed_in_a_repo_that_is_not_enabled_is_refused(self, _en):
        with patch("consumer.waiting.recheck_waiters") as recheck:
            self._closed(repo="other/repo")
        recheck.assert_not_called()

    @patch("consumer.poll.dispatch_issue")
    @patch("consumer.poll.load_enabled_repos")
    def test_unlabeled_action_is_ignored(self, mock_enabled, mock_dispatch):
        # The gap: an `unlabeled` event for a REMOVED ready label must
        # never be mistaken for one applying it.
        mock_enabled.return_value = frozenset({"owner/repo"})
        body = self._body(action="unlabeled")
        handle_issue_message(SECRET, body, attrs(event_type="issues", signature=sign(body)))
        mock_dispatch.assert_not_called()

    @patch("consumer.poll.dispatch_issue")
    def test_bad_signature_never_dispatches(self, mock_dispatch):
        body = self._body()
        handle_issue_message(SECRET, body, attrs(event_type="issues", signature="sha256=wrong"))
        mock_dispatch.assert_not_called()

    @patch("consumer.poll.dispatch_issue")
    @patch("consumer.poll.load_enabled_repos")
    def test_repo_not_in_allowlist_is_refused(self, mock_enabled, mock_dispatch):
        mock_enabled.return_value = frozenset({"some-other/repo"})
        body = self._body()
        handle_issue_message(SECRET, body, attrs(event_type="issues", signature=sign(body)))
        mock_dispatch.assert_not_called()

    @patch("consumer.poll.dispatch_issue")
    @patch("consumer.poll.load_enabled_repos")
    def test_missing_default_branch_refuses_to_act(self, mock_enabled, mock_dispatch):
        mock_enabled.return_value = frozenset({"owner/repo"})
        body = json.dumps(
            {
                "action": "labeled",
                "label": {"name": "ready"},
                "repository": {"full_name": "owner/repo"},  # no default_branch
                "issue": {"number": 42, "title": "a test issue", "body": ""},
            }
        )
        handle_issue_message(SECRET, body, attrs(event_type="issues", signature=sign(body)))
        mock_dispatch.assert_not_called()


class RouteMessageTest(unittest.TestCase):
    @patch("consumer.poll.handle_issue_message")
    @patch("consumer.poll.handle_message")
    def test_issues_event_routes_to_the_issue_handler(self, mock_pr_handler, mock_issue_handler):
        route_message(SECRET, "{}", attrs(event_type="issues"))
        mock_issue_handler.assert_called_once()
        mock_pr_handler.assert_not_called()

    @patch("consumer.poll.handle_issue_message")
    @patch("consumer.poll.handle_message")
    def test_pull_request_event_routes_to_the_pr_handler(self, mock_pr_handler, mock_issue_handler):
        route_message(SECRET, "{}", attrs(event_type="pull_request"))
        mock_pr_handler.assert_called_once()
        mock_issue_handler.assert_not_called()

    @patch("consumer.poll.handle_issue_message")
    @patch("consumer.poll.handle_message")
    def test_unknown_event_type_falls_back_to_the_pr_handler(self, mock_pr_handler, mock_issue_handler):
        # handle_message() itself already refuses anything that isn't pull_request --
        # this just confirms routing doesn't silently swallow an unrecognised type.
        route_message(SECRET, "{}", attrs(event_type="star"))
        mock_pr_handler.assert_called_once()
        mock_issue_handler.assert_not_called()


    @patch("consumer.poll.handle_check_suite_message")
    @patch("consumer.poll.handle_message")
    def test_check_suite_event_routes_to_the_check_suite_handler(self, mock_pr_handler, mock_cs_handler):
        route_message(SECRET, "{}", attrs(event_type="check_suite"))
        mock_cs_handler.assert_called_once()
        mock_pr_handler.assert_not_called()


def suite_body(action="completed", numbers=(7,), repo="owner/repo", head_sha="abc1234"):
    return json.dumps(
        {
            "action": action,
            "repository": {"full_name": repo},
            "check_suite": {"head_sha": head_sha, "pull_requests": [{"number": n} for n in numbers]},
        }
    )


class HandleCheckSuiteMessageTest(unittest.TestCase):
    """A completed check suite re-dispatches exactly the PRs `waiting` on event(check_suite, <its head sha>)."""

    def call(self, body, event_type="check_suite", signature="ok"):
        sig = sign(body) if signature == "ok" else signature
        return handle_check_suite_message(SECRET, body, attrs(event_type=event_type, signature=sig))

    def setUp(self):
        self.redispatch = patch("consumer.poll.redispatch_pr", return_value="SURVIVES").start()
        self.addCleanup(patch.stopall)
        patch("consumer.poll.load_enabled_repos", return_value={"owner/repo"}).start()
        patch("consumer.poll.find_merged_pr_by_sha", return_value=None).start()
        patch("consumer.waiting.find_record", return_value=(1, {"events": [("check_suite", "abc1234")]})).start()
        patch("consumer.waiting._clear").start()
        self.state = patch("consumer.waiting.transition").start()
        self.waiting_prs = patch("consumer.waiting._open_prs_at_head",
                                 return_value=[(7, [("check_suite", "abc1234")])]).start()

    def test_bad_signature_is_discarded(self):
        self.assertIsNone(self.call(suite_body(), signature="sha256=wrong"))
        self.redispatch.assert_not_called()

    def test_wrong_event_is_ignored(self):
        self.assertIsNone(self.call(suite_body(), event_type="pull_request"))
        self.redispatch.assert_not_called()

    def test_wrong_action_is_ignored(self):
        self.assertIsNone(self.call(suite_body(action="requested")))
        self.redispatch.assert_not_called()

    def test_repo_not_enabled_is_refused(self):
        with patch("consumer.poll.load_enabled_repos", return_value={"other/repo"}):
            self.assertIsNone(self.call(suite_body()))
        self.redispatch.assert_not_called()

    def test_a_pr_waiting_on_the_suites_head_sha_is_redispatched(self):
        result = self.call(suite_body(head_sha="abc1234"))
        self.assertEqual(len(result), 1)
        self.assertIn("owner/repo#7", result[0])
        self.redispatch.assert_called_once_with("owner/repo", 7, "delivery d1")
        self.state.assert_called_once_with(Item("owner/repo", 7, "pr"), None)  # no longer waiting

    def test_a_payload_for_a_different_sha_does_not_redispatch(self):
        self.assertEqual(self.call(suite_body(head_sha="def5678")), [])
        self.redispatch.assert_not_called()

    def test_only_the_prs_waiting_on_that_sha_are_redispatched(self):
        self.waiting_prs.return_value = [(1, [("check_suite", "abc1234")]), (2, [("check_suite", "def5678")]),
                                         (3, [])]
        self.call(suite_body(numbers=(1, 2, 3)))
        self.assertEqual([c.args[1] for c in self.redispatch.call_args_list], [1])

    def test_a_pr_waiting_on_another_item_is_not_released_by_a_check_suite(self):
        self.waiting_prs.return_value = [(4, [])]
        self.assertEqual(self.call(suite_body()), [])
        self.redispatch.assert_not_called()


class HandleWorkflowRunMessageTest(unittest.TestCase):
    def _body(self, action="completed", conclusion="failure", name="Deploy", branch="main"):
        return json.dumps(
            {
                "action": action,
                "repository": {"full_name": "owner/repo", "default_branch": "dev"},
                "workflow_run": {
                    "name": name, "head_branch": branch, "conclusion": conclusion,
                    "html_url": "https://github.com/owner/repo/actions/runs/99", "id": 99,
                },
            }
        )

    def _call(self, body, event_type="workflow_run"):
        return handle_workflow_run_message(SECRET, body, attrs(event_type=event_type, signature=sign(body)))

    @patch("consumer.poll.watch_deploy_failure")
    @patch("consumer.poll.load_enabled_repos")
    def test_happy_path_dispatches(self, mock_enabled, mock_watch):
        mock_enabled.return_value = frozenset({"owner/repo"})
        mock_watch.return_value = "filed"
        self.assertEqual(self._call(self._body()), "filed")
        mock_watch.assert_called_once_with(
            "owner/repo", "Deploy", 99, "https://github.com/owner/repo/actions/runs/99", "main", "dev"
        )

    @patch("consumer.poll.watch_deploy_failure")
    @patch("consumer.poll.load_enabled_repos")
    def test_bad_signature_is_a_noop(self, mock_enabled, mock_watch):
        mock_enabled.return_value = frozenset({"owner/repo"})
        body = self._body()
        self.assertIsNone(handle_workflow_run_message(SECRET, body, attrs(event_type="workflow_run", signature="sha256=bad")))
        mock_watch.assert_not_called()

    @patch("consumer.poll.watch_deploy_failure")
    @patch("consumer.poll.load_enabled_repos")
    def test_wrong_event_type_is_a_noop(self, mock_enabled, mock_watch):
        mock_enabled.return_value = frozenset({"owner/repo"})
        self.assertIsNone(self._call(self._body(), event_type="issues"))
        mock_watch.assert_not_called()

    @patch("consumer.poll.watch_deploy_failure")
    @patch("consumer.poll.load_enabled_repos")
    def test_wrong_action_is_a_noop(self, mock_enabled, mock_watch):
        mock_enabled.return_value = frozenset({"owner/repo"})
        self.assertIsNone(self._call(self._body(action="requested")))
        mock_watch.assert_not_called()

    @patch("consumer.poll.watch_deploy_failure")
    @patch("consumer.poll.load_enabled_repos")
    def test_non_failure_conclusion_is_a_noop(self, mock_enabled, mock_watch):
        mock_enabled.return_value = frozenset({"owner/repo"})
        self.assertIsNone(self._call(self._body(conclusion="cancelled")))
        mock_watch.assert_not_called()

    @patch("consumer.poll.watch_deploy_failure")
    @patch("consumer.poll.load_enabled_repos")
    def test_repo_not_enabled_is_a_noop(self, mock_enabled, mock_watch):
        mock_enabled.return_value = frozenset({"other/repo"})
        self.assertIsNone(self._call(self._body()))
        mock_watch.assert_not_called()

    # Untracked branch / non-deploy workflow are filtered inside watch_deploy_failure()
    # itself (never duplicated here); run the real function and prove nothing is checked
    # out or filed.
    @patch("consumer.deploy_watch.already_has_open_deploy_failure_issue")
    @patch("consumer.deploy_watch.checkout_pr")
    @patch("consumer.poll.load_enabled_repos")
    def test_untracked_branch_is_a_noop(self, mock_enabled, mock_checkout, mock_dedup):
        mock_enabled.return_value = frozenset({"owner/repo"})
        outcome = self._call(self._body(branch="feature/x"))
        self.assertIn("skipped", outcome)
        mock_dedup.assert_not_called()
        mock_checkout.assert_not_called()

    @patch("consumer.deploy_watch.already_has_open_deploy_failure_issue")
    @patch("consumer.deploy_watch.checkout_pr")
    @patch("consumer.poll.load_enabled_repos")
    def test_non_deploy_workflow_name_is_a_noop(self, mock_enabled, mock_checkout, mock_dedup):
        mock_enabled.return_value = frozenset({"owner/repo"})
        outcome = self._call(self._body(name="CI"))
        self.assertIn("skipped", outcome)
        mock_dedup.assert_not_called()
        mock_checkout.assert_not_called()


class RouteWorkflowRunTest(unittest.TestCase):
    @patch("consumer.poll.handle_workflow_run_message")
    @patch("consumer.poll.handle_message")
    def test_workflow_run_event_routes_to_the_workflow_run_handler(self, mock_pr_handler, mock_wr_handler):
        route_message(SECRET, "{}", attrs(event_type="workflow_run"))
        mock_wr_handler.assert_called_once()
        mock_pr_handler.assert_not_called()


class TouchHeartbeatTest(unittest.TestCase):
    def test_writes_an_iso_timestamp_to_the_configured_path(self):
        import tempfile
        import os
        from datetime import datetime, timezone
        from consumer import poll as poll_module

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "heartbeat")
            with patch.object(poll_module, "HEARTBEAT_PATH", path):
                touch_heartbeat()
            self.assertTrue(os.path.isfile(path))
            with open(path) as fh:
                written = fh.read().splitlines()[0].strip()
            # Round-trips as a real, recent UTC timestamp -- not just "a string".
            parsed = datetime.strptime(written, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - parsed).total_seconds()
            self.assertLess(abs(age), 5)

    def test_missing_directory_is_swallowed_silently(self):
        from unittest.mock import patch as _patch
        from consumer import poll as poll_module

        with _patch.object(poll_module, "HEARTBEAT_PATH", "/nonexistent/definitely-not-a-real-dir/heartbeat"):
            touch_heartbeat()  # must not raise


class ConflictRecheckTest(unittest.TestCase):
    PR = {
        "state": "OPEN", "mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY",
        "headRefName": "h", "baseRefName": "main", "title": "t",
        "labels": [{"name": "needs-human"}],
    }

    @patch("consumer.poll.budget.allow", return_value=True)
    @patch("consumer.poll.transition")
    @patch("consumer.poll.resolve_conflict", return_value="RESOLVED: pushed, awaiting re-check")
    @patch("consumer.poll.fetch_pr")
    def test_conflicting_needs_human_pr_is_rebased_under_the_lease_and_budget(
        self, mock_fetch, mock_resolve, mock_state, mock_allow
    ):
        from consumer.poll import rebase_if_conflicting
        mock_fetch.return_value = dict(self.PR)
        outcome = rebase_if_conflicting("o/r", 1, None, None, None)
        mock_allow.assert_called_once_with("o/r", 1, "rebaser", kind="pr")
        mock_state.assert_called_once_with(Item("o/r", 1, "pr"), None)  # WORKING carries no label
        mock_resolve.assert_called_once_with("o/r", 1, "h", "main", "t")
        self.assertIn("RESOLVED", outcome)

    @patch("consumer.poll.budget.allow", return_value=False)
    @patch("consumer.poll.transition")
    @patch("consumer.poll.resolve_conflict")
    @patch("consumer.poll.fetch_pr")
    def test_a_spent_budget_refuses_the_rebaser(self, mock_fetch, mock_resolve, mock_state, _allow):
        from consumer.poll import rebase_if_conflicting
        mock_fetch.return_value = dict(self.PR)
        self.assertIsNone(rebase_if_conflicting("o/r", 1, None, None, None))
        mock_resolve.assert_not_called()
        mock_state.assert_not_called()

    @patch("consumer.poll.resolve_conflict")
    @patch("consumer.poll.fetch_pr")
    def test_mergeable_pr_is_left_alone(self, mock_fetch, mock_resolve):
        from consumer.poll import rebase_if_conflicting
        mock_fetch.return_value = {**self.PR, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN"}
        self.assertIsNone(rebase_if_conflicting("o/r", 1, "h", "main", "t"))
        mock_resolve.assert_not_called()

    @patch("consumer.poll.rebase_if_conflicting")
    @patch("consumer.poll.load_enabled_repos", return_value=frozenset({"o/r"}))
    def test_non_prosecution_pr_event_rechecks_conflict(self, _enabled, mock_recheck):
        body = json.dumps({"action": "labeled", "repository": {"full_name": "o/r"}, "pull_request": {"number": 3}})
        handle_message(SECRET, body, attrs(signature=sign(body)))
        mock_recheck.assert_called_once()


class DispatchIssueLiveOnlyTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.closure_gaps.fetch_raw_comments", return_value=[])
        p.start()
        self.addCleanup(p.stop)

    def test_live_only_ready_issue_goes_to_verifier_not_implementer(self):
        body = "Run it.\n\n## Done when\n- [ ] live run of E2E on the target PR\n"
        with patch("consumer.poll.claim_ready_issue") as claim, \
             patch("consumer.poll.implement_issue") as impl, \
             patch("consumer.verify.verify_live_issue", return_value="VERIFY: verified") as ver:
            out = dispatch_issue("o/r", 126, "t", body, "main")
        impl.assert_not_called()
        claim.assert_not_called()
        ver.assert_called_once()
        self.assertIn("VERIFY", out)


class DispatchIssueProseOnlyTriageTest(unittest.TestCase):
    """A ready prose-only issue (no Done-when list) must pass triage
    before the implementer is claimed, so triage's VERIFY can route it to the verifier."""
    BODY = "Run a live acceptance of the target PR 55 and then close #16."

    def setUp(self):
        p = patch("consumer.closure_gaps.fetch_raw_comments", return_value=[])
        p.start()
        self.addCleanup(p.stop)

    @patch("consumer.budget.triaged_ready", new=lambda *a, **k: False)  # the triage record is read: not triaged
    def test_prose_only_verify_never_reaches_implementer(self):
        with patch("consumer.triage.check_ready_for_triage", return_value="VERIFY: verified, evidence posted") as tri, \
             patch("consumer.poll.claim_ready_issue") as claim, \
             patch("consumer.poll.implement_issue") as impl:
            out = dispatch_issue("o/r", 126, "t", self.BODY, "main")
        tri.assert_called_once()
        claim.assert_not_called()
        impl.assert_not_called()
        self.assertTrue(out.startswith("VERIFY"))

    @patch("consumer.budget.triaged_ready", new=lambda *a, **k: False)  # the triage record is read: not triaged
    def test_prose_only_ready_verdict_proceeds_to_implementer(self):
        with patch("consumer.triage.check_ready_for_triage", return_value="READY: labelled ready"), \
             patch("consumer.poll.claim_ready_issue", return_value=True), \
             patch("consumer.poll.claim_next_ready"), \
             patch("consumer.poll.implement_issue", return_value="DONE: x") as impl:
            dispatch_issue("o/r", 7, "t", "Add a flag.", "main")
        impl.assert_called_once()

    def test_body_with_done_when_skips_retriage(self):
        with patch("consumer.triage.check_ready_for_triage") as tri, \
             patch("consumer.poll.claim_ready_issue", return_value=True), \
             patch("consumer.poll.claim_next_ready"), \
             patch("consumer.poll.implement_issue", return_value="DONE: x"):
            dispatch_issue("o/r", 7, "t", "x\n\n## Done when\n- [ ] add a flag\n", "main")
        tri.assert_not_called()


class DispatchIssueMixedWordingTriageTest(unittest.TestCase):
    """Done-when with a non-live-regex item next to a live one: is_live_only is False, but the
    issue must still be re-triaged before the implementer is claimed (a prose-only shape)."""
    BODY = "Acceptance.\n\n## Done when\n- [ ] #16 closed\n- [ ] A live E2E run of the target PR #55 passes\n"

    def setUp(self):
        p = patch("consumer.closure_gaps.fetch_raw_comments", return_value=[])
        p.start()
        self.addCleanup(p.stop)

    @patch("consumer.budget.triaged_ready", new=lambda *a, **k: False)  # the triage record is read: not triaged
    def test_mixed_wording_routed_to_verifier_by_triage(self):
        with patch("consumer.triage.check_ready_for_triage", return_value="VERIFY: verified") as tri, \
             patch("consumer.poll.claim_ready_issue") as claim, \
             patch("consumer.poll.implement_issue") as impl:
            out = dispatch_issue("o/r", 126, "t", self.BODY, "main")
        tri.assert_called_once()
        claim.assert_not_called()
        impl.assert_not_called()
        self.assertTrue(out.startswith("VERIFY"))

    @patch("consumer.budget.triaged_ready", new=lambda *a, **k: False)  # the triage record is read: not triaged
    def test_mixed_wording_triage_ready_still_implements(self):
        with patch("consumer.triage.check_ready_for_triage", return_value="READY: x"), \
             patch("consumer.poll.claim_ready_issue", return_value=True), \
             patch("consumer.poll.claim_next_ready"), \
             patch("consumer.poll.implement_issue", return_value="DONE: x") as impl:
            dispatch_issue("o/r", 126, "t", self.BODY, "main")
        impl.assert_called_once()

    @patch("consumer.budget.triaged_ready", new=lambda *a, **k: False)  # the triage record is read: not triaged
    def test_title_mentions_e2e_retriages(self):
        with patch("consumer.triage.check_ready_for_triage", return_value="VERIFY: v") as tri, \
             patch("consumer.poll.claim_ready_issue") as claim:
            dispatch_issue("o/r", 1, "E2E run of the target", "x\n\n## Done when\n- [ ] #16 closed\n", "main")
        tri.assert_called_once()
        claim.assert_not_called()


class DirectDispatchTest(unittest.TestCase):
    """A fleet `ready` write dispatches once through transition(); a human label still triggers."""

    def _labeled(self, sender):
        return json.dumps({
            "action": "labeled", "label": {"name": "ready"}, "sender": sender,
            "issue": {"number": 5, "title": "t", "body": "b", "labels": [{"name": "ready"}]},
            "repository": {"full_name": "owner/repo", "default_branch": "main"},
        })

    def _handle(self, sender):
        attrs = {"x-github-event": {"StringValue": "issues"}, "x-hub-signature-256": {"StringValue": "s"}}
        with patch("consumer.poll.verify", return_value=True), \
             patch("consumer.poll.load_enabled_repos", return_value={"owner/repo"}), \
             patch("consumer.poll._is_bot_actor", side_effect=lambda r, login, t: login == "fleet-bot"), \
             patch("consumer.poll.dispatch_issue", return_value="ok") as d:
            poll_module.handle_issue_message("sec", self._labeled(sender), attrs)
        return d

    def test_fleet_label_event_is_not_a_trigger(self):
        self._handle({"login": "fleet-bot", "type": "Bot"}).assert_not_called()

    def test_human_label_event_still_triggers(self):
        self._handle({"login": "alice", "type": "User"}).assert_called_once()

    def test_fleet_ready_write_dispatches_exactly_once(self):
        from consumer.routes import apply_route
        with patch("consumer.transition._write_issue", return_value=True), \
             patch("consumer.pool._DISPATCHER", MagicMock()), \
             patch.object(poll_module, "submit_background") as sub:
            apply_route("triage", "READY", "owner/repo", 5)
        sub.assert_called_once_with(poll_module.claim_next_ready, "owner/repo", context="transition", only=5)

    def test_triage_ready_claims_that_issue_without_the_sweep(self):
        from consumer.routes import apply_route
        run_now = lambda fn, *a, **kw: fn(*a, **kw)
        with patch("consumer.transition._write_issue", return_value=True), \
             patch("consumer.pool._DISPATCHER", MagicMock()), \
             patch.object(poll_module, "submit_background", side_effect=run_now), \
             patch("consumer.escalate._view", return_value={"title": "t", "body": "b"}), \
             patch.object(poll_module, "_default_branch", return_value="main"), \
             patch.object(poll_module, "_ready_issues_oldest_first") as listing, \
             patch.object(poll_module, "dispatch_issue", return_value="ok") as d:
            apply_route("triage", "READY", "owner/repo", 5)
        listing.assert_not_called()  # no label search that can lag the write
        self.assertEqual(d.call_args.args[:2], ("owner/repo", 5))

    def test_dispatch_ready_without_pool_logs(self):
        with patch("consumer.pool._DISPATCHER", None), patch.object(poll_module, "log") as lg:
            poll_module.dispatch_ready("owner/repo", 5)
        self.assertIn("no worker pool", lg.call_args.args[0])

    def test_claim_next_ready_logs_unreadable_count(self):
        with patch.object(poll_module, "_ready_issues_oldest_first",
                          return_value=[{"number": 5, "title": "t"}]), \
             patch.object(poll_module, "repo_at_capacity", return_value=True), \
             patch("consumer.issue_state.in_progress_count", return_value=None), \
             patch.object(poll_module, "log") as lg:
            poll_module.claim_next_ready("owner/repo")
        self.assertIn("unreadable", lg.call_args.args[0])

    def test_non_ready_write_does_not_dispatch(self):
        from consumer.routes import apply_route
        with patch("consumer.transition._write_issue", return_value=True), \
             patch("consumer.pool._DISPATCHER", MagicMock()), \
             patch.object(poll_module, "submit_background") as sub:
            apply_route("triage", "NOT_READY", "owner/repo", 5)
        sub.assert_not_called()

    def test_builder_could_not_fix_is_needs_human_and_releases_originating_issue(self):
        from consumer.routes import apply_route
        with patch("consumer.poll.fetch_pr", return_value={"body": "Refs #99", "headRefName": "x"}), \
             patch("consumer.escalate.fail", return_value=True) as failed, \
             patch("consumer.open_pr_dependency.depend_on_open_pr", return_value=True) as dep, \
             patch.object(poll_module, "submit_background"):
            apply_route("builder", "COULD_NOT_FIX", "owner/repo", 7, cause="builder verdict: COULD_NOT_FIX")
        self.assertEqual(failed.call_args.args[:3], (Item("owner/repo", 7, "pr"), "builder", "COULD_NOT_FIX"))
        dep.assert_called_once_with("owner/repo", 99, 7, references_issue=True)  # the originating issue is released

    def test_fixed_and_resolved_do_not_release(self):
        from consumer.routes import apply_route
        for agent, outcome in (("builder", "FIXED"), ("rebaser", "RESOLVED")):
            with patch("consumer.poll.fetch_pr", return_value={"body": "Refs #99"}), \
                 patch("consumer.transition._write_issue") as w:
                apply_route(agent, outcome, "owner/repo", 7)
            w.assert_not_called()


class HumanCloseCompletionTest(unittest.TestCase):
    def _closed(self, labels, body="", sender=None):
        return {"action": "closed", "repository": {"full_name": "owner/repo"},
                "issue": {"number": 5, "body": body, "labels": [{"name": l} for l in labels]},
                "sender": sender or {"login": "example-owner", "type": "User"}}

    @patch("consumer.poll.load_enabled_repos", return_value=frozenset({"owner/repo"}))
    @patch("consumer.poll.waiting.recheck_waiters", return_value=[])
    @patch("consumer.transition.transition", return_value=True)
    def test_human_close_clears_state_labels(self, tr, _w, _r):
        from consumer.routes import CLOSED
        poll_module.handle_issue_closed(self._closed(["needs-human"]), "d1")
        tr.assert_called_once_with(Item("owner/repo", 5), CLOSED)

    @patch("consumer.poll.load_enabled_repos", return_value=frozenset({"owner/repo"}))
    @patch("consumer.poll.waiting.recheck_waiters", return_value=[])
    @patch("consumer.transition.transition", return_value=True)
    def test_human_close_of_an_epic_clears_its_state_labels(self, tr, _w, _r):
        from consumer.routes import CLOSED
        poll_module.handle_issue_closed(self._closed(["epic", "waiting"]), "d1")
        tr.assert_called_once_with(Item("owner/repo", 5), CLOSED)

    @patch("consumer.poll.load_enabled_repos", return_value=frozenset({"owner/repo"}))
    @patch("consumer.poll.waiting.recheck_waiters", return_value=[])
    @patch("consumer.transition.transition", return_value=True)
    def test_fleet_close_is_untouched(self, tr, _w, _r):
        payload = self._closed(["needs-human"], sender={"login": "biffo[bot]", "type": "Bot"})
        poll_module.handle_issue_closed(payload, "d1")
        tr.assert_not_called()

    @patch("consumer.poll.load_enabled_repos", return_value=frozenset({"owner/repo"}))
    @patch("consumer.poll.waiting.recheck_waiters", return_value=["owner/repo#2: all 1 milestone(s) closed"])
    def test_human_close_rechecks_the_items_waiting_on_it(self, recheck, _r):
        # An epic's milestone is a wait target like any other: the epic's own record names it.
        poll_module.handle_issue_closed(self._closed([]), "d1")
        recheck.assert_called_once_with("owner/repo", 5)


class TrustedAuthorGateTest(unittest.TestCase):
    """Issues from untrusted authors are left as filed; fork PRs are ignored entirely."""

    REPO = "owner/repo"

    def _issue(self, action, login, user_type="User", association="NONE", sender=None, labels=(), changes=None,
               label=None):
        d = {
            "action": action,
            "repository": {"full_name": self.REPO, "default_branch": "main"},
            "sender": sender or {"login": login, "type": user_type},
            "issue": {"number": 9, "title": "t", "body": "b", "author_association": association,
                      "user": {"login": login, "type": user_type}, "labels": [{"name": n} for n in labels]},
        }
        if changes:
            d["changes"] = changes
        if label:
            d["label"] = {"name": label}
        return json.dumps(d)

    def _handle(self, body, maintainers=("example-owner",)):
        a = attrs(event_type="issues", signature=sign(body))
        with patch("consumer.poll.load_enabled_repos", return_value=frozenset({self.REPO})), \
             patch("consumer.poll.is_repo_maintainer", side_effect=lambda r, login: login in maintainers), \
             patch("consumer.poll.fleet_bot_login", return_value="biffo-bot[bot]"), \
             patch("consumer.poll.dispatch_issue_triage", return_value="t") as triage, \
             patch("consumer.poll.dispatch_issue", return_value="d") as impl, \
             patch("consumer.poll.retriage_parked_issue", return_value="r") as retriage, \
             patch("consumer.poll.check_issue_closure") as closure, \
             patch("consumer.poll.check_ready_for_triage") as ready, \
             patch("consumer.transition._write_issue") as write, \
             patch("subprocess.run") as run:
            handle_issue_message(SECRET, body, a)
        return triage, impl, retriage, closure, ready, write, run

    def test_maintainer_issue_is_triaged(self):
        self.assertEqual(self._handle(self._issue("opened", "example-owner"))[0].call_count, 1)

    def test_maintainer_with_contributor_association_is_trusted(self):
        t = self._handle(self._issue("opened", "example-owner", association="CONTRIBUTOR"))[0]
        self.assertEqual(t.call_count, 1)

    def test_fleet_bot_issue_is_triaged(self):
        t = self._handle(self._issue("opened", "biffo-bot[bot]", user_type="Bot"), maintainers=())[0]
        self.assertEqual(t.call_count, 1)

    def test_github_app_bot_issue_is_triaged(self):
        t = self._handle(self._issue("opened", "some-app[bot]", user_type="Bot"), maintainers=())[0]
        self.assertEqual(t.call_count, 1)

    def test_outsider_issue_dispatches_nothing(self):
        with patch("consumer.poll.log") as lg:
            triage, impl, retriage, closure, ready, write, run = self._handle(self._issue("opened", "stranger"))
        for m in (triage, impl, retriage, closure, ready, write):
            m.assert_not_called()
        self.assertTrue(any("stranger" in str(c) and "9" in str(c) for c in lg.call_args_list))

    def test_outsider_edit_of_their_issue_dispatches_nothing(self):
        body = self._issue("edited", "stranger", labels=("needs-human",), changes={"body": {"from": "x"}})
        triage, impl, retriage, closure, ready, write, run = self._handle(body)
        for m in (triage, impl, retriage, closure, ready, write):
            m.assert_not_called()

    def test_maintainer_ready_label_on_outsider_issue_still_claims(self):
        body = self._issue("labeled", "stranger", sender={"login": "example-owner", "type": "User"},
                           labels=("ready",), label="ready")
        with patch("consumer.poll._is_bot_actor", return_value=False):
            _, impl, *_ = self._handle(body)
        self.assertEqual(impl.call_count, 1)

    def _pr(self, action, head_repo):
        return json.dumps({
            "action": action,
            "repository": {"full_name": self.REPO},
            "pull_request": {"number": 7, "title": "t", "body": "b",
                             "head": {"sha": "abc", "ref": "x", "repo": {"full_name": head_repo}},
                             "base": {"ref": "main", "repo": {"full_name": self.REPO}}},
        })

    def _handle_pr(self, body):
        with patch("consumer.poll.load_enabled_repos", return_value=frozenset({self.REPO})), \
             patch("consumer.poll.dispatch_pr", return_value="V") as d, \
             patch("consumer.poll.rebase_if_conflicting") as rb, \
             patch("consumer.poll.prosecute_pr") as pros:
            handle_message(SECRET, body, attrs(signature=sign(body)))
        return d, rb, pros

    def test_fork_pr_is_never_dispatched(self):
        for action in ("opened", "synchronize", "labeled"):
            d, rb, pros = self._handle_pr(self._pr(action, "stranger/repo"))
            d.assert_not_called()
            rb.assert_not_called()
            pros.assert_not_called()

    def test_same_repo_pr_is_dispatched(self):
        for action in ("opened", "synchronize"):
            d, _, _ = self._handle_pr(self._pr(action, self.REPO))
            self.assertEqual(d.call_count, 1)

    def test_redispatch_of_fork_pr_is_refused(self):
        pr = {"headRefOid": "a", "title": "t", "state": "OPEN", "isCrossRepository": True}
        with patch("consumer.poll.fetch_pr", return_value=pr), patch("consumer.poll.dispatch_pr") as d:
            self.assertIsNone(poll_module.redispatch_pr(self.REPO, 7, "ctx"))
        d.assert_not_called()
