"""A target's change releases its waiters at once, each as its own task: the handler never blocks on them.

A PR merged. Its closed-event handler re-checked its waiters in sequence,
each running to the end of its agent work: one went first and its rebaser ran, while another (first in the merge
order, its checks failed) waited behind it in the same loop with agent slots free.
"""
import threading
import unittest
from unittest.mock import patch

from consumer import pool, waiting
from consumer.pool import Dispatcher

R = "o/r"


class RecheckWaitersAsyncTest(unittest.TestCase):
    def setUp(self):
        self.d = Dispatcher(8)
        pool.set_dispatcher(self.d)
        self.addCleanup(pool.set_dispatcher, None)
        self.logged = []
        for p in (patch("consumer.waiting.load_enabled_repos", return_value=[R]),
                  patch("consumer.waiting._open_waiting", return_value=[(5, [(R, 9)])]),
                  patch("consumer.waiting._open_waiting_prs", return_value=[(6, [(R, 9)], []), (7, [(R, 9)], [])]),
                  patch("consumer.waiting.log", side_effect=self.logged.append)):
            p.start()
            self.addCleanup(p.stop)

    def wait_idle(self):
        with self.d.cond:
            self.d.cond.wait_for(lambda: self.d.inflight == 0, timeout=5)

    def test_waiters_run_at_the_same_time_and_the_caller_does_not_wait(self):
        all_three = threading.Barrier(4, timeout=5)

        def recheck(item):
            all_three.wait()  # passes only once all three waiters are running together
            return "released"

        with patch("consumer.waiting.recheck", side_effect=recheck) as rc:
            out = waiting.recheck_waiters(R, 9)  # returns while all three are still running
            self.assertEqual(sorted(out), ["o/r#5: queued", "o/r#6: queued", "o/r#7: queued"])
            all_three.wait()
            self.wait_idle()
        self.assertEqual(rc.call_count, 3)
        self.assertEqual(sorted(l for l in self.logged if "re-checked" in l), [
            "waiting: o/r#5 re-checked (o/r#9 changed): released",
            "waiting: o/r#6 re-checked (o/r#9 changed): released",
            "waiting: o/r#7 re-checked (o/r#9 changed): released"])

    def test_one_failing_waiter_does_not_stop_the_others(self):
        def recheck(item):
            if item.number == 6:
                raise RuntimeError("rate limit")
            return "released"

        with patch("consumer.waiting.recheck", side_effect=recheck) as rc:
            waiting.recheck_waiters(R, 9)
            self.wait_idle()
        self.assertEqual(rc.call_count, 3)
        self.assertEqual(waiting._rechecking, set())

    def test_a_waiter_still_running_is_not_queued_again(self):
        release = threading.Event()
        with patch("consumer.waiting.recheck", side_effect=lambda item: release.wait(5) and "released") as rc:
            waiting.recheck_waiters(R, 9)
            again = waiting.recheck_waiters(R, 9)
            self.assertEqual(sorted(again), ["o/r#5: already being re-checked", "o/r#6: already being re-checked",
                                             "o/r#7: already being re-checked"])
            release.set()
            self.wait_idle()
        self.assertEqual(rc.call_count, 3)


if __name__ == "__main__":
    unittest.main()
