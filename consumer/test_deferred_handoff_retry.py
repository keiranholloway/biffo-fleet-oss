"""A dispatch deferred at the implementer's agent start (no disk headroom) is run once headroom returns: the claim
goes back to `ready`, and a hand-off with no message behind it is retried by the check pass. The issue was left at
`fleet-in-progress`, or at `ready` with nothing to take it."""

import json
import subprocess
import unittest
from unittest.mock import patch

from consumer import poll, pool, usage_limit
from consumer import test_usage_limit as world
from consumer.transition import Item, transition

R, N = world.R, world.N
BODY = "### Done-when\n- [ ] Add the function and its unit test"


class ListingGh(world.FakeGh):
    """FakeGh whose `ready` listing holds the issue while it carries `ready`."""

    def __call__(self, args, *a, **k):
        args = [str(x) for x in args]
        if args[:3] == ["gh", "issue", "list"] and "ready" in args and "ready" in self.labels:
            row = {"number": N, "title": "A thing", "body": BODY, "createdAt": "2026-12-01", "labels": []}
            return subprocess.CompletedProcess(args, 0, json.dumps([row]), "")
        return super().__call__(args, *a, **k)


class DeferredHandoffTest(world.PausedDispatcherWorld):
    def setUp(self):
        super().setUp()
        pool.take_handoffs()
        self.addCleanup(pool.take_handoffs)
        self.headroom = self.patched("consumer.tmp_hygiene.guard_dispatch", return_value=False)
        for target, value in (("consumer.liveness.is_liveness_issue", False),
                              ("consumer.closure_gaps.fetch_requeued_gaps", ["gap"]),
                              ("consumer.live_done_when.needs_live_retriage", False)):
            self.patched(target, return_value=value)

    def idle(self):
        self.assertTrue(poll._wait_idle(self.dispatcher, 10))

    def retry(self):
        submitted = poll.retry_deferred_handoffs()
        self.idle()
        return submitted

    def assert_waits_at_ready(self):
        self.assertEqual(self.ran, [])
        self.assertEqual(self.gh.labels, {"ready"})

    def test_a_deferred_message_releases_the_claim_and_its_redelivery_runs_the_implementer(self):
        self.gh = world.FakeGh(["ready"])
        with self.assertRaises(pool.AgentDeferred):
            poll.dispatch_issue(R, N, "A thing", BODY, "main", handoff=False)
        self.assert_waits_at_ready()

        pool.clear_deferred()
        self.headroom.return_value = True
        with self.assertRaises(pool.UsageLimited):  # the agent started; the fake world's run ends on the limit
            poll.dispatch_issue(R, N, "A thing", BODY, "main", handoff=False)
        self.assertEqual(self.ran, ["implementer"])

    def test_a_deferred_ready_handoff_is_retried_once_headroom_returns(self):
        self.gh = world.FakeGh(["needs-human"])
        self.assertTrue(transition(Item(R, N), "ready"))
        self.idle()
        self.assert_waits_at_ready()

        self.assertEqual(self.retry(), [])  # still short: nothing is claimed, and it stays recorded
        self.assert_waits_at_ready()
        self.headroom.return_value = True
        self.assertEqual(self.retry(), [f"{R}#{N}"])
        self.assertEqual(self.ran, ["implementer"])

    def test_a_deferred_queue_handoff_is_retried(self):
        self.gh = ListingGh(["ready"])
        self.assertIsNone(poll.claim_next_ready(R, context="startup"))
        self.idle()
        self.assert_waits_at_ready()

        self.headroom.return_value = True
        self.assertEqual(self.retry(), [R])
        self.assertEqual(self.ran, ["implementer"])

    def test_a_claim_release_that_fails_keeps_the_deferral_and_records_the_handoff(self):
        self.gh = world.FakeGh(["ready"])
        real = poll.transition

        def fail_release(item, state, *args, **kwargs):
            if kwargs.get("handoff") is False:
                raise RuntimeError("no token")
            return real(item, state, *args, **kwargs)

        self.patched("consumer.poll.transition", side_effect=fail_release)
        self.assertIsNone(poll.claim_next_ready(R, only=N))
        self.assertTrue(pool.handoffs_pending())

    def test_an_issue_no_longer_ready_is_not_dispatched_again(self):
        self.gh = world.FakeGh(["waiting"])
        pool.remember_handoff(R, N)
        self.headroom.return_value = True
        self.assertEqual(self.retry(), [])
        self.assertEqual(self.ran, [])
        self.assertFalse(pool.handoffs_pending())

    def test_the_check_pass_runs_the_retry(self):
        self.patched("time.sleep", side_effect=[None, world.StopLoop()])
        self.patched("consumer.fleet_metrics.start_publish_if_due")
        self.patched("consumer.waiting.check_pass", return_value=[])
        self.patched("consumer.poll.release_approved_bounds_prs", return_value=[])
        self.patched("consumer.liveness.scan", return_value="")
        with patch("consumer.poll.retry_deferred_handoffs", return_value=[]) as retried, \
                patch.object(usage_limit, "publish_status"):
            with self.assertRaises(world.StopLoop):
                poll._check_pass_loop()
        retried.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
