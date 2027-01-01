"""A green deploy or CI run runs the closer once per issue, not after every success (consumer/later_green.py)."""

import tempfile
import unittest
from unittest.mock import patch

from consumer import deploy_watch, later_green, waiting
from consumer.owner_comments import OwnerInput
from consumer.transition import Item

DEPLOY_BODY = "Deploy failure.\n\nWorkflow: Deploy\nBranch: main\n"
CI_BODY = "CI failure.\n\nWorkflow: CI\nBranch: main\n"


class _Once:
    BODY = DEPLOY_BODY

    def setUp(self):
        self.issue = {"number": 9, "title": "t", "body": self.BODY}
        self.comments: list = []
        self.fixes: list = []
        self.record: dict | None = None
        self.closed: set = set()
        self.labels = {"waiting"}
        self.verdict = "UNVERIFIED"
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)

        def closer(*args, verdict=None, **kwargs):
            if self.verdict:
                verdict.append(self.verdict)
            return f"{self.verdict or 'NONE'}: left open"

        patches = [
            patch.dict("os.environ", {"FLEET_STATE_DIR": state.name}),
            patch(
                "consumer.deploy_watch.open_deploy_failure_issues",
                side_effect=lambda repo: [self.issue],
            ),
            patch("consumer.deploy_watch.intake.require", return_value=True),
            patch(
                "consumer.later_green.owner_input",
                side_effect=lambda item: OwnerInput(self.comments, ""),
            ),
            patch(
                "consumer.later_green.current_issue_view",
                side_effect=lambda r, n: (False, self.labels),
            ),
            patch(
                "consumer.waiting._referencing_prs", side_effect=lambda r, n: self.fixes
            ),
            patch(
                "consumer.waiting.find_record",
                side_effect=lambda item: (1, self.record),
            ),
            patch(
                "consumer.waiting.read_target",
                side_effect=lambda t: {
                    "state": "closed" if t[1] in self.closed else "open"
                },
            ),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        mock = patch("consumer.closure.check_issue_closure", side_effect=closer)
        self.closer = mock.start()
        self.addCleanup(mock.stop)

    def runs(self) -> int:
        """How many closer runs one more green run starts."""
        before = self.closer.call_count
        self.succeed()
        return self.closer.call_count - before

    def test_first_success_runs_and_an_unchanged_second_does_not(self):
        self.assertEqual(self.runs(), 1)
        self.assertEqual(self.runs(), 0)
        self.assertIn(later_green.UNCHANGED, self.succeed())

    def test_edited_issue_runs_again(self):
        self.runs()
        self.issue = {**self.issue, "body": self.BODY + "more"}
        self.assertEqual((self.runs(), self.runs()), (1, 0))

    def test_new_owner_comment_runs_again(self):
        self.runs()
        self.comments = [
            {
                "body": "not done",
                "createdAt": "2026-01-01T00:00:00Z",
                "author": {"login": "o"},
            }
        ]
        self.assertEqual((self.runs(), self.runs()), (1, 0))

    def test_merged_fix_runs_again(self):
        self.runs()
        self.fixes = [("a" * 40, "main")]
        self.assertEqual((self.runs(), self.runs()), (1, 0))

    def test_closed_waited_item_runs_again(self):
        self.record = {"targets": [("o/r", 3)]}
        self.runs()
        self.assertEqual(self.runs(), 0)
        self.closed, self.record = {3}, None  # the met wait is cleared from the record
        self.assertEqual((self.runs(), self.runs()), (1, 0))

    def test_wait_recorded_after_the_check_is_remembered(self):
        self.runs()
        self.record = {"targets": [], "checks": [("issue_closed", ("o/r#4",))]}
        self.assertEqual(self.runs(), 0)
        self.closed, self.record = {4}, None
        self.assertEqual(self.runs(), 1)

    def test_run_without_a_verdict_does_not_count(self):
        self.verdict = None
        self.assertEqual((self.runs(), self.runs()), (1, 1))

    def test_missing_or_unreadable_record_runs_again(self):
        self.runs()
        path = later_green._path(Item("o/r", 9))
        path.write_text("{not json")
        self.assertEqual(self.runs(), 1)
        path.unlink()
        self.assertEqual(self.runs(), 1)

    def test_unreadable_facts_run_again(self):
        self.runs()
        self.fixes = None
        self.assertEqual(self.runs(), 1)
        self.fixes = []
        self.runs()
        self.record = waiting.RECORD_UNKNOWN
        self.assertEqual(self.runs(), 1)

    def test_an_issue_nothing_else_will_check_keeps_being_checked(self):
        self.labels = set()
        self.assertEqual((self.runs(), self.runs()), (1, 1))
        self.labels = {"needs-human"}
        self.assertEqual((self.runs(), self.runs()), (1, 0))
        self.labels = set()  # the state was taken off since
        self.assertEqual(self.runs(), 1)


class DeployOnceTest(_Once, unittest.TestCase):
    def succeed(self):
        return deploy_watch.clear_deploy_failures_on_success(
            "o/r", "Deploy", 5, "u", "main", "main"
        )


class CiOnceTest(_Once, unittest.TestCase):
    BODY = CI_BODY

    def succeed(self):
        return deploy_watch.clear_ci_failures_on_success(
            "o/r", "CI", 5, "u", "main", "main"
        )


if __name__ == "__main__":
    unittest.main()
