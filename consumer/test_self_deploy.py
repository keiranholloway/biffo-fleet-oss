import json
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from consumer import self_deploy, poll


def payload(repo="example-owner/biffo-fleet", merged=True, base="main", default="main", action="closed"):
    return {"action": action, "repository": {"full_name": repo, "default_branch": default},
            "pull_request": {"merged": merged, "base": {"ref": base}}}


def cp(rc=0, out="", err=""):
    return mock.Mock(returncode=rc, stdout=out, stderr=err)


class SelfDeployTest(unittest.TestCase):
    def setUp(self):
        self_deploy._stop.clear()
        self_deploy._deployed_sha = None
        self_deploy._pending_since = None
        self.addCleanup(self_deploy._stop.clear)
        self.addCleanup(setattr, self_deploy, "_pending_since", None)

    def test_ignored_events(self):
        for p in (payload(repo="other/x"), payload(merged=False), payload(base="dev"), payload(action="opened")):
            with mock.patch.object(self_deploy, "_git") as g:
                self.assertEqual(self_deploy.deploy(p), "not-applicable")
                g.assert_not_called()
            self.assertFalse(self_deploy.restart_requested())

    def _git(self, calls, new="new"):
        def fake(*args, cwd=None):
            calls.append(args)
            if args[0] == "rev-parse" and args[1] == "HEAD":
                return cp(out="old\n")
            if args[0] == "rev-parse" and args[1] == "--abbrev-ref":
                return cp(out="HEAD\n")
            if args[0] == "symbolic-ref":
                return cp(out="origin/main\n")
            if args[0] == "rev-parse":
                return cp(out=new + "\n")
            if args[0] == "diff":
                return cp(out="consumer/poll.py\n")
            return cp()
        return fake

    def _layout(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        old = base / "deploy.releases" / "old"
        old.mkdir(parents=True)
        (base / "deploy").symlink_to(old)
        return mock.patch.object(self_deploy, "DEPLOY_DIR", old)

    def test_green_deploys_and_requests_exit(self):
        calls = []
        with self._layout(), mock.patch.object(self_deploy, "_git", self._git(calls)), \
             mock.patch.object(self_deploy, "record_pending"), \
             mock.patch.object(self_deploy.subprocess, "run", return_value=cp()) as run:
            self.assertEqual(self_deploy.deploy(payload()), "deployed")
            release = str(self_deploy.releases_root() / "new")
        self.assertIn(("worktree", "add", "--detach", release, "new"), calls)
        self.assertNotIn(("merge", "--ff-only", "origin/main"), calls)
        self.assertIn("consumer._testing", run.call_args_list[0][0][0])
        self.assertIn("--preflight", run.call_args_list[1][0][0])
        for c in run.call_args_list:  # suite and preflight run in the new directory, not the running one
            self.assertEqual(str(c.kwargs["cwd"]), release)
        self.assertTrue(self_deploy.restart_requested())

    def test_red_stays_on_old_and_files_issue(self):
        calls = []
        with self._layout(), mock.patch.object(self_deploy, "_git", self._git(calls)), \
             mock.patch.object(self_deploy, "_file_issue") as issue, \
             mock.patch.object(self_deploy.subprocess, "run", return_value=cp(1, "", "boom")):
            self.assertEqual(self_deploy.deploy(payload()), "tests-red")
        self.assertIn(("worktree", "remove", "--force"), [c[:3] for c in calls])
        self.assertNotIn(("reset", "--hard", "old"), calls)
        issue.assert_called_once()
        self.assertFalse(self_deploy.restart_requested())

    def test_preflight_failure_discards_release_without_restart(self):
        calls = []
        results = [cp(), cp(1, "", "GitHub App not ready: App ID is empty")]
        with self._layout(), mock.patch.object(self_deploy, "_git", self._git(calls)), \
             mock.patch.object(self_deploy, "_file_issue") as issue, \
             mock.patch.object(self_deploy, "record_pending") as pending, \
             mock.patch.object(self_deploy.subprocess, "run", side_effect=results):
            self.assertEqual(self_deploy.deploy(payload()), "preflight-failed")
            link = self_deploy.current_link()
            self.assertEqual(link.resolve(), self_deploy.DEPLOY_DIR.resolve())
        self.assertIn(("worktree", "remove", "--force"), [c[:3] for c in calls])
        issue.assert_called_once()
        self.assertIn("App ID is empty", issue.call_args[0][1])
        pending.assert_not_called()
        self.assertFalse(self_deploy.restart_requested())

    def test_unmigrated_install_is_not_deployed(self):
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(self_deploy, "DEPLOY_DIR", Path(tmp) / "deploy"), \
             mock.patch.object(self_deploy, "_git") as g:
            self.assertEqual(self_deploy.deploy(payload()), "not-migrated")
            g.assert_not_called()

    def test_handle_message_triggers_deploy(self):
        with mock.patch.object(poll.self_deploy, "deploy", return_value="deployed") as d:
            self.assertTrue(poll.self_deploy.is_fleet_merge(payload()))
            self.assertFalse(poll.self_deploy.is_fleet_merge(payload(merged=False)))
        self.assertFalse(d.called)


class ConcurrentDeployTest(unittest.TestCase):
    def setUp(self):
        self_deploy._stop.clear()
        self_deploy._deployed_sha = None
        self_deploy._pending_since = None
        self.addCleanup(self_deploy._stop.clear)
        self.addCleanup(setattr, self_deploy, "_pending_since", None)

    def test_two_concurrent_deploys_end_at_latest_commit(self):
        real_run = subprocess.run
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)

            def git(cwd, *a):
                return real_run(["git", *a], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()

            origin, clone = tmp / "origin", tmp / "deploy.releases" / "c1"
            origin.mkdir()
            git(origin, "init", "-q", "-b", "main")
            git(origin, "config", "user.email", "t@t")
            git(origin, "config", "user.name", "t")
            (origin / "f").write_text("1")
            git(origin, "add", "f")
            git(origin, "commit", "-qm", "c1")
            clone.parent.mkdir()
            git(tmp, "clone", "-q", str(origin), str(clone))
            (tmp / "deploy").symlink_to(clone)
            (origin / "f").write_text("2")
            git(origin, "commit", "-qam", "c2")
            (origin / "f").write_text("3")
            git(origin, "commit", "-qam", "c3")
            latest = git(origin, "rev-parse", "HEAD")

            def fake_run(cmd, *a, **kw):
                if cmd[0] == "git":
                    return real_run(cmd, *a, **kw)
                return cp()  # unit suite

            outcomes = []
            with mock.patch.object(self_deploy, "DEPLOY_DIR", clone), \
                 mock.patch("consumer.gh_app.installation_token", return_value="t"), \
                 mock.patch.object(self_deploy.subprocess, "run", fake_run):
                threads = [threading.Thread(target=lambda: outcomes.append(self_deploy.deploy(payload())))
                           for _ in range(2)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
            self.assertNotIn("fetch-failed", outcomes)
            self.assertEqual(sorted(outcomes), ["deployed", "up-to-date"])
            self.assertEqual((clone / "f").read_text(), "1")  # the running directory is unchanged
            self.assertEqual((tmp / "deploy.releases" / latest / "f").read_text(), "3")
            self.assertEqual((tmp / "deploy").resolve(), clone.resolve())  # `current` stays until the restart
            self.assertTrue(self_deploy.restart_requested())

    def test_lock_serialises_deploys(self):
        active, peak = [0], [0]
        guard = threading.Lock()

        def slow():
            with guard:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            threading.Event().wait(0.05)
            with guard:
                active[0] -= 1
            return "up-to-date"

        with mock.patch.object(self_deploy, "_deploy", slow):
            ts = [threading.Thread(target=self_deploy.deploy, args=(payload(),)) for _ in range(4)]
            [t.start() for t in ts]
            [t.join() for t in ts]
        self.assertEqual(peak[0], 1)


if __name__ == "__main__":
    unittest.main()


class StartGuardTest(unittest.TestCase):
    def setUp(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "start_guard", Path(__file__).resolve().parent.parent / "bin" / "start_guard.py")
        self.guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.guard)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "state"
        self.state.mkdir()
        self.deploy = Path(tmp.name) / "deploy"
        self.deploy.mkdir()
        env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
               "GIT_COMMITTER_EMAIL": "t@x", "PATH": __import__("os").environ["PATH"]}
        def git(*a):
            return subprocess.run(["git", *a], cwd=self.deploy, env=env, capture_output=True, text=True,
                                  check=True).stdout.strip()
        git("init", "-q")
        (self.deploy / "f").write_text("1")
        git("add", "f")
        git("commit", "-qm", "good")
        self.good = git("rev-parse", "HEAD")
        (self.deploy / "f").write_text("2")
        git("commit", "-qam", "bad")
        self.bad = git("rev-parse", "HEAD")
        self.git = git

    def _pending(self, attempts=0):
        (self.state / self.guard.PENDING_FILE).write_text(
            __import__("json").dumps({"new_sha": self.bad, "last_good_sha": self.good, "attempts": attempts}))

    def test_constants_match_self_deploy(self):
        for name in ("PENDING_FILE", "ROLLED_BACK_FILE", "STARTUP_ERROR_FILE"):
            self.assertEqual(getattr(self.guard, name), getattr(self_deploy, name))

    def test_no_pending_does_nothing(self):
        self.assertEqual(self.guard.guard(self.state, self.deploy), "none")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.bad)
        self.assertFalse((self.state / self.guard.ROLLED_BACK_FILE).exists())

    def test_three_attempts_then_reset_and_record(self):
        self._pending()
        (self.state / self.guard.STARTUP_ERROR_FILE).write_text("GitHub App not ready: HTTP 401")
        for _ in range(3):
            self.assertEqual(self.guard.guard(self.state, self.deploy), "attempt")
            self.assertEqual(self.git("rev-parse", "HEAD"), self.bad)
        self.assertEqual(self.guard.guard(self.state, self.deploy), "rolled-back")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.good)
        rec = __import__("json").loads((self.state / self.guard.ROLLED_BACK_FILE).read_text())
        self.assertEqual(rec["failed_sha"], self.bad)
        self.assertIn("401", rec["last_error"])
        self.assertFalse((self.state / self.guard.PENDING_FILE).exists())

    def test_listening_clears_pending_and_reports_rollback(self):
        self._pending(attempts=2)
        with mock.patch.dict("os.environ", {"FLEET_STATE_DIR": str(self.state)}), \
             mock.patch.object(self_deploy, "_file_issue") as issue:
            self_deploy.listening(self.bad)
            issue.assert_not_called()
            self.assertFalse((self.state / self_deploy.PENDING_FILE).exists())
            self.assertEqual((self.state / self_deploy.LAST_GOOD_FILE).read_text(), self.bad)
            self.assertEqual(self.guard.guard(self.state, self.deploy), "none")
            (self.state / self_deploy.ROLLED_BACK_FILE).write_text(
                __import__("json").dumps({"failed_sha": self.bad, "last_good_sha": self.good, "reason": "r",
                                          "last_error": "boom"}))
            self_deploy.listening(self.good)
            issue.assert_called_once()
            self.assertIn(self.bad, issue.call_args[0][1])
            self.assertIn("boom", issue.call_args[0][1])
            self.assertFalse((self.state / self_deploy.ROLLED_BACK_FILE).exists())


class ReleaseSwitchTest(unittest.TestCase):
    def setUp(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "start_guard", Path(__file__).resolve().parent.parent / "bin" / "start_guard.py")
        self.guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.guard)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.state = base / "state"
        self.state.mkdir()
        self.releases = base / "deploy.releases"
        self.good_dir, self.bad_dir = self.releases / "good", self.releases / "bad"
        self.good_dir.mkdir(parents=True)
        self.bad_dir.mkdir()
        self.link = base / "deploy"
        self.link.symlink_to(self.good_dir)

    def _pending(self, attempts=0):
        (self.state / self.guard.PENDING_FILE).write_text(
            json.dumps({"new_sha": "bad", "last_good_sha": "good", "attempts": attempts}))

    def test_restart_switches_current_to_pending_release(self):
        self._pending()
        self.assertEqual(self.guard.guard(self.state, self.good_dir), "attempt")
        self.assertEqual(self.link.resolve(), self.bad_dir)

    def test_rollback_switches_current_back(self):
        self._pending(attempts=3)
        self.link.unlink()
        self.link.symlink_to(self.bad_dir)
        self.assertEqual(self.guard.guard(self.state, self.good_dir), "rolled-back")
        self.assertEqual(self.link.resolve(), self.good_dir)
        self.assertTrue(self.link.is_symlink())
        rec = json.loads((self.state / self.guard.ROLLED_BACK_FILE).read_text())
        self.assertEqual(rec["failed_sha"], "bad")

    def test_failed_suite_leaves_current_on_old_directory(self):
        with mock.patch.object(self_deploy, "DEPLOY_DIR", self.good_dir), \
             mock.patch.object(self_deploy, "_git", lambda *a, cwd=None: cp(
                 out="old\n" if a[:2] == ("rev-parse", "HEAD") else "main\n" if a[:2] == ("rev-parse", "--abbrev-ref")
                 else "new\n")), \
             mock.patch.object(self_deploy, "_file_issue"), \
             mock.patch.object(self_deploy.subprocess, "run", return_value=cp(1, "", "red")):
            self.assertEqual(self_deploy.deploy(payload()), "tests-red")
        self.assertEqual(self.link.resolve(), self.good_dir)

    def test_prune_keeps_two_newest(self):
        import os
        for i, name in enumerate(["a", "b", "c"]):
            d = self.releases / name
            d.mkdir()
            os.utime(d, (1000 + i, 1000 + i))
        os.utime(self.good_dir, (10, 10))
        os.utime(self.bad_dir, (20, 20))
        with mock.patch.object(self_deploy, "DEPLOY_DIR", self.bad_dir), \
             mock.patch.object(self_deploy, "_discard_release", side_effect=lambda p: p.rmdir()):
            self_deploy.prune_releases("c")
        self.assertEqual(sorted(p.name for p in self.releases.iterdir()), ["b", "c", "good"])
