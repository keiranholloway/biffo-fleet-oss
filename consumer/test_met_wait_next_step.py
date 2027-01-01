"""A wait whose conditions are all met when it is recorded runs the step it names, never `ready` or no state.

`wait_on(item, [fleet change], CLOSER_PENDING_REASON)`
was recorded after the change had merged and deployed, and the all-met branch sent the issue straight to `ready` (the
implementer) instead of re-running its closer. Only POST_MERGE_REASON had been special-cased."""
import unittest
from unittest.mock import patch

from consumer import run_item
from consumer import waiting
from consumer.test_waiting import REPO, FakeGitHub
from consumer.transition import KIND_EPIC, Item


def _inline(fn, *args, **kwargs):
    fn(*args, **kwargs)


class MetWaitRunsItsNamedStepTest(unittest.TestCase):
    def test_already_met_closer_wait_runs_the_closer_not_ready(self):
        with FakeGitHub({("o/r", 1): {"labels": ["needs-human"]}, ("o/r", 2): {"state": "closed"}}) as gh, \
                patch("consumer.pool.submit_background", side_effect=_inline), \
                patch("consumer.closure.recheck_closure", return_value="CLOSE: closed") as closer:
            self.assertTrue(waiting.wait_on(Item(REPO, 1), [2], waiting.CLOSER_PENDING_REASON))
        closer.assert_called_once_with("o/r", 1, trigger=run_item.MET_WAIT)
        self.assertNotIn(("o/r", 1, "ready"), gh.transitions)
        self.assertEqual(gh.transitions[0], ("o/r", 1, "waiting"))

    def test_already_met_closer_wait_is_left_waiting_for_the_recheck(self):
        # In the poller the re-check is its own task: until it runs (or after a drain defers it) the item stays
        # `waiting`, so the startup re-check picks it up.
        with FakeGitHub({("o/r", 1): {}, ("o/r", 2): {"state": "closed"}}) as gh, \
                patch("consumer.pool.submit_background") as bg:
            self.assertTrue(waiting.wait_on(Item(REPO, 1), [2], waiting.CLOSER_PENDING_REASON))
        self.assertEqual(gh.transitions, [("o/r", 1, "waiting")])
        self.assertEqual(gh.issues[("o/r", 1)]["targets"], [("o/r", 2)])
        bg.assert_called_once_with(waiting._recheck_one, Item(REPO, 1), "its already-met wait")

    def test_already_met_dispatch_and_upstream_waits_run_the_closer(self):
        for reason in (waiting.DISPATCH_WAIT_REASON, waiting.UPSTREAM_WAIT_REASON):
            with self.subTest(reason=reason), FakeGitHub({("o/r", 1): {}, ("o/r", 2): {"state": "closed"}}) as gh, \
                    patch("consumer.pool.submit_background") as bg:
                self.assertTrue(waiting.wait_on(Item(REPO, 1), [2], reason))
            self.assertEqual(gh.transitions, [("o/r", 1, "waiting")])
            bg.assert_called_once()

    def test_already_met_own_open_pr_wait_runs_the_post_merge_step(self):
        with FakeGitHub({("o/r", 1): {}, ("o/r", 2): {"state": "closed", "is_pr": True}}) as gh, \
                patch("consumer.waiting._own_prs", return_value=True), \
                patch("consumer.pool.submit_background") as bg:
            self.assertTrue(waiting.wait_on(Item(REPO, 1), [2], waiting.OPEN_PR_REASON))
        self.assertEqual(gh.transitions, [("o/r", 1, "waiting")])
        bg.assert_called_once_with(waiting._recheck_one, Item(REPO, 1), "its already-met wait")

    def test_already_met_pr_wait_is_re_dispatched_never_left_without_state(self):
        with FakeGitHub({("o/r", 1): {"is_pr": True, "labels": []}, ("o/r", 2): {"state": "closed", "is_pr": True}}) as gh, \
                patch("consumer.pool.submit_background", side_effect=_inline), \
                patch("consumer.decide.current_labels", side_effect=lambda r, n: gh.current_labels(r, n)), \
                patch("consumer.waiting._release_pr", return_value="re-dispatched") as release:
            self.assertTrue(waiting.wait_on(Item(REPO, 1, "pr"), [2], "merge order (after #2)"))
        self.assertEqual(gh.transitions, [("o/r", 1, "waiting")])
        self.assertNotIn(("o/r", 1, None), gh.transitions)
        release.assert_called_once()

    def test_already_met_epic_runs_its_completion_check(self):
        with FakeGitHub({("o/r", 1): {"labels": ["epic"]}, ("o/r", 2): {"state": "closed"}}) as gh, \
                patch("consumer.waiting.current_issue_view", return_value=(False, {"waiting", "epic"})), \
                patch("consumer.epic.check_epic_completion", return_value="all 1 milestone(s) closed") as done:
            self.assertTrue(waiting.wait_on(Item(REPO, 1, KIND_EPIC), [2], "milestones of o/r#1"))
        done.assert_called_once_with("o/r", 1)
        self.assertNotIn(("o/r", 1, "ready"), gh.transitions)

    def test_a_generic_issue_wait_with_no_named_step_still_goes_to_ready(self):
        with FakeGitHub({("o/r", 1): {}, ("o/r", 2): {"state": "closed"}}) as gh, \
                patch("consumer.pool.submit_background") as bg:
            self.assertTrue(waiting.wait_on(Item(REPO, 1), [2], "Waiting on a blocker"))
        self.assertEqual(gh.transitions, [("o/r", 1, "ready")])
        bg.assert_not_called()


if __name__ == "__main__":
    unittest.main()
