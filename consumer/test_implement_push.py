"""The implementer's push, against real git: a bare "remote", a clone made the way checkout_new_branch makes it,
and a pre-push hook that records the ref list git hands it.

Origin already had `fleet/issue-1552` from an earlier attempt that never opened
a PR. The new attempt's push was rejected as non-fast-forward, and git gave the pre-push hook an EMPTY ref list
(it leaves out a ref it has already rejected), so the hook ran the full pg suite (532-648s) before git refused.
The failure was reported by its first line, the hook's banner: "git push failed: verify - the checks CI runs,
before the push".
"""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from consumer import dispatch, implement

BRANCH = "fleet/issue-7"
HOOK = """#!/bin/sh
cat > "$HOOK_STDIN_FILE"
echo "verify - the checks CI runs, before the push"
echo "  OK   pg-test          648s"
[ -n "$HOOK_FAIL" ] && { echo "verify failed: pyright" >&2; exit 1; }
exit 0
"""


class ImplementerPushTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        self.stdin_file = self.root / "hook-stdin"
        self.env = {
            "PATH": "/usr/bin:/bin", "HOME": str(self.root), "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
            "HOOK_STDIN_FILE": str(self.stdin_file),
        }
        self.remote = self.root / "remote.git"
        self.git("init", "-q", "--bare", "-b", "main", str(self.remote))
        seed = self.root / "seed"
        self.git("clone", "-q", str(self.remote), str(seed))
        self.git("commit", "-q", "--allow-empty", "-m", "base", cwd=seed)
        self.git("push", "-q", "origin", "HEAD:main", cwd=seed)
        self.seed = seed
        self.open_prs = "[]"
        self.created = []

    def git(self, *args, cwd=None):
        r = subprocess.run(["git", *args], cwd=cwd, env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, (args, r.stderr))
        return r.stdout.strip()

    def stale_branch(self) -> str:
        self.git("checkout", "-q", "-b", BRANCH, cwd=self.seed)
        (self.seed / "old.sql").write_text("-- an earlier attempt\n")
        self.git("add", "old.sql", cwd=self.seed)
        self.git("commit", "-q", "-m", "feat: implement #7", cwd=self.seed)
        self.git("push", "-q", "origin", BRANCH, cwd=self.seed)
        return self.git("rev-parse", "HEAD", cwd=self.seed)

    def checkout(self) -> Path:
        """What checkout_new_branch does (a full clone, then the branch off the default branch), plus the
        implementer's change on disk and the repo's pre-push hook."""
        work = self.root / "work"
        self.git("clone", "-q", str(self.remote), str(work))
        self.git("checkout", "-q", "-B", BRANCH, "origin/main", cwd=work)
        (work / "hooks").mkdir()
        (work / "hooks" / "pre-push").write_text(HOOK)
        (work / "hooks" / "pre-push").chmod(0o755)
        self.git("config", "core.hooksPath", "hooks", cwd=work)
        (work / "new.sql").write_text("-- this attempt\n")
        (work / ".git" / "info" / "exclude").write_text("hooks/\n")
        return work

    def fake_run(self, args, cwd=None, env=None, timeout=None):
        if args[0] == "gh":
            if args[1:3] == ["pr", "list"]:
                return subprocess.CompletedProcess(args, 0, self.open_prs, "")
            if args[1:3] == ["pr", "create"]:
                self.created.append(args)
                return subprocess.CompletedProcess(args, 0, "https://github.com/o/r/pull/9\n", "")
            raise AssertionError(f"unexpected gh call {args}")
        return dispatch.run_bounded(args, cwd=cwd, env=env, timeout=timeout)

    def push(self, work: Path, **extra_env):
        env = {**self.env, **extra_env}
        with patch.object(implement, "_run", side_effect=self.fake_run), \
             patch.object(implement, "env_for", return_value=env), \
             patch.object(implement, "collect_trailers", return_value=[]), \
             patch.object(implement, "format_trailers", return_value=""):
            return implement.commit_push_and_open_pr(work, BRANCH, "o/r", 7, "t", "main", "body")

    def remote_head(self) -> str:
        return self.git("--git-dir", str(self.remote), "rev-parse", f"refs/heads/{BRANCH}")

    def test_an_abandoned_remote_branch_is_replaced_and_the_hook_gets_the_ref_list(self):
        stale = self.stale_branch()
        work = self.checkout()
        url, reason = self.push(work)
        self.assertEqual((url, reason), ("https://github.com/o/r/pull/9", "opened"))
        self.assertEqual(self.remote_head(), self.git("rev-parse", "HEAD", cwd=work))
        self.assertNotEqual(self.remote_head(), stale)
        ref_list = self.stdin_file.read_text()
        self.assertIn(f"refs/heads/{BRANCH} {stale}", ref_list)  # the hook can scope its checks to the diff

    def test_a_branch_an_open_pr_uses_is_never_overwritten_and_the_rejection_is_named(self):
        stale = self.stale_branch()
        self.open_prs = '[{"number": 3}]'
        work = self.checkout()
        url, reason = self.push(work)
        self.assertIsNone(url)
        self.assertEqual(self.remote_head(), stale)
        self.assertEqual(self.created, [])
        first = reason.splitlines()[0]
        self.assertTrue(first.startswith(implement.PUSH_FAILED_PREFIX), first)
        self.assertIn("non-fast-forward", first)
        self.assertNotIn("verify", first)
        self.assertIn("verify - the checks CI runs", reason)  # everything git printed still follows

    def test_a_hook_refusal_is_named_as_one(self):
        work = self.checkout()
        url, reason = self.push(work, HOOK_FAIL="1")
        self.assertIsNone(url)
        first = reason.splitlines()[0]
        self.assertIn("pre-push hook", first)
        self.assertNotIn("non-fast-forward", reason)
        self.assertIn("verify failed: pyright", reason)

    def test_a_fresh_branch_pushes_as_before(self):
        work = self.checkout()
        url, _ = self.push(work)
        self.assertEqual(url, "https://github.com/o/r/pull/9")
        self.assertIn(f"refs/heads/{BRANCH} {'0' * 40}", self.stdin_file.read_text())


if __name__ == "__main__":
    unittest.main()
