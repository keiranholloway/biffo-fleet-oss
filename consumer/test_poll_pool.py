import os
import sys
import threading
import time
import types
import unittest
from unittest import mock

from consumer import poll


# A write to `ready` reads the labels first (a no-op write dispatches nothing), and the pre-claim
# re-triage reads them and spends the budget: none of that reaches gh or the record in these tests.
_LABEL_PATCHES = [mock.patch("consumer.transition._labels_of", return_value=set()),
                  mock.patch("consumer.poll.current_issue_labels", return_value={"ready"}),
                  mock.patch("consumer.budget.allow", return_value=True)]


def _start_label_patches():
    for p in _LABEL_PATCHES:
        p.start()
        globals().setdefault("_started", []).append(p)


def _stop_label_patches():
    for p in globals().pop("_started", []):
        p.stop()



def setUpModule():
    _start_label_patches()


def tearDownModule():
    _stop_label_patches()


class Stop(BaseException):
    pass


class FakeSqs:
    def __init__(self, n):
        self.n = n
        self.calls = 0
        self.kwargs = None
        self.deleted = []
        self.lock = threading.Lock()

    def receive_message(self, **kw):
        self.calls += 1
        if self.calls > 1:
            raise Stop()
        self.kwargs = kw
        return {"Messages": [{"Body": str(i), "ReceiptHandle": f"r{i}", "MessageId": str(i)} for i in range(self.n)]}

    def delete_message(self, QueueUrl, ReceiptHandle):
        with self.lock:
            self.deleted.append(ReceiptHandle)


def run_with(sqs, route, conc=None):
    fake_boto = types.SimpleNamespace(client=lambda name: sqs)
    beats = []
    env = {k: v for k, v in os.environ.items() if k != "FLEET_MAX_CONCURRENCY"}
    if conc:
        env["FLEET_MAX_CONCURRENCY"] = conc
    with mock.patch.dict(sys.modules, {"boto3": fake_boto}), \
         mock.patch.object(poll, "route_message", route), \
         mock.patch.object(poll, "touch_heartbeat", lambda: beats.append(1)), \
         mock.patch.object(poll, "_startup_backstop_job"), \
         mock.patch("consumer.edge_deploy.reconcile"), \
         mock.patch("consumer.gh_app.check_installation_permissions"), \
         mock.patch.dict("os.environ", env, clear=True):
        try:
            poll.run("q", "s")
        except Stop:
            pass
    return beats


class PollPoolTest(unittest.TestCase):
    def test_five_concurrent(self):
        sqs = FakeSqs(5)
        start = time.time()
        beats = run_with(sqs, lambda s, b, a: time.sleep(1))
        self.assertLess(time.time() - start, 2.5)
        self.assertEqual(sqs.kwargs["MaxNumberOfMessages"], 10)  # intake always reads
        self.assertEqual(len(sqs.deleted), 5)
        self.assertLess(len(beats), 5)  # per loop cycle, not per message

    def test_bounded_and_isolated(self):
        sqs = FakeSqs(4)
        def route(s, b, a):
            if b == "0":
                raise RuntimeError("boom")
            with poll.pool.agent_slot():  # only agents are bounded by FLEET_MAX_CONCURRENCY
                time.sleep(0.5)
        start = time.time()
        run_with(sqs, route, "2")
        self.assertGreaterEqual(time.time() - start, 0.9)
        self.assertEqual(sorted(sqs.deleted), ["r0", "r1", "r2", "r3"])


class ContinuousDispatchTest(unittest.TestCase):
    def _run(self, sqs, route, extra=()):
        fake_boto = types.SimpleNamespace(client=lambda name: sqs)
        env = {"FLEET_MAX_CONCURRENCY": "3", "FLEET_VISIBILITY_EXTEND_SECONDS": "0.05"}
        with mock.patch.dict(sys.modules, {"boto3": fake_boto}), \
             mock.patch.object(poll, "route_message", route), \
             mock.patch.object(poll, "touch_heartbeat", lambda: None), \
             mock.patch.object(poll, "_startup_backstop_job"), \
             mock.patch("consumer.edge_deploy.reconcile"), \
             mock.patch("consumer.gh_app.check_installation_permissions"), \
             mock.patch.dict("os.environ", env):
            try:
                poll.run("q", "s")
            except Stop:
                pass

    def test_receives_again_while_long_handler_runs_and_extends_visibility(self):
        release = threading.Event()
        state = {"long_done": False, "received_before_done": False, "ext": 0}

        class Sqs(FakeSqs):
            def receive_message(self, **kw):
                self.calls += 1
                self.kwargs_all = getattr(self, "kwargs_all", []) + [kw]
                if self.calls == 1:
                    return {"Messages": [{"Body": "long", "ReceiptHandle": "L", "MessageId": "L"}]}
                if self.calls == 2:
                    state["received_before_done"] = not state["long_done"]
                    time.sleep(0.3)  # let the visibility extender fire
                    release.set()
                    return {"Messages": []}
                raise Stop()

            def change_message_visibility(self, **kw):
                if not state["long_done"]:
                    state["ext"] += 1

        sqs = Sqs(1)

        def route(s, b, a):
            release.wait(5)
            state["long_done"] = True

        self._run(sqs, route)
        self.assertTrue(state["received_before_done"])
        self.assertEqual(sqs.kwargs_all[1]["MaxNumberOfMessages"], 10)
        self.assertGreaterEqual(state["ext"], 1)
        self.assertEqual(sqs.deleted, ["L"])

    def test_drain_waits_for_inflight(self):
        done = []

        class Sqs(FakeSqs):
            def receive_message(self, **kw):
                self.calls += 1
                if self.calls == 1:
                    return {"Messages": [{"Body": "x", "ReceiptHandle": "x", "MessageId": "x"}]}
                raise Stop()

        sqs = Sqs(1)
        self._run(sqs, lambda s, b, a: (time.sleep(0.4), done.append(1)))
        self.assertEqual(done, [1])
        self.assertEqual(sqs.deleted, ["x"])

    @mock.patch("consumer.budget.triaged_ready", new=lambda *a, **k: False)  # the triage record is read: not triaged
    def test_handoff_is_submitted_as_separate_pool_task(self):
        ran = []
        d = poll.Dispatcher(2)
        with mock.patch("consumer.pool._DISPATCHER", d), \
             mock.patch("consumer.triage.check_ready_for_triage", return_value="READY: labelled ready"), \
             mock.patch("consumer.closure_gaps.fetch_raw_comments", return_value=[]), \
             mock.patch.object(poll, "claim_ready_issue", return_value=True), \
             mock.patch.object(poll, "implement_issue", return_value="PR opened"), \
             mock.patch.object(poll, "claim_next_ready", side_effect=lambda *a, **k: ran.append(threading.current_thread().name)):
            poll.dispatch_issue("o/r", 1, "t", "b", "main")
            d.drain()
        self.assertEqual(len(ran), 1)
        self.assertNotEqual(ran[0], threading.current_thread().name)


if __name__ == "__main__":
    unittest.main()
