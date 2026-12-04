"""Batched self-deploy restarts: a green release waits until no agent is running, or the restart window has passed
since the first waiting merge; merges inside the window share one restart."""

import importlib.util
import io
import json
import sys
import tempfile
import threading
import time
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from consumer import config, deploy_gate, poll, pool, self_deploy, verify
from consumer.test_self_deploy import cp, payload

ROOT = Path(__file__).resolve().parent.parent


class Base(unittest.TestCase):
    def setUp(self):
        self._reset()
        self.addCleanup(self._reset)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.state, self.releases, self.link = base / "state", base / "deploy.releases", base / "deploy"
        self.old = self.releases / "old"
        self.old.mkdir(parents=True)
        self.link.symlink_to(self.old)
        self.head = "new1"  # origin's default branch
        self.suite_rc = 0
        self.window = 60 * 60
        for p in (
            mock.patch.object(self_deploy, "DEPLOY_DIR", self.old),
            mock.patch.object(self_deploy, "_git", self._git),
            mock.patch.object(self_deploy, "_file_issue"),
            mock.patch.object(self_deploy.subprocess, "run", lambda *a, **k: cp(self.suite_rc)),
            mock.patch.object(self_deploy, "restart_window_seconds", lambda: self.window),
            mock.patch.dict("os.environ", {"FLEET_STATE_DIR": str(self.state)}),
        ):
            p.start()
            self.addCleanup(p.stop)
        real = self_deploy.request_restart
        self.restarts = mock.patch.object(self_deploy, "request_restart", side_effect=real).start()
        self.addCleanup(mock.patch.stopall)
        self.out = io.StringIO()

    @staticmethod
    def _reset():
        self_deploy._stop.clear()
        self_deploy._deployed_sha = None
        self_deploy._pending_since = None

    def _git(self, *args, cwd=None):
        if args[:2] == ("rev-parse", "HEAD"):
            return cp(out="old\n")
        if args[:2] == ("rev-parse", "--abbrev-ref"):
            return cp(out="main\n")
        if args[0] == "rev-parse":
            return cp(out=self.head + "\n")
        if args[:2] == ("worktree", "add"):
            Path(args[3]).mkdir(parents=True)
        if args[0] == "diff":
            return cp(out="consumer/poll.py\n")
        return cp()

    def merge(self, sha):
        self.head = sha
        with redirect_stdout(self.out):
            return self_deploy.deploy(payload())

    def record(self):
        return json.loads((self.state / self_deploy.PENDING_FILE).read_text())

    def dispatcher(self, size=3):
        d = pool.Dispatcher(size)
        pool.set_dispatcher(d)
        self.addCleanup(pool.set_dispatcher, None)
        self.addCleanup(d.drain)
        return d

    def due(self, now=None):
        with redirect_stdout(self.out):
            if now is None:
                return pool.restart_if_due()
            return self_deploy.restart_if_due(False, now=now)


class BatchingTest(Base):
    def test_three_merges_while_an_agent_runs_cause_one_restart_onto_the_newest(self):
        self.dispatcher()
        with pool.agent_slot():
            for sha in ("new1", "new2", "new3"):
                self.assertEqual(self.merge(sha), "deployed")
                self.assertFalse(self.due())
            self.assertEqual(self.restarts.call_count, 0)
        self.assertTrue(self.due())
        self.assertFalse(self.due())
        self.assertEqual(self.restarts.call_count, 1)
        self.assertEqual((self.record()["new_sha"], self.record()["last_good_sha"]), ("new3", "old"))

    def test_the_window_counts_from_the_first_waiting_merge(self):
        self.dispatcher()
        with pool.agent_slot():
            with mock.patch.object(self_deploy.time, "time", return_value=1000.0):
                self.merge("new1")
            with mock.patch.object(self_deploy.time, "time", return_value=4000.0):
                self.merge("new2")
            self.assertFalse(self.due(now=1000.0 + 3599))
            self.assertTrue(self.due(now=1000.0 + 3600))
        self.assertEqual(self.record()["pending_since"], "1970-01-01T00:16:40Z")
        self.assertIn("pending since 1970-01-01T00:16:40Z", self.out.getvalue())

    def test_restart_at_once_when_no_agent_is_running(self):
        self.dispatcher()
        self.merge("new1")
        self.assertTrue(self_deploy.restart_requested())

    def test_a_running_startup_pass_is_not_idle(self):
        d = self.dispatcher()
        gate = threading.Event()
        self.addCleanup(gate.set)
        d.startup_threads = [threading.Thread(target=gate.wait, daemon=True)]
        d.startup_threads[0].start()
        self.merge("new1")
        self.assertFalse(self_deploy.restart_requested())
        gate.set()
        d.startup_threads[0].join(5)
        self.assertTrue(self.due())

    def test_an_agent_in_another_repo_is_still_dispatched_while_pending(self):
        d = self.dispatcher()
        ran = threading.Event()

        def claim(repo):
            with pool.agent_slot():
                ran.set()

        with pool.agent_slot():
            self.merge("new1")
            self.assertTrue(self_deploy.release_pending())
            with redirect_stdout(self.out):
                pool.submit_background(claim, "example-org/example-crm")
            self.assertTrue(ran.wait(5))
        self.assertEqual(d.deferred_messages, [])
        self.assertNotIn("deferred new work", self.out.getvalue())

    def test_window_zero_restarts_after_each_merge_even_with_an_agent_running(self):
        self.window = 0
        self.dispatcher()
        with pool.agent_slot():
            for sha in ("new1", "new2"):
                self._reset()  # the restarted poller
                self.merge(sha)
                self.assertTrue(self_deploy.restart_requested())
        self.assertEqual(self.restarts.call_count, 2)

    def test_a_red_later_merge_leaves_the_green_release_waiting(self):
        self.dispatcher()
        with pool.agent_slot():
            self.merge("new1")
            self.suite_rc = 1
            self.assertEqual(self.merge("new2"), "tests-red")
        self.assertEqual(self.record()["new_sha"], "new1")
        self.assertTrue(self.due())

    def test_an_unplanned_restart_takes_the_waiting_release_and_can_still_roll_back(self):
        spec = importlib.util.spec_from_file_location("start_guard", ROOT / "bin" / "start_guard.py")
        guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard)
        self.dispatcher()
        with pool.agent_slot():
            self.merge("new1")
            self.merge("new2")
        # the poller dies without asking for a restart; systemd starts it again
        with redirect_stdout(self.out):
            self.assertEqual(guard.guard(self.state, self.old), "attempt")
            self.assertEqual(self.link.resolve(), self.releases / "new2")
            guard.guard(self.state, self.old)
            guard.guard(self.state, self.old)
            self.assertEqual(guard.guard(self.state, self.old), "rolled-back")
        self.assertEqual(self.link.resolve(), self.old)


class RunLoopTest(Base):
    """The real receive loop: when does poll.run() exit?"""

    def run_poller(self, handlers):
        queue = list(handlers)
        handled = []

        class Sqs:
            def receive_message(self, **kw):
                time.sleep(0.02)
                if not queue:
                    return {}
                name = str(len(handled) + len(queue))
                return {"Messages": [{"Body": name, "ReceiptHandle": name, "MessageId": name}]}

            def delete_message(self, **kw):
                pass

            def change_message_visibility(self, **kw):
                pass

        def route(secret, body, attributes):
            handled.append(body)

        def submit(dispatcher, fn, *args):
            if fn is poll._handle:
                if not queue:
                    return None
                fn = queue.pop(0)
                args = ()
            return real_submit(dispatcher, fn, *args)

        real_submit = pool.Dispatcher.submit
        sqs = Sqs()
        fake_boto = types.SimpleNamespace(client=lambda name: sqs)
        watchdog = threading.Timer(20, self_deploy._stop.set)
        watchdog.start()
        self.addCleanup(watchdog.cancel)
        with (
            mock.patch.dict(sys.modules, {"boto3": fake_boto}),
            mock.patch.object(pool.Dispatcher, "submit", submit),
            mock.patch.object(poll, "route_message", route),
            mock.patch.object(poll, "touch_heartbeat", lambda: None),
            mock.patch.object(poll, "_startup_backstop_job"),
            mock.patch.object(poll, "_startup_waiting_job"),
            mock.patch.object(poll, "_check_pass_loop"),
            mock.patch.object(poll, "recover_leaked_claims"),
            mock.patch.object(poll, "load_enabled_repos", return_value=set()),
            mock.patch.object(poll.tmp_hygiene, "guard_dispatch", return_value=True),
            mock.patch.object(self_deploy, "current_sha", return_value="old"),
            mock.patch.object(self_deploy, "listening"),
            mock.patch("consumer.precondition.reroute_needs_human"),
            mock.patch("consumer.startup_migration.migrate_default_paths"),
            mock.patch("consumer.startup_migration.migrate_in_progress_label"),
            mock.patch("consumer.edge_deploy.reconcile"),
            mock.patch("consumer.gh_app.check_installation_permissions"),
            redirect_stdout(self.out),
        ):
            poll.run("q", "s")
        pool.set_dispatcher(None)
        self.assertTrue(watchdog.is_alive(), "the loop only ended through the watchdog")

    def test_agents_never_idle_restart_at_the_time_limit(self):
        self.window = 0.5
        times = {}

        def never_idle():
            with pool.agent_slot():
                while not self_deploy.restart_requested():
                    time.sleep(0.01)
                times["restart"] = time.time()

        def merge():
            time.sleep(0.1)  # the agent is running
            times["merge"] = time.time()
            self_deploy.deploy(payload())

        self.run_poller([never_idle, merge])
        self.assertGreaterEqual(times["restart"] - times["merge"], 0.5)
        self.assertEqual(self.restarts.call_count, 1)
        self.assertIn("restart window has passed", self.out.getvalue())

    def test_restart_as_soon_as_the_agent_finishes(self):
        merged = threading.Event()
        asked_while_running = []

        def agent():
            with pool.agent_slot():
                merged.wait(10)
                time.sleep(0.1)  # the loop sees the waiting release several times
                asked_while_running.append(self_deploy.restart_requested())

        def merge():
            time.sleep(0.1)
            for sha in ("new1", "new2", "new3"):
                self.head = sha
                self_deploy.deploy(payload())
            merged.set()

        self.run_poller([agent, merge])
        self.assertEqual(asked_while_running, [False])
        self.assertEqual(self.restarts.call_count, 1)
        self.assertEqual(self.record()["new_sha"], "new3")
        self.assertIn("no agent is running", self.out.getvalue())


class RunningCommitWaitTest(unittest.TestCase):
    """What needs the running poller to have the merge keeps waiting while the restart is pending."""

    REPO = self_deploy.FLEET_REPO
    PR = {"number": 9, "body": "Refs #5", "merge_commit_sha": "a" * 40, "base": {"ref": "main"}, "head": {"ref": "fix"}}

    RUNNING_ITEM = "the poller runs the merged commit live in production"
    OTHER_ITEM = "the dashboard shows the new column in production"

    def gate(self, pending, running=False, item=RUNNING_ITEM):
        body = {"title": "t", "body": f"## Done when\n- {item}\n"}
        with (
            mock.patch.object(self_deploy, "release_pending", return_value=pending),
            mock.patch.object(self_deploy, "running_includes", return_value=running),
            mock.patch.object(deploy_gate, "fetch_issue", return_value=body),
            mock.patch.object(verify, "already_verified", return_value=False),
            mock.patch("consumer.waiting.wait_on", return_value=True) as wait,
        ):
            return deploy_gate.wait_for_deploy(self.REPO, self.PR), wait

    def test_live_items_wait_on_delivery_while_pending(self):
        outcome, wait = self.gate(pending=True)
        self.assertIn("waiting on delivered", outcome)
        self.assertEqual(wait.call_args.kwargs["checks"], [("delivered", (self.REPO, "a" * 40))])

    def test_nothing_waits_with_no_release_pending_or_once_running(self):
        for pending, running, item in (
            (False, False, self.OTHER_ITEM),
            (True, True, self.OTHER_ITEM),
            (False, True, self.RUNNING_ITEM),
            (True, True, self.RUNNING_ITEM),
        ):
            with self.subTest(pending=pending, running=running, item=item):
                outcome, wait = self.gate(pending, running, item)
                self.assertIsNone(outcome)
                wait.assert_not_called()

    def test_running_commit_item_waits_until_running_with_no_release_pending(self):
        outcome, wait = self.gate(pending=False)
        self.assertIn("waiting on delivered", outcome)
        self.assertEqual(wait.call_args.kwargs["checks"], [("delivered", (self.REPO, "a" * 40))])

    def test_live_check_of_a_fleet_issue_waits_while_pending(self):
        with (
            mock.patch.object(self_deploy, "release_pending", return_value=True),
            mock.patch.object(self_deploy, "running_includes", return_value=False),
            mock.patch("consumer.waiting._merged_referencing_pr_commits", return_value=["a" * 40]),
            mock.patch("consumer.checks._delivery_path", return_value=("fleet", "")),
            mock.patch("consumer.waiting.wait_on", return_value=True) as wait,
        ):
            self.assertIn("not delivered yet", verify.delivery_gate(self.REPO, 5))
        wait.assert_called_once()


class WindowConfigTest(unittest.TestCase):
    def test_default_zero_and_invalid(self):
        self.assertEqual(config.from_dict({}).restart_window_minutes, 60)
        self.assertEqual(config.from_dict({"self_deploy": {"restart_window_minutes": 0}}).restart_window_minutes, 0)
        with self.assertRaises(config.ConfigError):
            config.from_dict({"self_deploy": {"restart_window_minutes": -1}})


if __name__ == "__main__":
    unittest.main()
