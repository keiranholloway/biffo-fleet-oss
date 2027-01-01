"""The resume after a usage-limit pause hands off `ready` issues alongside the `waiting` re-check, as startup does.
It ran the two one after the other, so a `ready` issue waited for every re-check, closer and verifier runs included."""

import threading
import unittest
from datetime import timedelta
from unittest.mock import patch

from consumer import poll, pool, usage_limit
from consumer import test_usage_limit as world

R = world.R


class ResumeWorld(world.PausedDispatcherWorld):
    """The real resume job, both startup jobs and claim_next_ready(); their reads and agent runs are faked."""

    def setUp(self):
        super().setUp()
        pool.take_handoffs()
        self.addCleanup(pool.take_handoffs)
        self.ready, self.waiting = {1}, {2}
        self.claimed = threading.Event()
        for target in ("consumer.waiting.retry_depth_refusals", "consumer.waiting.resume_unplanned_epics",
                       "consumer.verify.reevaluate_unjudged_items", "consumer.waiting.recheck_all_waiting_prs",
                       "consumer.poll._release_answered_items", "consumer.poll.release_stateless_prs"):
            self.patched(target, return_value=[])
        self.patched("consumer.merge_order.startup_pass", return_value="")
        self.patched("consumer.toolchain.startup_check")
        self.reroute = self.patched("consumer.precondition.reroute_needs_human")
        self.patched("consumer.poll.load_enabled_repos", return_value={R})
        self.patched("consumer.poll._ready_issues_oldest_first",
                     side_effect=lambda repo: [{"number": n, "title": "t"} for n in sorted(self.ready)])
        self.patched("consumer.intake.may_work_issue", return_value=True)
        self.patched("consumer.poll.repo_at_capacity", return_value=False)
        self.patched("consumer.poll._default_branch", return_value="main")
        self.dispatch = self.patched("consumer.poll.dispatch_issue", side_effect=self.claim)
        self.recheck = self.patched("consumer.waiting.recheck_all_waiting", side_effect=self.release_waiting)

    def claim(self, repo, number, *args, **kwargs):
        self.ready.discard(number)
        self.claimed.set()
        return "claimed"

    def release_waiting(self):
        self.waiting.clear()
        return []

    def blocked(self):
        """(started, gate, fn): fn() sets `started` and returns once `gate` is set."""
        started, gate = threading.Event(), threading.Event()
        self.addCleanup(gate.set)

        def fn(*args, **kwargs):
            started.set()
            gate.wait(10)
            return []

        return started, gate, fn

    def submit_resume(self):
        self.dispatcher.submit(poll._usage_limit_resume_job, [])

    def idle(self, timeout=10):
        return poll._wait_idle(self.dispatcher, timeout)


class ResumeSideBySideTest(ResumeWorld):
    def test_a_ready_issue_is_claimed_while_a_waiting_re_check_is_blocked(self):
        started, gate, self.recheck.side_effect = self.blocked()
        self.submit_resume()
        self.assertTrue(started.wait(5))
        self.assertTrue(self.claimed.wait(5), "the ready issue waited for the waiting re-check")
        self.assertFalse(gate.is_set())
        self.reroute.assert_not_called()
        gate.set()
        self.assertTrue(self.idle())
        self.reroute.assert_called_once()

    def test_an_error_in_the_waiting_job_leaves_the_backstop_running(self):
        with patch("consumer.poll._startup_waiting_job", side_effect=RuntimeError("boom")), \
                patch("threading.excepthook") as raised:
            self.submit_resume()
            self.assertTrue(self.idle())
        raised.assert_called_once()
        self.assertEqual(self.ready, set())
        self.reroute.assert_called_once()

    def test_an_error_in_the_backstop_job_leaves_the_waiting_re_check_running(self):
        with patch("consumer.poll._startup_backstop_job", side_effect=RuntimeError("boom")), \
                patch("threading.excepthook") as raised:
            self.submit_resume()
            self.assertTrue(self.idle())
        raised.assert_called_once()
        self.assertEqual(self.waiting, set())
        self.reroute.assert_called_once()

    def test_a_drain_waits_for_both_jobs(self):
        for job in ("consumer.poll._startup_waiting_job", "consumer.poll._startup_backstop_job"):
            with self.subTest(job=job):
                started, gate, fn = self.blocked()
                with patch(job, side_effect=fn):
                    self.submit_resume()
                    self.assertTrue(started.wait(5))
                    self.assertFalse(self.idle(0.5))
                    gate.set()
                    self.assertTrue(self.idle())

    def test_a_second_pause_during_the_resume_loses_no_ready_or_waiting_item(self):
        paused = threading.Event()

        def recheck():
            self.pause(timedelta(hours=1), world.utc(2026, 12, 3, 20, 53))
            paused.set()
            pool.defer("usage limit", pool.UsageLimited)

        def claim(*args, **kwargs):
            paused.wait(5)
            pool.defer("usage limit", pool.UsageLimited)

        self.recheck.side_effect, self.dispatch.side_effect = recheck, claim
        self.submit_resume()
        self.assertTrue(self.idle())
        self.assertEqual((self.ready, self.waiting), ({1}, {2}))
        self.assertTrue(pool.handoffs_pending())

        self.recheck.side_effect, self.dispatch.side_effect = self.release_waiting, self.claim
        self.clock.return_value = world.utc(2026, 12, 3, 22, 0)
        self.assertTrue(poll.resume_after_usage_limit(self.dispatcher))
        self.assertTrue(self.idle())
        self.assertEqual((self.ready, self.waiting), (set(), set()))
        self.assertFalse(usage_limit.holds())


class CheckPassHandoffTest(world.StateDir):
    def test_deferred_hand_offs_run_before_the_re_checks(self):
        order = []
        self.patched("time.sleep", side_effect=[None, world.StopLoop()])
        self.patched("consumer.fleet_metrics.start_publish_if_due")
        self.patched("consumer.usage_limit.publish_status")
        self.patched("consumer.waiting.check_pass", side_effect=lambda: order.append("re-checks") or [])
        self.patched("consumer.poll.retry_deferred_handoffs", side_effect=lambda: order.append("hand-offs") or [])
        for target in ("consumer.poll.release_approved_bounds_prs", "consumer.poll.release_rejected_prs",
                       "consumer.liveness.scan", "consumer.held_list.update"):
            self.patched(target, return_value=[])
        with self.assertRaises(world.StopLoop):
            poll._check_pass_loop()
        self.assertEqual(order, ["hand-offs", "re-checks"])


if __name__ == "__main__":
    unittest.main()
