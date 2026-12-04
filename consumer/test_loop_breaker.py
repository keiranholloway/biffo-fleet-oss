"""The loop breaker (a same-head re-dispatch loop goes to needs-human) and the drain's time limit."""
import io
import sys
import threading
import time
import types
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from unittest import mock

from consumer import loop_breaker, poll, pool, self_deploy


class LoopBreakerTests(unittest.TestCase):
    def setUp(self):
        loop_breaker.reset()

    def _run(self, heads, progress=None):
        with mock.patch("consumer.budget.latest_progress", return_value=progress):
            return [loop_breaker.tripped("o/r", 7, "pr", h, now=1000.0 + i) for i, h in enumerate(heads)]

    def test_trips_past_threshold(self):
        got = self._run(["aaa"] * (loop_breaker.MAX_DISPATCHES + 2))
        self.assertEqual(got[loop_breaker.MAX_DISPATCHES - 1], None)
        self.assertEqual(got[loop_breaker.MAX_DISPATCHES], loop_breaker.MAX_DISPATCHES + 1)

    def test_new_head_resets(self):
        got = self._run(["aaa"] * loop_breaker.MAX_DISPATCHES + ["bbb"] + ["aaa"])
        self.assertEqual(set(got), {None})

    def test_owner_comment_resets(self):
        progress = datetime.fromtimestamp(1500.0, timezone.utc)
        got = self._run(["aaa"] * (loop_breaker.MAX_DISPATCHES + 3), progress=progress)
        self.assertEqual(set(got), {None})

    def test_old_dispatches_leave_the_window(self):
        for i in range(loop_breaker.MAX_DISPATCHES):
            loop_breaker.count("o/r", 7, "pr", "aaa", now=float(i))
        self.assertEqual(loop_breaker.count("o/r", 7, "pr", "aaa", now=loop_breaker.WINDOW_SECONDS + 100), 1)

    def test_escalates_with_cause_and_last_decision(self):
        loop_breaker.note_decision("o/r", 7, "pr", "decision: a required status check is not yet satisfied")
        with mock.patch("consumer.escalate.fail", return_value=True) as fail:
            self.assertTrue(loop_breaker.escalate("o/r", 7, "pr", "59329ac1234", 11))
        item, agent, outcome, cause, detail = fail.call_args.args
        self.assertEqual((item.repo, item.number, item.kind), ("o/r", 7, "pr"))
        self.assertEqual(cause, "re-dispatched 11 times at 59329ac1 without progress")
        self.assertIn("a required status check is not yet satisfied", detail)

    def test_dispatch_pr_stops_a_same_head_loop(self):
        ran = []
        args = ("o/r", 7, "abc", "br", "t", "b", "main", "webhook", False)
        with mock.patch.object(poll, "_dispatch_pr", side_effect=lambda *a: ran.append(1)), \
             mock.patch.object(poll, "_take_recheck", return_value=args), \
             mock.patch.object(poll, "_stateless_open", return_value=True), \
             mock.patch.object(poll, "_no_dead_end"), \
             mock.patch("consumer.budget.latest_progress", return_value=None), \
             mock.patch("consumer.escalate.fail", return_value=True) as fail, \
             mock.patch("consumer.lease.hold") as hold:
            hold.return_value.__enter__.return_value = True
            poll.dispatch_pr("o/r", 7, "abc", "br", "t", "b", "main")
        self.assertEqual(len(ran), loop_breaker.MAX_DISPATCHES)
        self.assertEqual(fail.call_count, 1)
        self.assertIn("re-dispatched 11 times at abc", fail.call_args.args[3])


class DrainTimeLimitTests(unittest.TestCase):
    def test_stuck_task_does_not_hold_the_drain(self):
        d = pool.Dispatcher(1)
        stuck = threading.Event()
        self.addCleanup(stuck.set)

        def never_finishes():
            stuck.wait(30)

        d.submit(never_finishes)
        out = io.StringIO()
        start = time.time()
        with redirect_stdout(out):
            drained = poll._wait_idle(d, 0.3)
            d.drain(wait=drained)
        self.assertFalse(drained)
        self.assertLess(time.time() - start, 5)
        self.assertIn("never_finishes", out.getvalue())
        self.assertIn("drain timed out", out.getvalue())

    def test_normal_drain_waits_for_every_task(self):
        d = pool.Dispatcher(2)
        done = []
        for _ in range(2):
            d.submit(lambda: (time.sleep(0.4), done.append(1)))
        self.assertTrue(poll._wait_idle(d, 10))
        self.assertEqual(done, [1, 1])
        d.drain()

    def test_run_exits_after_the_limit_with_work_stuck(self):
        stuck = threading.Event()
        self.addCleanup(stuck.set)
        calls = []

        class Sqs:
            def receive_message(self, **kw):
                calls.append(1)
                return {"Messages": [{"Body": "x", "ReceiptHandle": "x", "MessageId": "x"}]}

            def delete_message(self, **kw):
                pass

            def change_message_visibility(self, **kw):
                pass

        sqs = Sqs()
        exited = []
        out = io.StringIO()
        fake_boto = types.SimpleNamespace(client=lambda name: sqs)
        with mock.patch.dict(sys.modules, {"boto3": fake_boto}), \
             mock.patch.object(poll, "route_message", lambda s, b, a: stuck.wait(30)), \
             mock.patch.object(poll, "touch_heartbeat", lambda: None), \
             mock.patch.object(poll, "_startup_backstop_job"), \
             mock.patch.object(poll, "DRAIN_TIMEOUT_SECONDS", 0.5), \
             mock.patch.object(poll, "_hard_exit", side_effect=exited.append), \
             mock.patch.object(self_deploy, "restart_requested", side_effect=lambda: bool(calls)), \
             mock.patch("consumer.edge_deploy.reconcile"), \
             mock.patch("consumer.gh_app.check_installation_permissions"), \
             redirect_stdout(out):
            poll.run("q", "s")
        self.assertEqual(exited, [0])
        self.assertIn("drain timed out", out.getvalue())


if __name__ == "__main__":
    unittest.main()
