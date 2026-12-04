"""A met wait never ends at needs-human as "waiting REFUSED: … no condition that can resolve".

Two live paths, both left an item labelled `waiting` with an empty record, which the startup re-check refused:

* issues waiting only on checks. When the checks were met, _next_step() dropped
  them before running the closer; the poller was draining, so the closer was deferred and the record stayed empty.
* a PR: a check suite completed while the PR's lease was held. The event's
  release cleared the PR's label and record; the holder's own wait_on() then re-applied `waiting` over the cleared
  record, and the holder dropped the recorded re-check as a duplicate for the head it had just run.
"""
import unittest
from unittest.mock import patch

from consumer import lease, poll, pool, waiting
from consumer.transition import Item

ISSUE = Item("o/r", 1493)
PR = Item("o/r", 313, "pr")
CHECK = ("workflow_succeeded", ("o/r", "ci.yml", "a" * 40))


class DeferredStepKeepsItsChecksTest(unittest.TestCase):
    def test_a_deferred_step_puts_back_the_checks_it_waited_on(self):
        rec = {"targets": [], "checks": [CHECK], "reason": waiting.CLOSER_PENDING_REASON}
        writes = []

        def step():
            raise pool.AgentDeferred("self-deploy draining")

        with patch("consumer.waiting.find_record", return_value=(11, rec)), \
                patch("consumer.waiting._write_record",
                      side_effect=lambda item, cid, targets, reason, **extras: writes.append(extras) or True), \
                patch("consumer.waiting.current_issue_view", return_value=(False, {"waiting"})), \
                patch("consumer.waiting._clear") as clear:
            out = waiting._next_step(ISSUE, rec, step)
        self.assertIn("deferred", out)
        self.assertEqual(writes[-1].get("checks"), [CHECK])  # the record ends with its checks, not empty
        clear.assert_not_called()


class StartupRecheckOfAMetWaitTest(unittest.TestCase):
    def _revalidate(self, item, rec):
        refused = []
        with patch("consumer.waiting.find_record", return_value=(11, rec)), \
                patch("consumer.transition._labels_of", return_value={"waiting"}), \
                patch("consumer.waiting._refuse", side_effect=lambda i, why: refused.append(why)), \
                patch("consumer.waiting.recheck", return_value="closure re-run: CLOSE") as recheck:
            out = waiting._revalidate(item)
        return out, refused, recheck

    def test_an_issue_whose_met_checks_were_dropped_runs_its_next_step(self):
        out, refused, recheck = self._revalidate(ISSUE, {"targets": [], "reason": waiting.CLOSER_PENDING_REASON})
        self.assertEqual(refused, [])
        recheck.assert_called_once_with(ISSUE)
        self.assertIn("closure re-run", out)

    def test_a_pr_whose_wait_was_cleared_is_re_dispatched(self):
        out, refused, recheck = self._revalidate(PR, {"targets": [], "reason": "checks running"})
        self.assertEqual(refused, [])
        recheck.assert_called_once_with(PR)

    def test_an_issue_with_no_next_step_and_nothing_to_wait_on_is_still_refused(self):
        # Released to `ready` it would be implemented again: an empty generic wait still goes to a person.
        out, refused, recheck = self._revalidate(ISSUE, {"targets": [], "reason": "Waiting on other items"})
        self.assertEqual(len(refused), 1)
        recheck.assert_not_called()


class ReleaseWhileTheLeaseIsHeldTest(unittest.TestCase):
    def test_the_release_leaves_the_state_to_the_holder(self):
        with lease.hold(lease.pr_lease(PR.repo, PR.number)) as held:
            self.assertTrue(held)
            with patch("consumer.waiting.transition") as transition, patch("consumer.waiting._clear") as clear, \
                    patch.object(poll, "redispatch_pr", return_value=None) as redispatch:
                out = waiting._release_pr(PR, "delivery x")
        transition.assert_not_called()  # `waiting` and its record stay for the holder
        clear.assert_not_called()
        redispatch.assert_called_once()
        self.assertIn("re-dispatched", out)

    def test_with_no_holder_the_release_clears_then_dispatches(self):
        with patch("consumer.waiting.transition", return_value=True) as transition, \
                patch("consumer.waiting._clear") as clear, \
                patch.object(poll, "redispatch_pr", return_value="SURVIVES"):
            waiting._release_pr(PR, "delivery x")
        transition.assert_called_once_with(PR, None)
        clear.assert_called_once()


class HolderRunsAMetWaitAgainTest(unittest.TestCase):
    def test_a_recorded_re_check_at_the_same_head_runs_when_the_pr_waits_on_a_met_wait(self):
        calls = []

        def fake(repo, pr, sha, *a):
            calls.append(sha)
            if len(calls) == 1:  # mid-run, a check suite completes and its release records a re-check
                self.assertIsNone(poll.dispatch_pr("o/r", pr, sha, "h", "t", None, "main"))
            return "OK"

        met = iter([True, False])
        with patch.object(poll, "_dispatch_pr", side_effect=fake), patch.object(poll, "log", lambda m: None), \
                patch.object(poll, "_stateless_open", return_value=False), \
                patch.object(poll, "_no_dead_end"), \
                patch.object(waiting, "take_met_pr_wait", side_effect=lambda item: next(met), create=True):
            poll.dispatch_pr("o/r", 313, "old", "h", "t", None, "main")
        self.assertEqual(calls, ["old", "old"])

    def test_a_duplicate_for_a_pr_in_an_unmet_state_is_still_dropped(self):
        calls = []

        def fake(repo, pr, sha, *a):
            calls.append(sha)
            if len(calls) == 1:
                poll.dispatch_pr("o/r", pr, sha, "h", "t", None, "main")
            return "OK"

        with patch.object(poll, "_dispatch_pr", side_effect=fake), patch.object(poll, "log", lambda m: None), \
                patch.object(poll, "_stateless_open", return_value=False), \
                patch.object(poll, "_no_dead_end"), \
                patch.object(waiting, "take_met_pr_wait", return_value=False, create=True):
            poll.dispatch_pr("o/r", 313, "old", "h", "t", None, "main")
        self.assertEqual(calls, ["old"])


    def test_a_rerun_that_waits_again_at_the_same_head_is_not_run_a_second_time(self):
        calls = []

        def fake(repo, pr, sha, *a):
            calls.append(sha)
            if len(calls) <= 2:  # each run waits on a met wait, which records another re-dispatch
                self.assertIsNone(poll.dispatch_pr("o/r", pr, sha, "h", "t", None, "main"))
            return "OK"

        taken = []

        def met(item):
            taken.append(1)
            return True

        with patch.object(poll, "_dispatch_pr", side_effect=fake), patch.object(poll, "log", lambda m: None), \
                patch.object(poll, "_stateless_open", return_value=False), \
                patch.object(poll, "_no_dead_end"), \
                patch.object(waiting, "take_met_pr_wait", side_effect=met, create=True):
            poll.dispatch_pr("o/r", 313, "old", "h", "t", None, "main")
        self.assertEqual(calls, ["old", "old"])  # the run, and one re-run: no loop
        self.assertEqual(len(taken), 1)  # the second wait was left in place: the PR stays `waiting`


class TakeMetPrWaitTest(unittest.TestCase):
    def test_a_waiting_pr_whose_wait_is_met_is_cleared_and_taken(self):
        with patch("consumer.decide.current_labels", return_value={"waiting"}), \
                patch("consumer.waiting._pr_wait", return_value=("wait re-check", "")), \
                patch("consumer.waiting.transition", return_value=True) as transition, \
                patch("consumer.waiting._clear") as clear:
            self.assertTrue(waiting.take_met_pr_wait(PR))
        transition.assert_called_once_with(PR, None)
        clear.assert_called_once()

    def test_a_pending_wait_is_not_taken(self):
        with patch("consumer.decide.current_labels", return_value={"waiting"}), \
                patch("consumer.waiting._pr_wait", return_value=(None, "still waiting on x")), \
                patch("consumer.waiting.transition") as transition:
            self.assertFalse(waiting.take_met_pr_wait(PR))
        transition.assert_not_called()

    def test_an_unreadable_pr_is_not_taken_and_never_raises(self):
        with patch("consumer.decide.current_labels", side_effect=RuntimeError("no token")):
            self.assertFalse(waiting.take_met_pr_wait(PR))


if __name__ == "__main__":
    unittest.main()


class FailedReleaseIsRetriedTest(unittest.TestCase):
    def setUp(self):
        waiting._read_retries.clear()
        self.addCleanup(waiting._read_retries.clear)

    def _release(self, *, readable, label_ok):
        rec = {"targets": [], "reason": "checks running", "events": [("check_suite", "abc")]}
        with patch("consumer.waiting.transition", return_value=label_ok) as transition, \
                patch("consumer.waiting.find_record", return_value=(1, rec)), \
                patch("consumer.waiting._clear") as clear, \
                patch("consumer.waiting._write_record", return_value=True) as write, \
                patch.object(poll, "fetch_pr", return_value={"state": "OPEN"} if readable else None), \
                patch.object(poll, "redispatch_pr", return_value=None):
            out = waiting._release_pr(PR, "delivery x")
        return out, clear, transition, write

    def test_an_unreadable_pr_keeps_its_record_and_is_retried_by_the_check_pass(self):
        out, clear, transition, write = self._release(readable=False, label_ok=True)
        write.assert_called_once()  # the record is written back
        self.assertEqual(transition.call_args_list[-1].args, (PR, "waiting"))
        self.assertIn((PR.repo.lower(), PR.number, "pr"), waiting._read_retries)
        with patch("consumer.waiting.load_enabled_repos", return_value=[PR.repo]), \
                patch("consumer.extensions.biffo.core_wait.supersede_stuck_upgrade"), \
                patch("consumer.waiting.waiting_with_checks", return_value=[]), \
                patch("consumer.waiting.recheck", return_value="re-dispatched") as recheck:
            outcomes = waiting.check_pass()
        recheck.assert_called_once_with(Item(PR.repo, PR.number, "pr"))
        self.assertEqual(len(outcomes), 1)

    def test_a_failed_label_write_is_retried(self):
        out, clear, _, _ = self._release(readable=True, label_ok=False)
        clear.assert_not_called()
        self.assertIn((PR.repo.lower(), PR.number, "pr"), waiting._read_retries)


class CheckPassCompletedSuiteTest(unittest.TestCase):
    def _rows(self, rec_body):
        return [{"number": 7, "comments": [{"body": rec_body}]}]

    def _found(self, rec, pending):
        with patch("consumer.waiting._gh_json", return_value=[{"number": 7, "comments": []}]), \
                patch("consumer.waiting.record_from_comments", return_value=rec), \
                patch("consumer.waiting._suite_pending", return_value=pending):
            return waiting.waiting_with_checks("o/r")

    def test_a_pr_waiting_on_a_completed_suite_is_found(self):
        rec = {"targets": [], "reason": "x", "events": [("check_suite", "abc")]}
        found = self._found(rec, pending=False)
        self.assertIn(Item("o/r", 7, "pr"), found)

    def test_a_pr_waiting_on_a_pending_suite_is_not(self):
        rec = {"targets": [], "reason": "x", "events": [("check_suite", "abc")]}
        self.assertEqual(self._found(rec, pending=True), [])

    def test_a_pr_with_an_item_condition_is_swept_too(self):
        rec = {"targets": [("o/r", 9)], "reason": "x", "events": [("check_suite", "abc")]}
        self.assertIn(Item("o/r", 7, "pr"), self._found(rec, pending=False))


class RecordReadFailureReleaseTest(unittest.TestCase):
    def setUp(self):
        waiting._read_retries.clear()
        self.addCleanup(waiting._read_retries.clear)

    def test_a_failed_record_read_with_an_unreadable_pr_is_retried(self):
        with patch("consumer.waiting.transition", return_value=True) as transition, \
                patch("consumer.waiting.find_record", return_value=(None, None)), \
                patch("consumer.waiting._clear"), \
                patch("consumer.waiting._write_record", return_value=True), \
                patch.object(poll, "fetch_pr", return_value=None), \
                patch.object(poll, "redispatch_pr", return_value=None):
            out = waiting._release_pr(PR, "delivery x")
        self.assertIn("retried by the check pass", out)
        self.assertEqual(transition.call_args_list[-1].args, (PR, "waiting"))
        self.assertIn((PR.repo.lower(), PR.number, "pr"), waiting._read_retries)

    def test_recheck_pr_drops_the_retry_of_a_pr_that_no_longer_waits(self):
        waiting._read_retries[(PR.repo.lower(), PR.number, "pr")] = 2
        with patch("consumer.decide.current_labels", return_value=["ready"]):
            self.assertEqual(waiting.recheck_pr(PR), "not waiting")
        self.assertNotIn((PR.repo.lower(), PR.number, "pr"), waiting._read_retries)
