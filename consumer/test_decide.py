import os
import unittest
from unittest.mock import MagicMock, patch

from consumer.decide import (
    ACTION_BEHIND,
    ACTION_FIX,
    ACTION_REBASE,
    ACTION_REVIEW,
    ACTION_WAIT,
    decide,
    format_codeql_comment,
    merge_block_reason,
    open_high_severity_codeql_alerts,
)

from consumer.transition import Item

PR_ITEM = Item("owner/repo", 7, "pr")
_DIFF_PATCHER = None
_PATCHERS = []


def setUpModule():
    # Existing tests are about verdict handling, not the bounds ratchet: a clean diff.
    global _DIFF_PATCHER
    _DIFF_PATCHER = patch("consumer.decide.pr_diff", return_value="")
    _DIFF_PATCHER.start()
    # A DECISION posts the decider's proposal or, with none, a comment on the PR: neither reaches gh here.
    for target, rv in (("consumer.escalate._default_branch", None), ("consumer.escalate.post_issue_comment", True)):
        p = patch(target, return_value=rv)
        p.start()
        _PATCHERS.append(p)


def tearDownModule():
    _DIFF_PATCHER.stop()
    for p in _PATCHERS:
        p.stop()


REPO = "owner/repo"
PR = 7
SHA = "abc123"


class DecideForbiddingTest(unittest.TestCase):
    @patch("consumer.decide.merge")
    @patch("consumer.transition._write_issue")
    def test_broken_is_working_the_builder_with_no_label(self, mock_write, mock_merge):
        decision = decide(REPO, PR, "BROKEN", SHA)
        mock_write.assert_not_called()  # WORKING carries no label
        mock_merge.assert_not_called()
        self.assertFalse(decision.merged)
        self.assertEqual(decision.action, ACTION_FIX)
        self.assertIn("BROKEN", decision.reason)
        self.assertIn("not merged", decision.reason)

    @patch("consumer.decide.merge")
    @patch("consumer.transition._write_issue")
    def test_inert_is_working_the_builder_with_no_label(self, mock_write, mock_merge):
        decision = decide(REPO, PR, "INERT", SHA)
        mock_write.assert_not_called()
        mock_merge.assert_not_called()
        self.assertEqual(decision.action, ACTION_FIX)

    @patch("consumer.decide.merge")
    @patch("consumer.transition._write_issue", return_value=False)
    def test_label_failure_is_reported_not_claimed_as_success(self, mock_write, mock_merge):
        # gh pr edit --add-label failed (token missing read:org), and decide()
        # logged "labelled" anyway. The reason must reflect what actually happened.
        with patch("consumer.decide.pr_diff", return_value=None), \
                patch("consumer.escalate.fail", return_value=False):  # fail-closed needs-human whose label failed
            decision = decide(REPO, PR, "BROKEN", SHA)
        mock_merge.assert_not_called()
        self.assertIn("FAILED", decision.reason)
        self.assertNotIn("labelled needs-human", decision.reason)


class DecideUnverifiedTest(unittest.TestCase):
    @patch("consumer.decide.merge")
    @patch("consumer.transition._write_issue", return_value=True)
    def test_unverified_is_the_fleets_not_a_decision(self, mock_write, mock_merge):
        # the prosecutor could not verify -> needs-human with the failure, never a decision.
        with patch("consumer.escalate.fail", return_value=True) as failed:
            decision = decide(REPO, PR, "UNVERIFIED", SHA)
        mock_write.assert_not_called()
        self.assertEqual(failed.call_args.args[:3], (PR_ITEM, "prosecutor", "UNVERIFIED"))
        self.assertEqual(decision.action, "needs-human")
        mock_merge.assert_not_called()


class DecideNoProgressTest(unittest.TestCase):
    @patch("consumer.decide.merge")
    @patch("consumer.transition._write_issue", return_value=True)
    def test_none_token_is_needs_human_never_a_decision_and_does_not_merge(self, mock_write, mock_merge):
        # no progress: the fleet failed, nothing for the owner to decide -> needs-human.
        with patch("consumer.escalate.fail", return_value=True) as failed:
            decision = decide(REPO, PR, None, SHA)
        mock_write.assert_not_called()
        mock_merge.assert_not_called()
        self.assertEqual(failed.call_args.args[:3], (PR_ITEM, "prosecutor", "NONE"))
        self.assertEqual(decision.action, "needs-human")


class DecideSurvivesTest(unittest.TestCase):
    @patch("consumer.decide.open_high_severity_codeql_alerts")
    @patch("consumer.decide.merge")
    @patch("consumer.decide.current_head_sha")
    def test_survives_with_matching_head_merges(self, mock_head, mock_merge, mock_codeql):
        mock_head.return_value = SHA
        mock_merge.return_value = True
        mock_codeql.return_value = None
        decision = decide(REPO, PR, "SURVIVES", SHA)
        mock_merge.assert_called_once_with(REPO, PR)
        self.assertTrue(decision.merged)
        self.assertIsNone(decision.action)
        self.assertIn("merged", decision.reason)

    @patch("consumer.waiting.wait_on", return_value=True)
    @patch("consumer.decide.merge")
    @patch("consumer.decide.current_head_sha")
    def test_survives_with_stale_head_refuses_to_merge(self, mock_head, mock_merge, mock_wait):
        # The core safety check: a verdict about commit A must never authorize merging
        # commit B. A synchronize event landing between verdict and decision is exactly
        # the race this closes.
        mock_head.return_value = "def456"
        decision = decide(REPO, PR, "SURVIVES", SHA)
        mock_merge.assert_not_called()
        self.assertFalse(decision.merged)
        self.assertIn("stale", decision.reason)
        self.assertEqual(mock_wait.call_args.kwargs["events"], [("check_suite", "def456")])  # never stateless

    @patch("consumer.decide.merge")
    @patch("consumer.decide.current_head_sha")
    def test_survives_with_unreadable_head_fails_closed(self, mock_head, mock_merge):
        mock_head.return_value = None
        decision = decide(REPO, PR, "SURVIVES", SHA)
        mock_merge.assert_not_called()
        self.assertIn("fail closed", decision.reason)

    @patch("consumer.decide.open_high_severity_codeql_alerts")
    @patch("consumer.decide.post_comment")
    @patch("consumer.transition._write_issue")
    @patch("consumer.decide.merge_block_reason")
    @patch("consumer.decide.merge")
    @patch("consumer.decide.current_head_sha")
    def test_a_conflict_is_working_the_rebaser_with_the_diagnosis_commented(
        self, mock_head, mock_merge, mock_reason, mock_write, mock_comment, mock_codeql
    ):
        mock_head.return_value = SHA
        mock_merge.return_value = False
        mock_reason.return_value = (ACTION_REBASE, "real git merge conflicts -- needs a rebase")
        mock_codeql.return_value = None

        decision = decide(REPO, PR, "SURVIVES", SHA)

        mock_write.assert_not_called()  # WORKING: no label
        mock_comment.assert_called_once()
        self.assertEqual(decision.action, ACTION_REBASE)
        self.assertIn("real git merge conflicts", mock_comment.call_args[0][2])
        self.assertIn("real git merge conflicts", decision.reason)
        self.assertIn("failed", decision.reason)

    @patch("consumer.decide.open_high_severity_codeql_alerts")
    @patch("consumer.decide.post_comment")
    @patch("consumer.transition._write_issue")
    @patch("consumer.decide.merge_block_reason")
    @patch("consumer.decide.merge")
    @patch("consumer.decide.current_head_sha")
    def test_red_required_checks_are_working_the_builder(
        self, mock_head, mock_merge, mock_reason, mock_write, mock_comment, mock_codeql
    ):
        mock_head.return_value = SHA
        mock_merge.return_value = False
        mock_reason.return_value = (ACTION_FIX, "required check(s) already completed and failed: ci")
        mock_codeql.return_value = None
        decision = decide(REPO, PR, "SURVIVES", SHA)
        mock_write.assert_not_called()
        self.assertEqual(decision.action, ACTION_FIX)

    @patch("consumer.waiting.wait_on", return_value=True)
    @patch("consumer.decide.open_high_severity_codeql_alerts")
    @patch("consumer.decide.post_comment")
    @patch("consumer.decide.merge_block_reason")
    @patch("consumer.decide.merge")
    @patch("consumer.decide.current_head_sha")
    def test_pending_required_checks_wait_on_the_head_shas_check_suite(
        self, mock_head, mock_merge, mock_reason, mock_comment, mock_codeql, mock_wait
    ):
        mock_head.return_value = SHA
        mock_merge.return_value = False
        mock_reason.return_value = (ACTION_WAIT, "a required status check is not yet satisfied")
        mock_codeql.return_value = None
        decision = decide(REPO, PR, "SURVIVES", SHA)
        self.assertEqual(mock_wait.call_args[0][0], PR_ITEM)
        self.assertEqual(mock_wait.call_args.kwargs["events"], [("check_suite", SHA)])
        self.assertEqual(decision.action, ACTION_WAIT)

    @patch("consumer.decide.open_high_severity_codeql_alerts")
    @patch("consumer.decide.post_comment")
    @patch("consumer.transition._write_issue", return_value=True)
    @patch("consumer.decide.merge_block_reason")
    @patch("consumer.decide.merge")
    @patch("consumer.decide.current_head_sha")
    def test_a_missing_required_review_is_a_decision(
        self, mock_head, mock_merge, mock_reason, mock_write, mock_comment, mock_codeql
    ):
        mock_head.return_value = SHA
        mock_merge.return_value = False
        mock_reason.return_value = (ACTION_REVIEW, "a required review is missing")
        mock_codeql.return_value = None
        decision = decide(REPO, PR, "SURVIVES", SHA)
        mock_write.assert_called_once_with(PR_ITEM, "needs-human")
        self.assertEqual(decision.action, "needs-human")

    @patch("consumer.waiting.wait_on", return_value=True)
    @patch("consumer.decide.head_after_update", return_value="newsha1")
    @patch("consumer.decide.open_high_severity_codeql_alerts")
    @patch("consumer.decide.update_branch")
    @patch("consumer.decide.post_comment")
    @patch("consumer.transition._write_issue")
    @patch("consumer.decide.merge_block_reason")
    @patch("consumer.decide.merge")
    @patch("consumer.decide.current_head_sha")
    def test_behind_updates_the_branch_then_waits_on_the_new_heads_check_suite(
        self, mock_head, mock_merge, mock_reason, mock_write, mock_comment, mock_update, mock_codeql,
        _after, mock_wait,
    ):
        mock_head.return_value = SHA
        mock_merge.return_value = False
        mock_reason.return_value = (ACTION_BEHIND, "branch protection requires up to date")
        mock_update.return_value = True
        mock_codeql.return_value = None

        decision = decide(REPO, PR, "SURVIVES", SHA)

        mock_update.assert_called_once_with(REPO, PR)
        mock_write.assert_not_called()
        mock_comment.assert_not_called()
        self.assertEqual(mock_wait.call_args[0][0], PR_ITEM)
        self.assertEqual(mock_wait.call_args.kwargs["events"], [("check_suite", "newsha1")])
        self.assertEqual(decision.action, ACTION_WAIT)
        self.assertIn("updated from it", decision.reason)

    @patch("consumer.decide.open_high_severity_codeql_alerts")
    @patch("consumer.decide.update_branch")
    @patch("consumer.decide.post_comment")
    @patch("consumer.transition._write_issue", return_value=True)
    @patch("consumer.decide.merge_block_reason")
    @patch("consumer.decide.merge")
    @patch("consumer.decide.current_head_sha")
    def test_behind_is_needs_human_when_the_update_itself_fails(
        self, mock_head, mock_merge, mock_reason, mock_write, mock_comment, mock_update, mock_codeql
    ):
        mock_head.return_value = SHA
        mock_merge.return_value = False
        mock_reason.return_value = (ACTION_BEHIND, "branch protection requires up to date")
        mock_update.return_value = False
        mock_codeql.return_value = None

        with patch("consumer.escalate.fail", return_value=True) as failed:
            decision = decide(REPO, PR, "SURVIVES", SHA)

        mock_write.assert_not_called()
        mock_comment.assert_not_called()  # fail() posts the one comment
        self.assertEqual(failed.call_args.args[1:3], ("merge", "UPDATE_FAILED"))
        self.assertEqual(decision.action, "needs-human")


class FailedCheckBehindBaseTest(unittest.TestCase):
    """A PR behind its base with a failed required check is updated from base
    first; the builder only runs if the checks fail again on the new head."""

    def _decide(self, behind: bool):
        details = [{"name": "Dependency Audit", "runner_lost": None, "attempt": 2}]
        with patch("consumer.decide.current_head_sha", return_value=SHA), \
                patch("consumer.decide.merge", return_value=False), \
                patch("consumer.decide.open_high_severity_codeql_alerts", return_value=None), \
                patch("consumer.decide.read_merge_state", return_value=("BLOCKED", "")), \
                patch("consumer.decide.failed_check_details", return_value=details), \
                patch("consumer.decide.base_branch_name", return_value="dev"), \
                patch("consumer.decide.required_check_contexts", return_value=["Dependency Audit"]), \
                patch("consumer.decide.behind_base", return_value=behind), \
                patch("consumer.decide.head_after_update", return_value="newsha1"), \
                patch("consumer.decide.update_branch", return_value=True) as update, \
                patch("consumer.budget.record_progress") as progress, \
                patch("consumer.decide.post_comment"), \
                patch("consumer.poll.carry_verdict"), \
                patch("consumer.waiting.wait_on", return_value=True) as wait:
            self.progress = progress
            return decide(REPO, PR, "SURVIVES", SHA), update, wait

    def test_behind_base_is_updated_and_waits_on_the_new_head_without_a_builder(self):
        decision, update, wait = self._decide(behind=True)
        update.assert_called_once_with(REPO, PR)
        self.progress.assert_called_once()
        self.assertEqual(wait.call_args.kwargs["events"], [("check_suite", "newsha1")])
        self.assertEqual(decision.action, ACTION_WAIT)

    def test_failing_again_on_the_new_head_gets_the_builder(self):
        decision, update, wait = self._decide(behind=False)
        update.assert_not_called()
        self.assertEqual(decision.action, ACTION_FIX)


class DecideCodeqlGatingTest(unittest.TestCase):
    @patch("consumer.decide.post_comment")
    @patch("consumer.transition._write_issue")
    @patch("consumer.decide.open_high_severity_codeql_alerts")
    @patch("consumer.decide.merge")
    @patch("consumer.decide.current_head_sha")
    def test_open_high_severity_alerts_block_merge_even_when_mergeable(
        self, mock_head, mock_merge, mock_codeql, mock_set_hold, mock_comment
    ):
        # GitHub's own mergeStateStatus
        # does not reflect CodeQL unless it's a required check, and it usually isn't --
        # a PR with real, open high-severity findings would merge automatically regardless.
        mock_head.return_value = SHA
        mock_codeql.return_value = [{"rule": {"security_severity_level": "high", "id": "js/file-system-race"}}]
        mock_set_hold.return_value = True

        decision = decide(REPO, PR, "SURVIVES", SHA)

        mock_merge.assert_not_called()
        # The same builder path a prosecutor's own blocking verdict takes: a single, generic
        # auto-fix trigger in poll.py covers this and any future check, and WORKING has no label.
        mock_set_hold.assert_not_called()
        mock_comment.assert_called_once()
        self.assertEqual(decision.action, ACTION_FIX)
        self.assertIn("not merged", decision.reason)

    @patch("consumer.decide.open_high_severity_codeql_alerts")
    @patch("consumer.decide.merge")
    @patch("consumer.decide.current_head_sha")
    def test_no_alerts_proceeds_to_merge_as_normal(self, mock_head, mock_merge, mock_codeql):
        mock_head.return_value = SHA
        mock_codeql.return_value = []
        mock_merge.return_value = True

        decision = decide(REPO, PR, "SURVIVES", SHA)

        mock_merge.assert_called_once_with(REPO, PR)
        self.assertTrue(decision.merged)

    @patch("consumer.decide.open_high_severity_codeql_alerts")
    @patch("consumer.decide.merge")
    @patch("consumer.decide.current_head_sha")
    def test_unreadable_codeql_status_fails_open_not_closed(self, mock_head, mock_merge, mock_codeql):
        # Deliberately the OPPOSITE default from current_head_sha()'s fail-closed check:
        # most enabled repos have no CodeQL analysis configured at all, so treating an
        # unreadable result as "block" would stall merges fleet-wide, not just on repos
        # that actually run CodeQL and have a real finding.
        mock_head.return_value = SHA
        mock_codeql.return_value = None
        mock_merge.return_value = True

        decision = decide(REPO, PR, "SURVIVES", SHA)

        mock_merge.assert_called_once_with(REPO, PR)
        self.assertTrue(decision.merged)


class OpenHighSeverityCodeqlAlertsTest(unittest.TestCase):
    @patch("consumer.decide.env_for")
    @patch("consumer.decide._run")
    def test_filters_to_blocking_severities_only(self, mock_run, mock_env):
        mock_env.return_value = {**os.environ, "GH_TOKEN": "fake"}
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout=(
                '[{"rule": {"security_severity_level": "high"}}, '
                '{"rule": {"security_severity_level": "medium"}}, '
                '{"rule": {"security_severity_level": "critical"}}]'
            ),
        )
        alerts = open_high_severity_codeql_alerts(REPO, PR)
        self.assertEqual(len(alerts), 2)
        self.assertTrue(all(a["rule"]["security_severity_level"] in ("high", "critical") for a in alerts))

    @patch("consumer.decide.env_for")
    @patch("consumer.decide._run")
    def test_api_failure_returns_none_not_empty_list(self, mock_run, mock_env):
        # None (unknown) and [] (confirmed clean) must stay distinguishable -- decide()
        # only skips merging on a real, confirmed list of alerts.
        mock_env.return_value = {**os.environ, "GH_TOKEN": "fake"}
        mock_run.return_value = MagicMock(returncode=1, stdout="")
        self.assertIsNone(open_high_severity_codeql_alerts(REPO, PR))

    @patch("consumer.decide.env_for")
    @patch("consumer.decide._run")
    def test_malformed_json_returns_none(self, mock_run, mock_env):
        mock_env.return_value = {**os.environ, "GH_TOKEN": "fake"}
        mock_run.return_value = MagicMock(returncode=0, stdout="not json")
        self.assertIsNone(open_high_severity_codeql_alerts(REPO, PR))

    @patch("consumer.decide.env_for")
    @patch("consumer.decide._run")
    def test_no_alerts_returns_empty_list_not_none(self, mock_run, mock_env):
        mock_env.return_value = {**os.environ, "GH_TOKEN": "fake"}
        mock_run.return_value = MagicMock(returncode=0, stdout="[]")
        self.assertEqual(open_high_severity_codeql_alerts(REPO, PR), [])


class FormatCodeqlCommentTest(unittest.TestCase):
    def test_includes_severity_description_and_location(self):
        alerts = [
            {
                "rule": {"security_severity_level": "high", "description": "Potential file system race condition"},
                "most_recent_instance": {"location": {"path": "cli/src/lib/core-manifest.test.ts", "start_line": 451}},
            }
        ]
        comment = format_codeql_comment(alerts)
        self.assertIn("HIGH", comment)
        self.assertIn("Potential file system race condition", comment)
        self.assertIn("cli/src/lib/core-manifest.test.ts:451", comment)


def _status_json(status, review=""):
    import json
    return json.dumps({"mergeStateStatus": status, "reviewDecision": review})


class MergeBlockReasonTest(unittest.TestCase):
    def setUp(self):
        # Default: the PR is up to date with its base; tests that need a PR behind it patch this to True.
        patcher = patch("consumer.decide.behind_base", return_value=False)
        self.behind_base = patcher.start()
        self.addCleanup(patcher.stop)

    def _run_with_status(self, status: str, review: str = ""):
        with patch("consumer.decide._run") as mock_run, patch("consumer.decide.env_for") as mock_env:
            mock_env.return_value = {**os.environ, "GH_TOKEN": "fake"}
            mock_run.return_value = MagicMock(returncode=0, stdout=_status_json(status, review))
            return merge_block_reason(REPO, PR)

    def test_dirty_is_a_real_conflict(self):
        label, reason = self._run_with_status("DIRTY")
        self.assertEqual(label, ACTION_REBASE)
        self.assertIn("conflict", reason)

    def test_behind_is_a_branch_protection_freshness_block(self):
        label, reason = self._run_with_status("BEHIND")
        self.assertEqual(label, ACTION_BEHIND)
        self.assertIn("up to date", reason)

    def test_blocked_is_a_pending_check_or_review(self):
        label, reason = self._run_with_status("BLOCKED")
        self.assertEqual(label, ACTION_WAIT)
        self.assertIn("check", reason)

    def test_blocked_with_a_completed_failed_check_is_not_called_pending(self):
        import json
        rollup = json.dumps([
            {"name": "ok", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"name": "Release Guards", "status": "COMPLETED", "conclusion": "FAILURE"},
        ])
        with patch("consumer.decide._run") as mock_run, patch("consumer.decide.env_for") as mock_env:
            mock_env.return_value = {**os.environ, "GH_TOKEN": "fake"}
            mock_run.side_effect = [
                MagicMock(returncode=0, stdout=_status_json("BLOCKED")), MagicMock(returncode=0, stdout=rollup),
                MagicMock(returncode=0, stdout="main\n"), MagicMock(returncode=0, stdout='["Release Guards"]'),
            ]
            label, reason = merge_block_reason(REPO, PR)
        self.assertEqual(label, ACTION_FIX)
        self.assertIn("Release Guards", reason)
        self.assertNotIn("may resolve", reason)

    def _blocked_no_failures(self, suites, runs, statuses=()):
        import json
        outs = {
            "pr view": MagicMock(returncode=0, stdout=_status_json("BLOCKED")),
        }

        def fake(args, env=None):
            joined = " ".join(args)
            if "statusCheckRollup" in joined:
                return MagicMock(returncode=0, stdout="[]")
            if "mergeStateStatus" in joined:
                return outs["pr view"]
            if "headRefOid" in joined:
                return MagicMock(returncode=0, stdout="h" * 40 + "\n")
            if "baseRefName" in joined:
                return MagicMock(returncode=0, stdout="main\n")
            if "/protection" in joined:
                return MagicMock(returncode=0, stdout='["unit-suite"]')
            if "check-suites" in joined:
                return MagicMock(returncode=0, stdout=json.dumps({"check_suites": suites}))
            if "check-runs" in joined:
                return MagicMock(returncode=0, stdout=json.dumps(
                    {"total_count": len(runs), "check_runs": [{"name": n} for n in runs]}))
            if "/status" in joined:
                return MagicMock(returncode=0, stdout=json.dumps({"statuses": [{"context": c} for c in statuses]}))
            return MagicMock(returncode=1, stdout="")

        with patch("consumer.decide._run", side_effect=fake), patch("consumer.decide.env_for") as mock_env:
            mock_env.return_value = {**os.environ, "GH_TOKEN": "fake"}
            return merge_block_reason(REPO, PR)

    def test_a_required_context_that_never_reported_after_all_suites_completed_goes_to_the_builder(self):
        suites = [{"status": "completed", "latest_check_runs_count": 5}]
        label, reason = self._blocked_no_failures(suites, ["unit-suite (3.11)", "unit-suite (3.12)"])
        self.assertEqual(label, ACTION_FIX)
        self.assertIn("never reported", reason)
        self.assertIn("unit-suite", reason)

    def test_a_required_check_still_running_in_a_pending_suite_still_waits(self):
        suites = [{"status": "completed", "latest_check_runs_count": 2},
                  {"status": "in_progress", "latest_check_runs_count": 3}]
        label, _ = self._blocked_no_failures(suites, ["lint"])
        self.assertEqual(label, ACTION_WAIT)

    def test_a_required_context_reported_as_a_status_still_waits(self):
        suites = [{"status": "completed", "latest_check_runs_count": 1}]
        label, _ = self._blocked_no_failures(suites, [], statuses=["unit-suite"])
        self.assertEqual(label, ACTION_WAIT)

    def _blocked_with_failures(self, required_out, required_rc=0):
        import json
        rollup = json.dumps([
            {"name": "Python", "status": "COMPLETED", "conclusion": "FAILURE"},
            {"name": "Dependency Audit", "status": "COMPLETED", "conclusion": "FAILURE"},
        ])
        with patch("consumer.decide._run") as mock_run, patch("consumer.decide.env_for") as mock_env:
            mock_env.return_value = {**os.environ, "GH_TOKEN": "fake"}
            mock_run.side_effect = [
                MagicMock(returncode=0, stdout=_status_json("BLOCKED")), MagicMock(returncode=0, stdout=rollup),
                MagicMock(returncode=0, stdout="main\n"), MagicMock(returncode=required_rc, stdout=required_out),
            ]
            return merge_block_reason(REPO, PR)

    def _behind_with_failures(self, required_out, required_rc=0):
        import json
        rollup = json.dumps([
            {"name": "JS", "status": "COMPLETED", "conclusion": "FAILURE"},
            {"name": "Dependency Audit", "status": "COMPLETED", "conclusion": "FAILURE"},
        ])
        with patch("consumer.decide._run") as mock_run, patch("consumer.decide.env_for") as mock_env:
            mock_env.return_value = {**os.environ, "GH_TOKEN": "fake"}
            mock_run.side_effect = [
                MagicMock(returncode=0, stdout=_status_json("BEHIND")), MagicMock(returncode=0, stdout=rollup),
                MagicMock(returncode=0, stdout="main\n"), MagicMock(returncode=required_rc, stdout=required_out),
            ]
            return merge_block_reason(REPO, PR)

    def test_behind_with_a_failed_required_check_is_updated_from_base_first(self):
        # The failure may be the base's own, so update before the builder.
        label, reason = self._behind_with_failures('["JS"]')
        self.assertEqual(label, ACTION_BEHIND)
        self.assertIn("updating the branch from its base first", reason)

    def test_blocked_behind_base_with_a_failed_required_check_is_updated_from_base_first(self):
        self.behind_base.return_value = True
        label, _ = self._blocked_with_failures('["Dependency Audit"]')
        self.assertEqual(label, ACTION_BEHIND)

    def test_blocked_up_to_date_with_a_failed_required_check_goes_to_the_builder(self):
        # The same failure again on the new head (no longer behind): the builder.
        label, reason = self._blocked_with_failures('["Dependency Audit"]')
        self.assertEqual(label, ACTION_FIX)
        self.assertIn("Dependency Audit", reason)

    def test_behind_with_only_non_required_failures_stays_behind(self):
        label, _ = self._behind_with_failures('["Secret Scan"]')
        self.assertEqual(label, ACTION_BEHIND)

    def test_behind_with_unreadable_required_list_stays_behind(self):
        label, _ = self._behind_with_failures("", required_rc=1)
        self.assertEqual(label, ACTION_BEHIND)

    def test_a_missing_required_review_is_a_decision(self):
        for status in ("BLOCKED", "UNSTABLE", "CLEAN"):
            for review in ("REVIEW_REQUIRED", "CHANGES_REQUESTED"):
                action, reason = self._run_with_status(status, review)
                self.assertEqual(action, ACTION_REVIEW, (status, review))
                self.assertIn("review", reason)

    def test_an_approved_pr_that_is_blocked_still_waits_on_its_checks(self):
        self.assertEqual(self._run_with_status("BLOCKED", "APPROVED")[0], ACTION_WAIT)

    def test_unreadable_rollup_is_logged_not_silent(self):
        # An App without checks:read got "Resource not accessible by integration" here, and
        # the empty result read as "pending" with no trace.
        from consumer.decide import failed_check_details
        with patch("consumer.decide._run") as mock_run, patch("consumer.decide.env_for") as mock_env, \
                patch("consumer.decide.log") as mock_log:
            mock_env.return_value = {**os.environ, "GH_TOKEN": "fake"}
            mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="GraphQL: Resource not accessible by integration")
            self.assertEqual(failed_check_details(REPO, PR), [])
        mock_log.assert_called_once()
        self.assertIn("Resource not accessible by integration", mock_log.call_args[0][0])

    def test_a_check_judged_by_its_newest_run_only(self):
        """A green commit carried two "Release Guards" runs, one cancelled at
        12:46 (superseded by a re-run) and one successful at 12:48. Counting the cancelled one made the PR read as
        failed: the builder found nothing to fix, the PR went to needs-human, and seven 30-minute CI cycles followed."""
        import json as _json
        from consumer.decide import failed_check_details

        def run(rollup):
            with patch("consumer.decide._run") as mock_run, patch("consumer.decide.env_for", return_value={}), \
                    patch("consumer.decide.job_failure_cause", return_value=None):
                mock_run.return_value = MagicMock(returncode=0, stdout=_json.dumps(rollup), stderr="")
                return [d["name"] for d in failed_check_details(REPO, PR)]

        def check(name, conclusion, completed):
            return {"name": name, "status": "COMPLETED", "conclusion": conclusion, "completedAt": completed,
                    "startedAt": completed, "workflowName": name, "detailsUrl": "https://x/actions/runs/1/job/9"}

        superseded = [check("Release Guards", "FAILURE", "2031-10-09T11:55:38Z"),
                      check("Release Guards", "CANCELLED", "2031-10-09T12:46:01Z"),
                      check("Release Guards", "SUCCESS", "2031-10-09T12:48:53Z"),
                      check("Python", "SUCCESS", "2031-10-09T12:20:00Z")]
        self.assertEqual(run(superseded), [])
        regressed = [check("Python", "SUCCESS", "2031-10-09T12:00:00Z"), check("Python", "FAILURE", "2031-10-09T12:30:00Z")]
        self.assertEqual(run(regressed), ["Python"])
        self.assertEqual(run([check("JS", "FAILURE", "2031-10-09T12:00:00Z")]), ["JS"])

    def test_non_required_failed_check_is_not_labelled_required(self):
        label, reason = self._blocked_with_failures('["Python"]')
        self.assertEqual(label, ACTION_FIX)
        self.assertIn("required check(s) already completed and failed: Python ", reason)
        self.assertIn("not blocking): Dependency Audit", reason)

    def test_only_non_required_failures_fall_back_to_pending(self):
        label, _ = self._blocked_with_failures('["Secret Scan"]')
        self.assertEqual(label, ACTION_WAIT)

    def test_unreadable_required_list_does_not_claim_required(self):
        label, reason = self._blocked_with_failures("", required_rc=1)
        self.assertEqual(label, ACTION_FIX)
        self.assertNotIn("required check(s)", reason)

    def test_blocked_with_only_in_progress_checks_stays_pending(self):
        import json
        rollup = json.dumps([{"name": "x", "status": "IN_PROGRESS", "conclusion": ""}])
        with patch("consumer.decide._run") as mock_run, patch("consumer.decide.env_for") as mock_env:
            mock_env.return_value = {**os.environ, "GH_TOKEN": "fake"}
            mock_run.side_effect = [MagicMock(returncode=0, stdout=_status_json("BLOCKED")), MagicMock(returncode=0, stdout=rollup)]
            label, _ = merge_block_reason(REPO, PR)
        self.assertEqual(label, ACTION_WAIT)

    def test_unrecognised_status_falls_back_to_generic_blocked_merge(self):
        label, reason = self._run_with_status("UNSTABLE")
        self.assertEqual(label, ACTION_WAIT)
        self.assertIn("UNSTABLE", reason)

    def test_unreadable_status_still_returns_a_generic_reason_not_raises(self):
        with patch("consumer.decide._run") as mock_run, patch("consumer.decide.env_for") as mock_env:
            mock_env.return_value = {**os.environ, "GH_TOKEN": "fake"}
            mock_run.return_value = MagicMock(returncode=1, stdout="")
            label, reason = merge_block_reason(REPO, PR)
        self.assertEqual(label, ACTION_WAIT)
        self.assertIn("UNKNOWN", reason)


if __name__ == "__main__":
    unittest.main()


LINKED = "Refs #5\n\nbody"


class DecideConfidenceMergeTest(unittest.TestCase):
    @patch("consumer.waiting.update_record", return_value=True)
    @patch("consumer.decide.post_comment")
    @patch("consumer.decide.open_high_severity_codeql_alerts")
    @patch("consumer.decide.merge")
    @patch("consumer.decide.current_head_sha")
    def test_unverified_high_on_a_linked_pr_merges_and_records_nothing(self, mock_head, mock_merge, mock_codeql,
                                                                        mock_comment, mock_update):
        # What the prosecutor could not check goes to the issue's post-merge step (closure.unverified_at_merge()).
        mock_head.return_value = SHA
        mock_merge.return_value = True
        mock_codeql.return_value = None
        decision = decide(REPO, PR, "UNVERIFIED", SHA, "HIGH", pr_body=LINKED)
        mock_merge.assert_called_once_with(REPO, PR)
        self.assertTrue(decision.merged)
        mock_comment.assert_not_called()
        mock_update.assert_not_called()

    @patch("consumer.decide.merge")
    def test_unverified_high_with_no_linked_issue_is_needs_human(self, mock_merge):
        with patch("consumer.escalate.fail", return_value=True) as failed:
            decision = decide(REPO, PR, "UNVERIFIED", SHA, "HIGH", pr_body="no issue reference")
        failed.assert_called_once()
        self.assertEqual(decision.action, "needs-human")
        mock_merge.assert_not_called()

    @patch("consumer.waiting.wait_on", return_value=True)
    @patch("consumer.decide.post_comment")
    @patch("consumer.decide.merge")
    @patch("consumer.decide.current_head_sha")
    def test_unverified_high_with_stale_head_refuses(self, mock_head, mock_merge, mock_comment, _wait):
        mock_head.return_value = "def456"
        decision = decide(REPO, PR, "UNVERIFIED", SHA, "HIGH", pr_body=LINKED)
        mock_merge.assert_not_called()
        mock_comment.assert_not_called()
        self.assertIn("stale", decision.reason)

    @patch("consumer.decide.merge")
    @patch("consumer.decide.current_head_sha")
    def test_unverified_high_with_unreadable_head_fails_closed(self, mock_head, mock_merge):
        mock_head.return_value = None
        decision = decide(REPO, PR, "UNVERIFIED", SHA, "HIGH", pr_body=LINKED)
        mock_merge.assert_not_called()
        self.assertIn("fail closed", decision.reason)

    @patch("consumer.decide.post_comment")
    @patch("consumer.transition._write_issue")
    @patch("consumer.decide.open_high_severity_codeql_alerts")
    @patch("consumer.decide.merge")
    @patch("consumer.decide.current_head_sha")
    def test_unverified_high_with_codeql_alert_blocks(self, mock_head, mock_merge, mock_codeql, mock_set_hold, mock_comment):
        mock_head.return_value = SHA
        mock_codeql.return_value = [{"rule": {"security_severity_level": "high", "id": "r"}}]
        mock_set_hold.return_value = True
        decision = decide(REPO, PR, "UNVERIFIED", SHA, "HIGH", pr_body=LINKED)
        mock_merge.assert_not_called()
        self.assertEqual(decision.action, ACTION_FIX)

    @patch("consumer.waiting.wait_on", return_value=True)
    @patch("consumer.decide.post_comment")
    @patch("consumer.decide.merge_block_reason")
    @patch("consumer.decide.open_high_severity_codeql_alerts")
    @patch("consumer.decide.merge")
    @patch("consumer.decide.current_head_sha")
    def test_unverified_high_merge_failure_uses_merge_block_reason(self, mock_head, mock_merge, mock_codeql, mock_reason, mock_comment, mock_wait):
        mock_head.return_value = SHA
        mock_merge.return_value = False
        mock_codeql.return_value = None
        mock_reason.return_value = (ACTION_WAIT, "checks pending")
        decision = decide(REPO, PR, "UNVERIFIED", SHA, "HIGH", pr_body=LINKED)
        self.assertEqual(mock_wait.call_args.kwargs["events"], [("check_suite", SHA)])
        self.assertEqual(decision.action, ACTION_WAIT)

    @patch("consumer.decide.merge")
    @patch("consumer.transition._write_issue")
    @patch("consumer.escalate.fail_on_fault")
    def test_unverified_low_or_missing_is_needs_human(self, mock_gap, mock_set_hold, mock_merge):
        # prosecutor UNVERIFIED below HIGH: needs-human with the failure.
        mock_set_hold.return_value = True
        for conf in ("LOW", None, "garbage"):
            with patch("consumer.escalate.fail", return_value=True) as failed:
                decision = decide(REPO, PR, "UNVERIFIED", SHA, conf, pr_body=LINKED)
            failed.assert_called_once()
            self.assertEqual(decision.action, "needs-human")
        mock_set_hold.assert_not_called()
        mock_gap.assert_not_called()
        mock_merge.assert_not_called()

    @patch("consumer.decide.merge")
    @patch("consumer.transition._write_issue")
    def test_high_confidence_never_upgrades_other_tokens(self, mock_set_hold, mock_merge):
        decision = decide(REPO, PR, "BROKEN", SHA, "HIGH", pr_body=LINKED)
        mock_set_hold.assert_not_called()
        self.assertEqual(decision.action, ACTION_FIX)
        mock_merge.assert_not_called()


class DecideSurvivesIncompleteTest(unittest.TestCase):
    @patch("consumer.decide.post_comment")
    @patch("consumer.decide.merge", return_value=True)
    @patch("consumer.decide.open_high_severity_codeql_alerts", return_value=[])
    @patch("consumer.decide.current_head_sha", return_value=SHA)
    @patch("consumer.decide.prosecute_pr")
    @patch("consumer.decide.filed_issue_links", return_value=["#9: rest of it"])
    def test_marker_merges_and_links_forked_issue(self, _links, mock_pros, _sha, _codeql, mock_merge, mock_comment):
        decision = decide(REPO, PR, "SURVIVES-INCOMPLETE", SHA)
        self.assertTrue(decision.merged)
        mock_pros.assert_not_called()
        mock_merge.assert_called_once()
        self.assertIn("#9: rest of it", mock_comment.call_args[0][2])

    @patch("consumer.waiting.wait_on", return_value=True)
    @patch("consumer.decide.merge")
    @patch("consumer.decide.current_head_sha", return_value="other")
    @patch("consumer.decide.filed_issue_links", return_value=["#9: x"])
    def test_stale_sha_still_refused(self, _links, _sha, mock_merge, _wait):
        decision = decide(REPO, PR, "SURVIVES-INCOMPLETE", SHA)
        self.assertFalse(decision.merged)
        mock_merge.assert_not_called()

    @patch("consumer.decide.post_comment")
    @patch("consumer.decide.merge", return_value=True)
    @patch("consumer.decide.open_high_severity_codeql_alerts", return_value=[])
    @patch("consumer.decide.current_head_sha", return_value=SHA)
    @patch("consumer.decide.prosecute_pr", return_value="SURVIVES-INCOMPLETE")
    @patch("consumer.decide.filed_issue_links", side_effect=[None, ["#9: x"]])
    def test_no_marker_reprosecutes_once_then_merges(self, _links, mock_pros, _sha, _codeql, mock_merge, _c):
        decision = decide(REPO, PR, "SURVIVES-INCOMPLETE", SHA, pr_title="t")
        mock_pros.assert_called_once()
        self.assertTrue(decision.merged)

    @patch("consumer.decide.post_comment")
    @patch("consumer.transition._write_issue")
    @patch("consumer.decide.merge")
    @patch("consumer.decide.prosecute_pr", return_value="SURVIVES-INCOMPLETE")
    @patch("consumer.decide.filed_issue_links", return_value=None)
    def test_still_unforkable_is_needs_human(self, _links, mock_pros, mock_merge, mock_hold, mock_comment):
        with patch("consumer.escalate.fail", return_value=True) as failed:
            decision = decide(REPO, PR, "SURVIVES-INCOMPLETE", SHA)
        mock_pros.assert_called_once()
        mock_merge.assert_not_called()
        mock_hold.assert_not_called()
        self.assertEqual(failed.call_args.args[1:3], ("prosecutor", "SCOPE_NOT_FORKED"))
        self.assertIn("remaining scope could not be forked", failed.call_args.args[3])
        self.assertEqual(decision.action, "needs-human")

    @patch("consumer.decide.merge")
    @patch("consumer.transition._write_issue")
    def test_unverified_low_still_does_not_merge(self, mock_hold, mock_merge):
        with patch("consumer.escalate.fail", return_value=True) as failed:
            decide(REPO, PR, "UNVERIFIED", SHA, "LOW", pr_body=LINKED)
        failed.assert_called_once()
        mock_hold.assert_not_called()
        mock_merge.assert_not_called()


def _diff(path, *lines):
    body = "\n".join(lines)
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1,3 +1,3 @@\n{body}\n"


class DecideBoundsOwnedTest(unittest.TestCase):
    PATHS = ["fleet-bounds.yml", "CODEOWNERS", "consumer/test_bounds.py", "consumer/bounds.py"]
    BODY = "### Bounds change\nAdds label x.\nWhy: none fits.\nLive: #1.\nCost: low.\n\n### Other\nz"

    def _run(self, path, diff_lines, token="SURVIVES", body=BODY):
        with patch("consumer.decide.pr_diff", return_value=_diff(path, *diff_lines)), \
             patch("consumer.decide.merge") as mock_merge, \
             patch("consumer.decide.current_head_sha", return_value=SHA), \
             patch("consumer.decide.open_high_severity_codeql_alerts", return_value=None), \
             patch("consumer.decide.read_merge_state", return_value=("CLEAN", "")), \
             patch("consumer.decide.post_comment") as mock_comment, \
             patch("consumer.dispatch.post_comment", new=mock_comment), \
             patch("consumer.transition._write_issue", return_value=True) as mock_hold:
            decision = decide(REPO, PR, token, SHA, pr_body=body)
        mock_merge.assert_not_called()
        mock_hold.assert_called_once_with(PR_ITEM, "needs-human")
        self.assertFalse(decision.merged)
        return mock_comment.call_args.args[2]

    def test_growth_on_each_owned_path_is_a_decision(self):
        for path in self.PATHS:
            for token in ("SURVIVES",):
                with self.subTest(path=path, token=token):
                    ask = self._run(path, ["+new", " keep"], token=token)
                    self.assertIn("bounds change", ask)
                    self.assertIn("Adds label x.", ask)
                    self.assertNotIn("### Other", ask)

    def test_net_shrink_is_one_line_approve_shrink(self):
        ask = self._run("fleet-bounds.yml", ["-old", " keep"])
        self.assertIn("approve shrink", ask)
        self.assertNotIn("### Bounds change", ask)  # the ask is the one line, inside the needs-human comment

    def test_shrink_plus_unowned_file_is_not_shrink(self):
        from consumer.decide import bounds_touched
        diff = _diff("fleet-bounds.yml", "-old", " keep") + _diff("x", "+new")
        touched, shrink = bounds_touched(diff)
        self.assertEqual(touched, ["fleet-bounds.yml"])
        self.assertFalse(shrink)

    def test_shrink_of_other_owned_path_is_not_shrink(self):
        ask = self._run("CODEOWNERS", ["-old", " keep"])
        self.assertNotIn("approve shrink", ask)

    def test_missing_section_is_called_out(self):
        ask = self._run("fleet-bounds.yml", ["+new"], body="nothing")
        self.assertIn("no `### Bounds change` section", ask)

    def test_bounds_pr_with_defect_verdict_goes_to_fixer(self):
        with patch("consumer.decide.pr_diff", return_value=_diff("fleet-bounds.yml", "+new")), \
             patch("consumer.decide.merge") as mock_merge, \
             patch("consumer.decide.work_on") as work, \
             patch("consumer.decide.needs_human") as hold:
            decide(REPO, PR, "BROKEN", SHA, pr_body=self.BODY)
        mock_merge.assert_not_called()
        hold.assert_not_called()
        work.assert_called_once()

    def test_bounds_pr_with_failing_required_check_goes_to_fixer(self):
        with patch("consumer.decide.pr_diff", return_value=_diff("fleet-bounds.yml", "+new")), \
             patch("consumer.decide.merge") as mock_merge, \
             patch("consumer.decide.current_head_sha", return_value=SHA), \
             patch("consumer.decide.open_high_severity_codeql_alerts", return_value=None), \
             patch("consumer.decide.read_merge_state", return_value=("BLOCKED", "")), \
             patch("consumer.decide.merge_block_reason",
                   return_value=("fix", "required check(s) already completed and failed: unit-suite")), \
             patch("consumer.decide.work_on") as work, \
             patch("consumer.decide.needs_human") as hold:
            decide(REPO, PR, "SURVIVES", SHA, pr_body=self.BODY)
        mock_merge.assert_not_called()
        hold.assert_not_called()
        self.assertEqual(work.call_args.args[2], "fix")

    def test_unreadable_diff_fails_closed(self):
        with patch("consumer.decide.pr_diff", return_value=None), \
             patch("consumer.decide.merge") as mock_merge, \
             patch("consumer.escalate.fail", return_value=True) as failed, \
             patch("consumer.transition._write_issue", return_value=True) as mock_hold:
            decision = decide(REPO, PR, "SURVIVES", SHA)
        mock_merge.assert_not_called()
        mock_hold.assert_not_called()
        self.assertEqual(failed.call_args.args[1:3], ("merge", "DIFF_UNREADABLE"))
        self.assertFalse(decision.merged)

    def test_unowned_path_still_merges(self):
        with patch("consumer.decide.pr_diff", return_value=_diff("consumer/foo.py", "+x")), \
             patch("consumer.decide.merge", return_value=True) as mock_merge, \
             patch("consumer.decide.current_head_sha", return_value=SHA), \
             patch("consumer.decide.open_high_severity_codeql_alerts", return_value=None):
            decision = decide(REPO, PR, "SURVIVES", SHA)
        mock_merge.assert_called_once()
        self.assertTrue(decision.merged)
