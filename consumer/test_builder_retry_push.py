"""The builder's retry after a refused push, against real git: a bare "remote" with a rejecting hook and a builder that
writes the same content on both attempts, so the retry changes nothing more. The first attempt's commit is local and
still has to be pushed; an empty `git status` alone is not "no real diff"."""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from consumer import build, dispatch

BRANCH = "fleet/issue-7"
# Refuses the first $HOOK_FAILS times it runs (counted in $HOOK_COUNT).
HOOK = """#!/bin/sh
cat > /dev/null
n=$(cat "$HOOK_COUNT" 2>/dev/null || echo 0)
echo $((n + 1)) > "$HOOK_COUNT"
[ "$n" -lt "$HOOK_FAILS" ] && { echo "verify failed: pyright" >&2; exit 1; }
exit 0
"""


class BuilderRetryPushTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        self.count = self.root / "hook-count"
        self.env = {
            "PATH": "/usr/bin:/bin", "HOME": str(self.root), "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
            "HOOK_COUNT": str(self.count), "HOOK_FAILS": "99",
        }
        self.remote = self.root / "remote.git"
        self.git("init", "-q", "--bare", "-b", "main", str(self.remote))
        self.work = self.root / "work"
        self.git("clone", "-q", str(self.remote), str(self.work))
        self.git("checkout", "-q", "-b", BRANCH, cwd=self.work)
        self.git("commit", "-q", "--allow-empty", "-m", "base", cwd=self.work)
        self.git("push", "-q", "-u", "origin", BRANCH, cwd=self.work)
        self.base = self.remote_head()

    def git(self, *args, cwd=None):
        r = subprocess.run(["git", *args], check=False, cwd=cwd, env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, (args, r.stderr))
        return r.stdout.strip()

    def remote_head(self) -> str:
        return self.git("rev-parse", BRANCH, cwd=self.remote)

    def hook(self, name: str):
        base = self.work / ".git" if name == "pre-push" else self.remote
        path = base / "hooks" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(HOOK)
        path.chmod(0o755)

    def run_builder(self, tokens=("FIXED", "FIXED")):
        replies = iter(tokens)

        def run_fix(workdir, brief, repo, timeout=None, result=None):
            (Path(workdir) / "fix.txt").write_text("the fix\n")  # the same content on every attempt
            return next(replies), "wrote the fix"

        with patch.object(build, "_run", side_effect=dispatch.run_bounded), \
                patch.object(build, "env_for", return_value=self.env), \
                patch.object(build, "push_env", side_effect=lambda w, e: (e, None)), \
                patch.object(build, "update_from_base"), \
                patch.object(build, "checkout_pr_branch", return_value=self.work), \
                patch.object(build, "write_dispatch_status"), \
                patch.object(build, "install_dependencies", return_value=""), \
                patch.object(build, "pr_owner_input_section", return_value=""), \
                patch.object(build, "cleanup"), \
                patch.object(build, "run_fix", side_effect=run_fix), \
                patch.object(build, "apply_route") as route, \
                patch.object(build, "recover_no_diff", return_value=None) as recover, \
                patch("consumer.decide.current_head_sha", return_value=self.base), \
                patch("consumer.decide.ci_failure_brief", return_value=""), \
                patch("consumer.extensions.route_refused_pr", return_value=None), \
                patch("consumer.extensions.wait_if_unpublished", return_value=None):
            outcome = build.fix_broken_pr("o/r", 5, BRANCH, "t", "f")
        return outcome, route, recover

    def test_retry_with_no_new_change_pushes_the_earlier_commit(self):
        for name in ("pre-push", "pre-receive"):
            with self.subTest(hook=name):
                self.setUp()
                self.env["HOOK_FAILS"] = "1"  # flaky: refuses once
                self.hook(name)
                outcome, route, recover = self.run_builder()
                self.assertIn("FIXED: pushed", outcome)
                self.assertEqual(self.remote_head(), self.git("rev-parse", "HEAD", cwd=self.work))
                self.assertEqual(self.git("rev-list", "--count", f"{self.base}..{BRANCH}", cwd=self.remote), "1")
                self.assertEqual(route.call_args.args[:2], ("builder", "FIXED"))
                recover.assert_not_called()

    def test_a_push_refused_twice_reports_the_hook_output(self):
        for name in ("pre-push", "pre-receive"):
            with self.subTest(hook=name):
                self.setUp()
                self.hook(name)
                _, route, recover = self.run_builder()
                self.assertEqual(self.count.read_text().strip(), "2")
                self.assertEqual(self.remote_head(), self.base)
                self.assertEqual(route.call_args.args[:2], ("builder", "COULD_NOT_FIX"))
                self.assertIn("git push failed", route.call_args.kwargs["cause"])
                self.assertIn("verify failed: pyright", route.call_args.kwargs["detail"])
                self.assertNotIn(build.NO_DIFF, route.call_args.kwargs["detail"])
                recover.assert_not_called()

    def test_could_not_fix_over_an_unpushed_commit_is_not_a_no_diff_run(self):
        self.hook("pre-push")
        _, route, recover = self.run_builder(tokens=("FIXED", "COULD_NOT_FIX"))
        recover.assert_not_called()
        self.assertEqual(route.call_args.kwargs["cause"], "builder verdict: COULD_NOT_FIX")

    def test_nothing_changed_and_nothing_ahead_is_still_no_diff(self):
        with patch.object(build, "_run", side_effect=dispatch.run_bounded):
            self.assertEqual(build._commit_and_push(self.work, BRANCH, "o/r", self.env), (False, build.NO_DIFF))
            with patch.object(build, "env_for", return_value=self.env):
                self.assertTrue(build._workdir_has_no_diff(self.work, BRANCH, "o/r"))

    def test_an_unreadable_ahead_count_is_not_no_diff(self):
        with patch.object(build, "_run", side_effect=dispatch.run_bounded):
            ok, reason = build._commit_and_push(self.work, "no-such-branch", "o/r", self.env)
            self.assertFalse(ok)
            self.assertTrue(reason.startswith("git rev-list failed:"), reason)
            with patch.object(build, "env_for", return_value=self.env):
                self.assertFalse(build._workdir_has_no_diff(self.work, "no-such-branch", "o/r"))


if __name__ == "__main__":
    unittest.main()
