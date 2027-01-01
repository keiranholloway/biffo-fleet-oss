import os
import tempfile
import threading
import time
import json
import unittest
from unittest.mock import MagicMock, patch

from consumer import issue_state, lease
from consumer.transition import Item, transition

FAKE_ENV = {**os.environ, "GH_TOKEN": "fake-token-for-tests"}


def completed(returncode=0, stdout="", stderr=""):
    return MagicMock(returncode=returncode, stdout=stdout, stderr=stderr)


class CurrentIssueLabelsTest(unittest.TestCase):
    @patch("consumer.issue_state.env_for")
    @patch("consumer.issue_state._run")
    def test_parses_labels(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(0, stdout=json.dumps(["ready", "bug"]))
        self.assertEqual(issue_state.current_issue_labels("owner/repo", 5), {"ready", "bug"})

    @patch("consumer.issue_state.env_for")
    @patch("consumer.issue_state._run")
    def test_gh_failure_returns_none(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(1, stderr="not found")
        self.assertIsNone(issue_state.current_issue_labels("owner/repo", 5))


class SetIssueStateTest(unittest.TestCase):
    @patch("consumer.issue_state.current_issue_labels")
    @patch("consumer.transition.env_for")
    @patch("consumer.issue_state._run")
    def test_unreadable_current_labels_skips_cleanup_but_still_adds(self, mock_run, mock_env, mock_current):
        mock_env.return_value = FAKE_ENV
        mock_current.return_value = None
        mock_run.return_value = completed(0)

        result = transition(Item("owner/repo", 5), issue_state.STATE_IN_PROGRESS)

        self.assertTrue(result)
        args = mock_run.call_args[0][0]
        self.assertNotIn("--remove-label", args)


class SetIssueStatePartialFailureTest(unittest.TestCase):
    @patch("consumer.owner_comments.fetch_raw_comments", return_value=[])
    @patch("consumer.transition._repo_has_label", return_value=False)
    @patch("consumer.issue_state.current_issue_labels")
    @patch("consumer.transition.env_for")
    @patch("consumer.issue_state._run")
    def test_label_missing_after_edit_posts_loud_comment_and_returns_false(self, mock_run, mock_env, mock_current, _has,
                                                                           _comments):
        # Label doesn't exist on the repo: remove half applied, add half silently dropped.
        mock_env.return_value = FAKE_ENV
        mock_current.side_effect = [{issue_state.STATE_READY}, set()]
        mock_run.return_value = completed(0)

        result = transition(Item("owner/repo", 5), issue_state.STATE_IN_PROGRESS)

        self.assertFalse(result)
        args = mock_run.call_args[0][0]
        self.assertEqual(args[:3], ["gh", "issue", "comment"])
        self.assertIn(issue_state.STATE_IN_PROGRESS, args[-1])


class InProgressCountTest(unittest.TestCase):
    @patch("consumer.issue_state.env_for", return_value=FAKE_ENV)
    @patch("consumer.issue_state._run")
    def test_counts_and_fails_closed(self, mock_run, _env):
        mock_run.return_value = completed(0, stdout=json.dumps([{"number": 1}, {"number": 2}]))
        self.assertEqual(issue_state.in_progress_count("o/r"), 2)
        with patch.dict("os.environ", {"FLEET_MAX_IN_PROGRESS_PER_REPO": "2"}):
            self.assertTrue(issue_state.repo_at_capacity("o/r"))
        with patch.dict("os.environ", {"FLEET_MAX_IN_PROGRESS_PER_REPO": "3"}):
            self.assertFalse(issue_state.repo_at_capacity("o/r"))
        mock_run.return_value = completed(1, stderr="x")
        self.assertTrue(issue_state.repo_at_capacity("o/r"))
        mock_run.return_value = completed(0, stdout="not json")
        self.assertTrue(issue_state.repo_at_capacity("o/r"))

    def test_default_cap_is_three(self):
        with patch.dict("os.environ", {}, clear=False):
            os.environ.pop("FLEET_MAX_IN_PROGRESS_PER_REPO", None)
            self.assertEqual(issue_state.max_in_progress_per_repo(), 3)


class ClaimReadyIssueTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        p = patch.dict("os.environ", {"FLEET_STATE_DIR": d.name})
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.budget.allow", return_value=True)  # budget unspent (its own tests: test_budget)
        p.start()
        self.addCleanup(p.stop)

    @patch("consumer.issue_state.current_issue_view", return_value=(False, {"waiting"}))
    @patch("consumer.transition.transition")
    @patch("consumer.issue_state.in_progress_count", return_value=0)
    def test_refuses_a_waiting_issue(self, _c, mock_set, _labels):
        self.assertFalse(issue_state.claim_ready_issue("owner/repo", 5))
        mock_set.assert_not_called()

    @patch("consumer.issue_state.current_issue_view", return_value=(False, {"fleet-in-progress"}))
    @patch("consumer.transition.transition")
    @patch("consumer.issue_state.in_progress_count", return_value=0)
    def test_refuses_when_no_longer_ready(self, _c, mock_set, _labels):
        self.assertFalse(issue_state.claim_ready_issue("owner/repo", 5))
        mock_set.assert_not_called()

    @patch("consumer.issue_state.current_issue_view", return_value=(True, {"ready"}))
    @patch("consumer.transition.transition")
    @patch("consumer.issue_state.in_progress_count", return_value=0)
    def test_refuses_a_closed_issue_whatever_its_labels(self, _c, mock_set, _view):
        self.assertFalse(issue_state.claim_ready_issue("owner/repo", 5))
        mock_set.assert_not_called()

    @patch("consumer.issue_state.current_issue_view", return_value=None)
    @patch("consumer.transition.transition")
    def test_refuses_when_labels_unreadable(self, mock_set, _labels):
        self.assertFalse(issue_state.claim_ready_issue("owner/repo", 5))
        mock_set.assert_not_called()


    @patch("consumer.budget.allow", return_value=True)
    @patch("consumer.issue_state.current_issue_view", return_value=(False, {"ready"}))
    @patch("consumer.transition.transition", return_value=False)
    @patch("consumer.issue_state.in_progress_count", return_value=0)
    def test_failed_transition_clears_the_pending_charge(self, _c, _t, _v, _allow):
        from consumer import pool

        pool.on_agent_start(lambda: None)
        self.assertFalse(issue_state.claim_ready_issue("owner/repo", 5))
        self.assertIsNone(pool._local.on_start)
    @patch("consumer.issue_state.current_issue_view", return_value=(False, {"ready"}))
    @patch("consumer.transition.transition", return_value=True)
    def test_cap_three_fourth_refused_third_succeeds(self, mock_set, _labels):
        with patch("consumer.issue_state.in_progress_count", side_effect=[0, 1, 2, 3]):
            results = [issue_state.claim_ready_issue("owner/repo", n) for n in (1, 2, 3, 4)]
        self.assertEqual(results, [True, True, True, False])
        self.assertEqual(mock_set.call_count, 3)

    def test_same_issue_claimed_concurrently_is_claimed_once(self):
        state = {"labels": {"ready"}}

        def fake_set(item, label):
            time.sleep(0.05)
            state["labels"] = {label}
            return True

        with patch("consumer.issue_state.current_issue_view", side_effect=lambda r, n: (False, set(state["labels"]))), \
             patch("consumer.issue_state.in_progress_count", return_value=0), \
             patch("consumer.transition.transition", side_effect=fake_set) as mock_set:
            results = []

            def claim_under_lease():
                with lease.hold(lease.issue_lease("o/r", 5)) as held:
                    results.append(held and issue_state.claim_ready_issue("o/r", 5))

            threads = [threading.Thread(target=claim_under_lease) for _ in range(2)]
            [t.start() for t in threads]
            [t.join() for t in threads]
        self.assertEqual(sorted(results), [False, True])
        self.assertEqual(mock_set.call_count, 1)


if __name__ == "__main__":
    unittest.main()
