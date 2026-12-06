"""An open PR never leaves the fleet's hands with no state: a PR sat for hours with no label, no
lease and no wait after the rebaser's merge commit was refused by a pre-commit guard."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from consumer import poll, rebase

R, N, SHA = "o/r", 224, "eb0aec8e"


class RebaserNotPushedTest(unittest.TestCase):
    def test_resolved_but_not_pushed_is_needs_human(self):
        with patch("consumer.rebase.checkout_and_start_merge", return_value=("/w", True)), \
                patch("consumer.rebase.list_conflicted_files", return_value=["a.tf"]), \
                patch("consumer.rebase.install_dependencies", return_value=""), \
                patch("consumer.rebase.env_for", return_value={}), \
                patch("consumer.rebase.pr_owner_input_section", return_value=""), \
                patch("consumer.rebase.build_rebase_brief", return_value="b"), \
                patch("consumer.rebase.run_rebase", return_value=("RESOLVED", "text")), \
                patch("consumer.rebase.finish_merge_and_push", return_value=(False, "git commit failed: core guard")), \
                patch("consumer.rebase.post_comment"), patch("consumer.rebase.cleanup"), \
                patch("consumer.rebase._could_not_resolve") as cnr:
            out = rebase.resolve_conflict(R, N, "fleet/issue-180", "dev", "t")
        cnr.assert_called_once()
        self.assertIn("core guard", cnr.call_args.args[2])
        self.assertIn("needs-human", out)


ARGS = (R, N, SHA, "fleet/issue-180", "t", "b", "dev", "c", False)


class NoDeadEndTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state = patch("consumer.poll.lease.state_dir", return_value=Path(tmp.name))
        state.start()
        self.addCleanup(state.stop)

    def guard(self, reads, rerun=None):
        with patch("consumer.poll.fetch_pr", side_effect=reads), \
                patch("consumer.poll.pool.deferred_on_this_thread", return_value=False), \
                patch("consumer.poll._dispatch_pr", side_effect=rerun) as again, \
                patch("consumer.decide.needs_human") as person, \
                patch("consumer.retry.fault", return_value=True) as hold:  # the fleet's fault gap, never a person
            poll._no_dead_end(R, N, SHA, "test", ARGS)
        person.assert_not_called()
        return hold, again

    STATELESS = {"state": "OPEN", "headRefOid": SHA, "labels": []}

    def test_still_stateless_after_one_more_run_is_held(self):
        hold, again = self.guard([self.STATELESS, self.STATELESS])
        again.assert_called_once_with(*ARGS)
        hold.assert_called_once()
        self.assertEqual(hold.call_args.args[0], poll.Item(R, N, "pr"))
        self.assertIn("no state", hold.call_args.args[1])

    def test_one_more_run_that_moves_it_holds_nothing(self):
        # e.g. a merge-order wait met at once
        after = {"state": "OPEN", "headRefOid": SHA, "labels": [{"name": "waiting"}]}
        hold, again = self.guard([self.STATELESS, after])
        again.assert_called_once()
        hold.assert_not_called()

    def test_a_pr_in_a_state_is_left_alone(self):
        cases = {
            "waiting": {"state": "OPEN", "headRefOid": SHA, "labels": [{"name": "waiting"}]},
            "held": {"state": "OPEN", "headRefOid": SHA, "labels": [{"name": "needs-human"}]},
            "merged": {"state": "MERGED", "headRefOid": SHA, "labels": []},
        }
        for name, pr in cases.items():
            with self.subTest(name):
                hold, again = self.guard([pr])
                again.assert_not_called()
                hold.assert_not_called()

    def test_stateless_at_a_new_head_is_run_at_that_head(self):
        """The run pushed (a builder fix) and the push's event came while this lease was held, so it was recorded
        and then dropped: PRs sat with
        no state at the fixed head while its check suite re-checked only waiting PRs."""
        new = {"state": "OPEN", "headRefOid": "f00", "labels": []}
        waiting = {"state": "OPEN", "headRefOid": "f00", "labels": [{"name": "waiting"}]}
        hold, again = self.guard([new, waiting])
        again.assert_called_once_with(R, N, "f00", *ARGS[3:])
        hold.assert_not_called()

    def test_a_push_not_yet_reflected_is_run_at_its_head_once_it_shows(self):
        new = {"state": "OPEN", "headRefOid": "f00", "labels": []}
        waiting = {"state": "OPEN", "headRefOid": "f00", "labels": [{"name": "waiting"}]}
        hold, again = self.guard([self.STATELESS, new, waiting])
        self.assertEqual([c.args[2] for c in again.call_args_list], [SHA, "f00"])
        hold.assert_not_called()

    def test_still_stateless_at_the_new_head_after_its_run_is_held(self):
        new = {"state": "OPEN", "headRefOid": "f00", "labels": []}
        hold, again = self.guard([new, new])
        again.assert_called_once()
        hold.assert_called_once()

    def test_runs_are_bounded_when_every_run_pushes_again(self):
        heads = [{"state": "OPEN", "headRefOid": h, "labels": []} for h in ("a1", "a2", "a3", "a4", "a5")]
        hold, again = self.guard(heads)
        self.assertEqual(again.call_count, poll.NO_DEAD_END_RUNS)
        hold.assert_called_once()

    def test_a_re_check_the_guard_run_asked_for_is_run_not_held(self):
        """The guard's own run hit a wait met at once (CI finished between two reads): the release called
        redispatch_pr(), which found this thread's lease and recorded a re-check. The guard used to see the same head,
        ignore the record and hold the PR as NO_STATE."""
        runs = []

        def run(*args):
            runs.append(args)
            if len(runs) == 1:
                poll._record_recheck(ARGS)  # what redispatch_pr() does when the lease is this thread's

        moved = {"state": "OPEN", "headRefOid": SHA, "labels": [{"name": "waiting"}]}
        hold, again = self.guard([self.STATELESS, self.STATELESS, moved], rerun=run)
        self.assertEqual(again.call_count, 2)
        hold.assert_not_called()
        self.assertIsNone(poll._take_recheck(R, N))

    def test_a_re_check_asked_for_on_every_run_is_still_bounded(self):
        def run(*args):
            poll._record_recheck(ARGS)

        hold, again = self.guard([self.STATELESS] * 10, rerun=run)
        self.assertEqual(again.call_count, poll.NO_DEAD_END_RUNS)
        hold.assert_called_once()

    def test_a_deferred_dispatch_is_left_for_its_redelivery(self):
        with patch("consumer.poll.fetch_pr") as fetch, \
                patch("consumer.poll.pool.deferred_on_this_thread", return_value=True), \
                patch("consumer.decide.needs_human") as hold:
            poll._no_dead_end(R, N, SHA, "test", ARGS)
        hold.assert_not_called()
        fetch.assert_not_called()

    def test_dispatch_pr_runs_the_guard_after_the_work(self):
        with patch("consumer.poll._dispatch_pr", return_value="SURVIVES") as work, \
                patch("consumer.poll._no_dead_end") as guard:
            poll.dispatch_pr(R, N, SHA, "fleet/issue-180", "t", "b", "dev", context="c")
        work.assert_called_once()
        self.assertEqual(guard.call_args.args[:4], (R, N, SHA, "c"))


if __name__ == "__main__":
    unittest.main()
