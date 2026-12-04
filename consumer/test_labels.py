import unittest
from unittest.mock import MagicMock, patch

from consumer import labels
from consumer.epic_state import STATE_EPIC
from consumer.issue_state import ALL_ISSUE_STATE_LABELS


def completed(returncode=0, stdout="", stderr=""):
    return MagicMock(returncode=returncode, stdout=stdout, stderr=stderr)


class IsCanonicalLabelTest(unittest.TestCase):
    def test_every_issue_state_label_is_canonical(self):
        for label in ALL_ISSUE_STATE_LABELS:
            self.assertTrue(labels.is_canonical_label(label), label)

    def test_a_retired_hold_label_is_not_canonical(self):
        for label in ("blocked", "blocked-checks", "blocked-behind", "blocked-conflict",
                      "blocked-merge", "checks-failed", "no-progress"):
            self.assertFalse(labels.is_canonical_label(label), label)

    def test_marker_labels_are_canonical(self):
        self.assertFalse(labels.is_canonical_label("parked"))
        self.assertTrue(labels.is_canonical_label("closed-by-fleet"))
        self.assertTrue(labels.is_canonical_label(STATE_EPIC))

    def test_the_retired_epic_phase_labels_are_not_canonical(self):
        for label in ("epic-plan-proposed", "epic-approved", "epic-active", "epic-awaiting-validation"):
            self.assertFalse(labels.is_canonical_label(label), label)

    def test_waiting_state_is_canonical_and_the_dependency_label_family_is_not(self):
        self.assertTrue(labels.is_canonical_label("waiting"))
        self.assertFalse(labels.is_canonical_label("depends-on:#1"))

    def test_old_fleet_label_is_not_canonical(self):
        # The live mistake this module exists to make structurally impossible: needs-decision
        # is a real, already-used label from a DIFFERENT system, not biffo-fleet-v2's own.
        self.assertFalse(labels.is_canonical_label("needs-decision"))

    def test_arbitrary_lane_priority_signal_labels_are_not_canonical(self):
        # These belong to the OLD fleet's own categoriser -- biffo-fleet-v2 must never
        # apply them, even though they're legitimate labels within THAT system.
        for label in ("lane:in-repo", "priority:p2", "signal:biffo-fleet-mention-cited"):
            self.assertFalse(labels.is_canonical_label(label), label)


class AssertCanonicalLabelTest(unittest.TestCase):
    def test_canonical_label_does_not_raise(self):
        labels.assert_canonical_label("needs-human")  # must not raise

    def test_non_canonical_label_raises_with_a_useful_message(self):
        with self.assertRaises(ValueError) as ctx:
            labels.assert_canonical_label("needs-decision")
        self.assertIn("needs-decision", str(ctx.exception))
        self.assertIn("canonical", str(ctx.exception).lower())


class ApplyLabelTest(unittest.TestCase):
    @patch("consumer.labels.env_for")
    @patch("consumer.labels._run")
    def test_canonical_label_is_applied(self, mock_run, mock_env):
        mock_env.return_value = {}
        mock_run.return_value = completed(0)
        result = labels.apply_label("owner/repo", 42, "closed-by-fleet")
        self.assertTrue(result)
        args = mock_run.call_args[0][0]
        self.assertIn("issue", args)
        self.assertIn("--add-label", args)
        self.assertIn("closed-by-fleet", args)

    @patch("consumer.labels.env_for")
    @patch("consumer.labels._run")
    def test_pr_kind_edits_a_pr_not_an_issue(self, mock_run, mock_env):
        mock_env.return_value = {}
        mock_run.return_value = completed(0)
        labels.apply_label("owner/repo", 42, "needs-human", kind="pr")
        args = mock_run.call_args[0][0]
        self.assertIn("pr", args)

    @patch("consumer.labels.env_for")
    @patch("consumer.labels._run")
    def test_non_canonical_label_refuses_before_any_gh_call(self, mock_run, mock_env):
        with self.assertRaises(ValueError):
            labels.apply_label("owner/repo", 42, "needs-decision")
        mock_run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
