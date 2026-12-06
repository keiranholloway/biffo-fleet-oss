"""A run killed before its verdict keeps its work: its retry is told the changes are its own, and the next dispatch
starts from them. Real git; the agent, the no-verdict count and GitHub are faked."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from consumer import build, implement, no_verdict, rebase, refused_work
from consumer.test_precondition import R
from consumer.test_refused_work import git

IDENTITY = {
    "GIT_AUTHOR_NAME": "n",
    "GIT_AUTHOR_EMAIL": "a@b",
    "GIT_COMMITTER_NAME": "n",
    "GIT_COMMITTER_EMAIL": "a@b",
}
HEADING = "## Unfinished work in this checkout"


def killed_twice(item, agent, key, launch, **kw):
    """no_verdict.settle() for two runs killed at their limit."""
    for timeout in (800, 900):
        value = launch(timeout, {})
    return no_verdict.Settled(value, "NO_VERDICT: waiting")


class Origin(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        env = patch.dict(
            os.environ, {"FLEET_STATE_DIR": str(self.tmp / "state"), **IDENTITY}
        )
        env.start()
        self.addCleanup(env.stop)
        self.origin = self.tmp / "origin"
        self.origin.mkdir()
        git(self.origin, "init", "-q", "-b", "main")
        (self.origin / "f").write_text("base")
        git(self.origin, "add", "-A")
        git(self.origin, "commit", "-qm", "base")
        self.runs = []

    def fake_run(self, args, cwd=None, env=None, timeout=None):
        if args[:3] == ["gh", "repo", "clone"]:
            args = ["git", "clone", "-q", str(self.origin), args[4]]
        return subprocess.run(
            args, cwd=cwd, capture_output=True, text=True, check=False
        )

    def killed_agent(self, workdir, brief, repo, timeout=None, result=None):
        """An agent that adds one more piece of work, then is killed."""
        found = sorted(p.name for p in workdir.glob("work*"))
        self.runs.append(
            SimpleNamespace(
                brief=brief,
                found=found,
                log=git(workdir, "log", "--format=%s"),
                status=git(workdir, "status", "--porcelain"),
            )
        )
        (workdir / f"work{len(self.runs)}").write_text("w")
        result["cause"] = no_verdict.TIMEOUT
        return None, "(killed)"

    def patches(self, *patchers):
        for p in patchers:
            p.start()
            self.addCleanup(p.stop)


class ImplementerTest(Origin):
    def setUp(self):
        super().setUp()
        inert = {
            "install_dependencies": "",
            "fetch_referenced_specs_section": "",
            "fetch_gaps_section": "",
            "_prior_failure_section": "",
            "fetch_requeued_gaps": [],
            "default_branch_ci_evidence": "",
            "env_for": {},
            "route_to_open_pr": None,
            "owner_input": SimpleNamespace(
                comments=[], section=lambda: "", inputs=lambda: ""
            ),
        }
        self.patches(
            *(patch.object(implement, n, return_value=v) for n, v in inert.items()),
            patch.object(implement.extensions, "classify_issue", return_value=None),
            patch.object(
                implement.extensions, "wait_before_implement", return_value=None
            ),
            patch.object(implement, "_run", side_effect=self.fake_run),
            patch.object(implement, "run_implement", side_effect=self.killed_agent),
            patch.object(implement.no_verdict, "settle", side_effect=killed_twice),
        )

    def test_the_retry_is_told_and_the_next_dispatch_starts_from_the_work(self):
        implement.implement_issue(R, 5, "t", "b", "main")
        first, retry = self.runs
        self.assertNotIn(HEADING, first.brief)
        self.assertIn(HEADING, retry.brief)
        self.assertIn("after 900 seconds", retry.brief)
        self.assertEqual(retry.found, ["work1"])

        implement.implement_issue(
            R, 5, "t", "b", "main"
        )  # the gap closed: a fresh checkout
        resumed = self.runs[2]
        self.assertEqual(resumed.found, ["work1", "work2"])
        self.assertIn(HEADING, resumed.brief)
        # Back as uncommitted changes: the throwaway commit never reaches the PR's history.
        self.assertNotIn(refused_work.UNFINISHED_SUBJECT, resumed.log)
        self.assertIn("work1", resumed.status)
        self.assertEqual(self.runs[3].found, ["work1", "work2", "work3"])


class BuilderTest(Origin):
    def setUp(self):
        super().setUp()
        git(self.origin, "branch", "pr")
        inert = {
            "update_from_base": None,
            "install_dependencies": "",
            "pr_owner_input_section": "",
            "env_for": {},
            "_head_of": "abc",
        }
        self.patches(
            *(patch.object(build, n, return_value=v) for n, v in inert.items()),
            patch.object(build, "_run", side_effect=self.fake_run),
            patch.object(build, "run_fix", side_effect=self.killed_agent),
            patch.object(build.no_verdict, "settle", side_effect=killed_twice),
        )

    def test_the_next_dispatch_starts_from_the_work_on_the_same_head(self):
        build.fix_broken_pr(R, 6, "pr", "t", "findings")
        self.assertIn(HEADING, self.runs[1].brief)
        build.fix_broken_pr(R, 6, "pr", "t", "findings")
        self.assertEqual(self.runs[2].found, ["work1", "work2"])

    def test_work_from_an_older_head_is_not_restored_over_a_newer_one(self):
        build.fix_broken_pr(R, 6, "pr", "t", "findings")
        git(self.origin, "checkout", "-q", "pr")
        (self.origin / "pushed").write_text("since")
        git(self.origin, "add", "-A")
        git(self.origin, "commit", "-qm", "pushed since")
        git(self.origin, "checkout", "-q", "main")
        build.fix_broken_pr(R, 6, "pr", "t", "findings")
        self.assertEqual(self.runs[2].found, [])
        self.assertIn("pushed since", self.runs[2].log)


class RebaserTest(Origin):
    def test_the_retry_in_the_half_resolved_merge_is_told(self):
        work = self.tmp / "w"
        git(self.tmp, "clone", "-q", str(self.origin), str(work))
        with patch.object(rebase, "run_rebase", side_effect=self.killed_agent):
            for timeout in (800, 900):
                rebase._run_marking_work(work, "brief", R, timeout, {})
        self.assertNotIn(HEADING, self.runs[0].brief)
        self.assertIn(HEADING, self.runs[1].brief)


class CheckoutTest(Origin):
    def test_a_verdict_clears_the_mark(self):
        work = self.tmp / "w"
        git(self.tmp, "clone", "-q", str(self.origin), str(work))
        refused_work.after_run(work, R, 5, "main", None, no_verdict.TIMEOUT)
        self.assertTrue(refused_work.unfinished_note(work, 900))
        refused_work.after_run(work, R, 5, "main", None, None)
        self.assertEqual(refused_work.unfinished_note(work, 900), "")
        self.assertFalse(
            refused_work.exists(R, 5)
        )  # nothing had changed: nothing to keep

    def test_a_directory_that_is_not_a_checkout_runs_no_git(self):
        with patch.object(refused_work, "run_bounded") as run:
            refused_work.after_run(self.tmp, R, 5, "main", None, no_verdict.TIMEOUT)
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
