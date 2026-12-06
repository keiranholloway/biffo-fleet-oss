import os
import shutil
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

from consumer import build, implement, rebase

FAKE_ENV = {**os.environ, "GH_TOKEN": "fake"}


def completed(returncode=0, stdout="", stderr=""):
    return MagicMock(returncode=returncode, stdout=stdout, stderr=stderr)


@contextmanager
def _plain_tmp_env(env=None, cache_root=None):
    # agent_tmp_env redirects TMPDIR and the caches; this test is about the pg DSN only.
    yield dict(env)


def _git_runner(calls):
    def run(args, cwd=None, env=None, timeout=None):
        calls.append((args, env))
        if args[:2] == ["git", "status"]:
            return completed(0, stdout=" M f\n")
        return completed(0, stdout="https://example/pr/1" if args[0] == "gh" else "")
    return run


class PushSiteDsnTest(unittest.TestCase):
    def setUp(self):
        self.workdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.workdir, True)
        (self.workdir / "a.py").write_text("ok\n")

    def stub(self, body):
        (self.workdir / "scripts").mkdir(exist_ok=True)
        (self.workdir / "scripts" / "pg-test-db.sh").write_text(body)

    def sites(self):
        return {
            "build": ("consumer.build", lambda: build.commit_and_push(self.workdir, "b", "o/r")),
            "rebase": ("consumer.rebase", lambda: rebase.finish_merge_and_push(self.workdir, ["a.py"], "b", "o/r")),
            "implement": ("consumer.implement", lambda: implement.commit_push_and_open_pr(self.workdir, "b", "o/r", 1, "t", "main")),
        }

    def run_site(self, name):
        mod, call = self.sites()[name]
        calls = []
        with patch(f"{mod}.env_for", return_value=dict(FAKE_ENV)), patch(f"{mod}._run", side_effect=_git_runner(calls)), \
                patch("consumer.implement.collect_trailers", return_value=[]):
            if hasattr(__import__(mod, fromlist=["x"]), "agent_tmp_env"):
                with patch(f"{mod}.agent_tmp_env", _plain_tmp_env):
                    result = call()
            else:
                result = call()
        pushes = [(a, e) for a, e in calls if a[:2] == ["git", "push"]]
        return result, pushes

    def test_dsn_added_to_push_env(self):
        self.stub("echo progress >&2\necho 'export BIFFO_TEST_PG_DSN=postgres://x/y'\necho \"export APP_TEST_PG_DSN='postgres://t/u'\"\n")
        for name in self.sites():
            with self.subTest(site=name):
                _, pushes = self.run_site(name)
                self.assertEqual(len(pushes), 1)
                env = pushes[0][1]
                self.assertEqual(env["BIFFO_TEST_PG_DSN"], "postgres://x/y")
                self.assertEqual(env["APP_TEST_PG_DSN"], "postgres://t/u")
                self.assertEqual(env["GH_TOKEN"], "fake")

    def test_without_script_env_unchanged(self):
        for name in self.sites():
            with self.subTest(site=name):
                _, pushes = self.run_site(name)
                self.assertEqual(pushes[0][1], FAKE_ENV)

    def test_script_failure_blocks_push_and_carries_stderr(self):
        self.stub("echo 'docker daemon unreachable' >&2\nexit 3\n")
        for name in self.sites():
            with self.subTest(site=name):
                result, pushes = self.run_site(name)
                self.assertEqual(pushes, [])
                self.assertIn("docker daemon unreachable", result[1])
                self.assertIsNone(result[0]) if name == "implement" else self.assertFalse(result[0])


if __name__ == "__main__":
    unittest.main()
