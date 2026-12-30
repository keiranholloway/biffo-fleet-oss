"""The check pass acts on an owner's approval of a `needs-human` bounds PR: a review is not an event the fleet
handles, so nothing else would."""
import unittest
from unittest.mock import patch

from consumer import poll
from consumer.reads import COULD_NOT_READ
from consumer.test_decide import _diff

ROW = {"number": 7, "headRefOid": "a" * 40}


class ReleaseApprovedBoundsPrsTest(unittest.TestCase):
    def setUp(self):
        self.listed = self._patch("consumer.waiting._gh_json", return_value=[ROW])
        self._patch("consumer.poll.load_enabled_repos", return_value=["o/r"])
        self.approval = self._patch("consumer.decide.owner_approval", return_value="42")
        self.diff = self._patch("consumer.decide.pr_diff", return_value=_diff("fleet-bounds.yml", "+new"))
        self.held = self._patch("consumer.lease.held_since", return_value=None)
        self.begin = self._patch("consumer.budget.begin_release", return_value=True)
        self.finish = self._patch("consumer.budget.finish_release")
        self.dispatch = self._patch("consumer.poll.redispatch_pr", return_value="SURVIVES")
        self.ended = self._patch("consumer.poll._release_ended", return_value=True)

    def _patch(self, target, **kw):
        patcher = patch(target, **kw)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_an_approved_needs_human_bounds_pr_is_dispatched_once_per_review(self):
        self.assertEqual(poll.release_approved_bounds_prs(), ["o/r#7: SURVIVES"])
        self.assertIn("needs-human", self.listed.call_args.args[1])
        self.approval.assert_called_once_with("o/r", 7, ROW["headRefOid"])
        self.dispatch.assert_called_once()
        self.assertEqual(self.begin.call_args.args[1], "bounds-approval:42")
        self.finish.assert_called_once()
        self.begin.return_value = False  # the same review, on the next pass
        self.assertEqual(poll.release_approved_bounds_prs(), [])
        self.dispatch.assert_called_once()

    def test_nothing_is_dispatched_without_an_approved_readable_bounds_diff(self):
        for mock, value in ((self.approval, ""), (self.approval, COULD_NOT_READ), (self.diff, None),
                            (self.diff, _diff("x", "+new")), (self.held, "since")):
            with self.subTest(value=value):
                before, mock.return_value = mock.return_value, value
                self.assertEqual(poll.release_approved_bounds_prs(), [])
                mock.return_value = before
        self.begin.assert_not_called()
        self.dispatch.assert_not_called()

    def test_a_cut_off_dispatch_is_left_for_the_next_pass(self):
        self.ended.return_value = False
        poll.release_approved_bounds_prs()
        self.finish.assert_not_called()

    def test_a_pr_that_cannot_be_read_at_dispatch_is_left_for_the_next_pass(self):
        self.dispatch.return_value = COULD_NOT_READ
        self.assertEqual(poll.release_approved_bounds_prs(), ["o/r#7: could not be read"])
        self.finish.assert_not_called()

    def test_the_check_pass_runs_it(self):
        class Stop(Exception):
            pass

        with patch("consumer.poll.time.sleep", side_effect=[None, Stop()]), \
                patch("consumer.waiting.check_pass", return_value=[]), \
                patch("consumer.liveness.scan", return_value="ok"), \
                patch("consumer.usage_limit.publish_status"), \
                patch("consumer.fleet_metrics.start_publish_if_due"), self.assertRaises(Stop):
            poll._check_pass_loop()
        self.dispatch.assert_called_once()


if __name__ == "__main__":
    unittest.main()
