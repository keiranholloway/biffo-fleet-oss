"""A deferral from the loop breaker's decider is not a failed park: it propagates, a claimed issue goes back to `ready`
and the message is left for redelivery. It was swallowed, leaving the issue at `fleet-in-progress` with no holder."""

import hashlib
import unittest
from unittest.mock import patch

from consumer import loop_breaker, no_verdict, poll, pool, usage_limit
from consumer import test_usage_limit as world

R, N, SHA = world.R, world.N, world.SHA
BODY = "### Done-when\n- [ ] Add the function and its unit test"


class LoopBreakerDeferralTest(world.PausedDispatcherWorld):
    def setUp(self):
        super().setUp()
        no_verdict.reset()  # runs one test counts in memory would hold the next one's decider back
        self.addCleanup(no_verdict.reset)
        self.patched("consumer.escalate.item_context", return_value="c")
        self.output = world.result_json("nothing judged", is_error=False)  # no verdict line
        self.gap = self.patched("consumer.capability_gap.file_capability_gap", return_value=None)

    def fill(self, kind, head, n=loop_breaker.MAX_DISPATCHES):
        for _ in range(n):
            loop_breaker.count(R, N, kind, head)

    def dispatch_looped_issue(self):
        self.gh = world.FakeGh(["ready"])
        self.head = hashlib.sha256(BODY.encode()).hexdigest()[:12]
        self.fill("issue", self.head)
        with (
            patch("consumer.liveness.is_liveness_issue", return_value=False),
            patch("consumer.closure_gaps.fetch_requeued_gaps", return_value=["gap"]),
            patch("consumer.live_done_when.needs_live_retriage", return_value=False),
        ):
            try:
                with self.assertRaises(pool.AgentDeferred) as raised:
                    poll.dispatch_issue(R, N, "A thing", BODY, "main", handoff=False)
            finally:
                self.assertTrue(poll._wait_idle(self.dispatcher, 10))
        return str(raised.exception)

    def assert_claim_put_back(self, runs):
        self.assertEqual(self.ran, ["decider"] * runs)  # no hand-off ran the escalation again
        self.assertTrue(pool.deferred_on_this_thread())  # the message is left for redelivery
        self.assertEqual(self.gh.labels, {"ready"})
        self.assertEqual(self.gh.writes, [])
        self.assertNotIn("failure", self.record.record() or {})
        self.assertFalse(usage_limit.holds())
        # the cut-short dispatch is not counted: the redelivery trips the breaker again, at the same count
        self.assertEqual(loop_breaker.count(R, N, "issue", self.head), loop_breaker.MAX_DISPATCHES + 1)

    def test_a_no_verdict_wait_that_cannot_be_recorded_puts_the_claim_back(self):
        self.assertEqual(self.dispatch_looped_issue(), "no-verdict wait not recorded")
        self.gap.assert_called()
        self.assert_claim_put_back(runs=2)

    def test_a_tmp_guard_deferral_puts_the_claim_back(self):
        self.patched("consumer.tmp_hygiene.guard_dispatch", return_value=False)
        self.assertEqual(self.dispatch_looped_issue(), "disk headroom")
        self.assert_claim_put_back(runs=0)

    def test_a_drain_deferral_puts_the_claim_back(self):
        self.patched("consumer.self_deploy.restart_requested", return_value=True)
        self.assertEqual(self.dispatch_looped_issue(), "self-deploy draining")
        self.assert_claim_put_back(runs=0)

    def dispatch_pr(self):
        pr = {"state": "OPEN", "labels": [], "headRefOid": SHA, "headRefName": "b", "title": "t", "body": ""}
        with patch("consumer.poll.fetch_pr", return_value=pr):
            return poll.dispatch_pr(R, N, SHA, "b", "t", "", "main")

    def test_a_looped_pr_propagates_the_deferral(self):
        self.gh = world.FakeGh([])
        self.fill("pr", SHA)
        with self.assertRaises(pool.AgentDeferred):
            self.dispatch_pr()
        self.assertTrue(pool.deferred_on_this_thread())
        self.assertEqual((self.gh.labels, self.gh.label_adds), (set(), []))

    def test_a_loop_deferred_on_a_recorded_recheck_stops_the_rechecks(self):
        self.gh = world.FakeGh([])
        self.fill("pr", SHA, loop_breaker.MAX_DISPATCHES - 1)
        pending = (R, N, SHA, "b", "t", "", "main", "webhook", False)
        with (
            patch("consumer.poll._dispatch_pr", return_value="ran"),
            patch("consumer.poll._take_recheck", side_effect=[None, pending]),
            patch("consumer.poll._stateless_open", return_value=True),
        ):
            self.assertEqual(self.dispatch_pr(), "ran")
        self.assertEqual(self.ran, ["decider", "decider"])
        self.assertTrue(pool.deferred_on_this_thread())
        self.assertEqual((self.gh.labels, self.gh.label_adds), (set(), []))
        self.assertEqual(loop_breaker.count(R, N, "pr", SHA), loop_breaker.MAX_DISPATCHES + 1)


if __name__ == "__main__":
    unittest.main()
