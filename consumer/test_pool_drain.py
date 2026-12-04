import io
import threading
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from consumer import pool, self_deploy


class DrainDefersNewWorkTests(unittest.TestCase):
    def setUp(self):
        self.d = pool.Dispatcher(2)
        pool.set_dispatcher(self.d)
        self.addCleanup(pool.set_dispatcher, None)

    def _finisher(self, ran):
        def claim_next_ready(repo, **kw):
            ran.append(repo)
        gate = threading.Event()

        def handler():
            gate.wait(5)
            pool.submit_background(claim_next_ready, "o/r", context="transition")  # outcome wrote ready
        return handler, gate

    def _run(self, restart):
        ran = []
        handler, gate = self._finisher(ran)
        out = io.StringIO()
        with patch.object(self_deploy, "restart_requested", return_value=restart), redirect_stdout(out):
            self.d.submit(handler)
            gate.set()
            with self.d.cond:
                while self.d.inflight:
                    self.d.cond.wait(1)
            self.d.drain()
        return ran, out.getvalue()

    def test_restart_defers_handoff_and_idles(self):
        from consumer.poll import _wait_idle
        ran, out = self._run(True)
        self.assertEqual(ran, [])
        self.assertEqual(out.count("deferred new work claim_next_ready"), 1)
        self.assertEqual(self.d.inflight, 0)
        _wait_idle(self.d)  # returns immediately

    def test_no_restart_still_submits(self):
        ran, out = self._run(False)
        self.assertEqual(ran, ["o/r"])
        self.assertNotIn("deferred", out)


if __name__ == "__main__":
    unittest.main()
