"""A refused pre-push keeps the work and names the failing tests; a refusal is never a decision."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from consumer._testing import row_comments
from consumer import implement, precondition, refused_work
from consumer.test_implement import FAKE_ENV
from consumer.test_precondition import Base, R, WORKDIR, fleet_repo
from consumer.transition import Item

VITEST_OUT = """
 FAIL  src/a.test.ts > s > t
 FAIL  src/b.test.ts > u > v
AssertionError: expected [] to equal ['x']
 Test Files  2 failed | 309 passed (311)
"""
HOOK_NAMES_CHECK_ONLY = "git push failed: the hook refused\n✗ test\n  @biffo/cli:test: ERROR run failed\n"


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.email=a@b", "-c", "user.name=n", *args],
                          check=True, capture_output=True, text=True).stdout


class IdentifierTest(unittest.TestCase):
    def test_vitest_pytest_and_unittest_forms(self):
        self.assertEqual(precondition.failing_identifiers(VITEST_OUT), ["src/a.test.ts > s > t", "src/b.test.ts > u > v"])
        out = "FAILED c/test_a.py::T::test_x - boom\nFAIL: test_y (mod.B)\n"
        self.assertEqual(precondition.failing_identifiers(out), ["c/test_a.py::T::test_x", "mod.B.test_y"])

    def test_the_recorded_block_round_trips(self):
        detail = "x\n\nFailing tests (named by re-running the failed check):\n- src/a.test.ts > s > t\n- b > c\n"
        self.assertEqual(precondition.failing_identifiers(detail), ["src/a.test.ts > s > t", "b > c"])


class BundleTest(unittest.TestCase):
    def test_a_refused_push_leaves_a_bundle_the_next_checkout_contains(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"FLEET_STATE_DIR": tmp}):
            origin = Path(tmp, "origin")
            origin.mkdir()
            git(origin, "init", "-q", "-b", "main")
            (origin / "f").write_text("base")
            git(origin, "add", "-A")
            git(origin, "commit", "-qm", "base")
            work = Path(tmp, "w1")
            git(tmp, "clone", "-q", str(origin), str(work))
            git(work, "checkout", "-qB", "fleet/issue-5")
            (work / "g").write_text("work")
            git(work, "add", "-A")
            git(work, "commit", "-qm", "the attempt")
            self.assertIsNotNone(refused_work.save(work, R, 5, "main"))
            self.assertTrue(refused_work.exists(R, 5))
            nxt = Path(tmp, "w2")
            git(tmp, "clone", "-q", str(origin), str(nxt))
            git(nxt, "checkout", "-qB", "fleet/issue-5", "origin/main")
            self.assertTrue(refused_work.restore(nxt, R, 5, "fleet/issue-5"))
            self.assertEqual((nxt / "g").read_text(), "work")
            self.assertIn("the attempt", git(nxt, "log", "--format=%s", "origin/main..HEAD"))
            refused_work.delete(R, 5)
            self.assertFalse(refused_work.exists(R, 5))


class CheckoutResumeTest(unittest.TestCase):
    """checkout_new_branch against real git: a saved bundle is resumed, except for a core-upgrade item."""

    def checkout(self, tmp, resume):
        origin = Path(tmp, "origin")
        origin.mkdir()
        git(origin, "init", "-q", "-b", "main")
        (origin / "f").write_text("base")
        git(origin, "add", "-A")
        git(origin, "commit", "-qm", "base")
        work = Path(tmp, "w1")
        git(tmp, "clone", "-q", str(origin), str(work))
        git(work, "checkout", "-qB", "fleet/issue-5")
        (work / "g").write_text("old upgrade")
        git(work, "add", "-A")
        git(work, "commit", "-qm", "the saved commit")
        self.assertIsNotNone(refused_work.save(work, R, 5, "main"))
        nxt = Path(tmp, "w2")

        def fake_run(args, cwd=None, env=None, timeout=None):
            if args[:3] == ["gh", "repo", "clone"]:
                args = ["git", "clone", "-q", str(origin), str(nxt)]
            return subprocess.run(args, cwd=cwd, capture_output=True, text=True,
                                  env={**os.environ, "GIT_AUTHOR_NAME": "n", "GIT_AUTHOR_EMAIL": "a@b",
                                       "GIT_COMMITTER_NAME": "n", "GIT_COMMITTER_EMAIL": "a@b"})

        with patch("consumer.implement.make_fleet_dir", return_value=nxt), \
                patch("consumer.implement._run", side_effect=fake_run), \
                patch("consumer.implement.env_for", return_value={}):
            return implement.checkout_new_branch(R, 5, "main", resume=resume)

    def test_a_core_upgrade_item_starts_from_the_default_branch_and_drops_the_bundle(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"FLEET_STATE_DIR": tmp}):
            workdir, _ = self.checkout(tmp, resume=False)
            self.assertEqual(git(workdir, "log", "--format=%s", "origin/main..HEAD"), "")
            self.assertFalse((workdir / "g").exists())
            self.assertFalse(refused_work.exists(R, 5))

    def test_another_item_still_resumes_from_the_bundle(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"FLEET_STATE_DIR": tmp}):
            workdir, _ = self.checkout(tmp, resume=True)
            self.assertIn("the saved commit", git(workdir, "log", "--format=%s", "origin/main..HEAD"))
            self.assertTrue((workdir / "g").exists())

    def test_implement_issue_passes_resume_false_only_for_a_core_upgrade(self):
        from consumer.extensions import KIND_CORE_UPGRADE
        for kind, expected in ((KIND_CORE_UPGRADE, False), (None, True)):
            with patch("consumer.implement.extensions.classify_issue", return_value=kind), \
                    patch("consumer.implement.extensions.wait_before_implement", return_value=None), \
                    patch("consumer.implement.route_to_open_pr", return_value=None), \
                    patch("consumer.implement.checkout_new_branch", side_effect=RuntimeError("stop")) as co:
                with self.assertRaises(RuntimeError):
                    implement.implement_issue(R, 5, "t", "b", "main")
            self.assertEqual(co.call_args.kwargs["resume"], expected)


class NameFailingTestsTest(unittest.TestCase):
    def test_a_named_check_without_identifiers_reruns_once_and_extracts(self):
        res = subprocess.CompletedProcess([], 1, stdout=VITEST_OUT, stderr="")
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "package.json").write_text("{}")
            with patch("consumer.refused_work.run_bounded", return_value=res) as run:
                ids = refused_work.name_failing_tests(Path(tmp), HOOK_NAMES_CHECK_ONLY, 900)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0], ["pnpm", "--filter", "@biffo/cli", "run", "test"])
        self.assertEqual(run.call_args.kwargs["timeout"], 900)
        self.assertEqual(ids, ["src/a.test.ts > s > t", "src/b.test.ts > u > v"])

    def test_no_rerun_when_the_hook_output_already_names_tests(self):
        with patch("consumer.refused_work.run_bounded") as run:
            ids = refused_work.name_failing_tests(WORKDIR, "FAILED a/test_a.py::T::test_x\n✗ test\n", 900)
        run.assert_not_called()
        self.assertEqual(ids, ["a/test_a.py::T::test_x"])


class RefusalIsNeverADecisionTest(Base):
    def run_issue(self, outputs, attempts=2, named=()):
        reasons = iter(outputs)
        with patch("consumer.implement.env_for", return_value=FAKE_ENV), \
                patch("consumer.implement.checkout_new_branch", return_value=(WORKDIR, "b")), \
                patch("consumer.implement.cleanup"), \
                patch("consumer.implement.MAX_ATTEMPTS", attempts), \
                patch("consumer.refused_work.save") as save, \
                patch("consumer.refused_work.name_failing_tests", return_value=list(named)) as rerun, \
                patch("consumer.implement.run_implement", return_value=("DONE", "done")) as run, \
                patch("consumer.implement.commit_push_and_open_pr",
                      side_effect=lambda *a, **k: (None, next(reasons))), \
                patch("consumer.implement.post_comment_on_issue"), \
                patch("consumer.capability_gap.file_capability_gap", return_value=901) as gap, \
                patch("consumer.escalate.fail") as fail:
            implement.implement_issue(R, 5, "t", "b", "main")
        return run, gap, fail, save, rerun

    def test_new_identifiers_retry_and_a_repeat_waits_on_a_gap(self):
        first = "git push failed: refused\nFAILED a/test_a.py::T::test_x\n"
        second = "git push failed: refused\nFAILED a/test_a.py::T::test_y\n"
        run, gap, fail, save, _ = self.run_issue([first, second])
        self.assertEqual(run.call_count, 2)  # new identifiers: retried
        self.assertEqual(save.call_count, 2)  # the work is kept after each refusal
        fail.assert_not_called()  # exhausted push refusal: no decision
        self.assertEqual(self.waits[-1][1], [(fleet_repo(), 901)])
        self.assertEqual(self.comments, [])

    def test_a_repeated_refusal_records_a_gap_wait(self):
        same = "git push failed: refused\nFAILED a/test_a.py::T::test_x\n"
        run, gap, fail, _, _ = self.run_issue([same, same], attempts=3)
        self.assertEqual(run.call_count, 2)
        fail.assert_not_called()
        self.assertEqual(self.waits[0][1], [(fleet_repo(), 901)])

    def test_identifiers_named_by_the_rerun_are_in_the_retry_detail(self):
        briefs = []
        with patch("consumer.implement.build_retry_brief", side_effect=lambda *a, **k: briefs.append(a[3]) or "b"):
            self.run_issue([HOOK_NAMES_CHECK_ONLY, "git push failed: x\nFAILED a/test_a.py::T::test_z\n"],
                           named=["src/a.test.ts > s > t"])
        self.assertEqual(precondition.failing_identifiers(briefs[0]), ["src/a.test.ts > s > t"])


class StartupRerouteOfPushRefusalTest(Base):
    def test_a_parked_item_with_options_from_a_push_refusal_is_rerouted(self):
        self.rec = {"failure": {"agent": "implementer", "outcome": "RETRIES_EXHAUSTED", "cause": "git push failed: x",
                                "detail": "git push failed: x\n\nFailing tests (named by re-running the failed check):\n"
                                          "- src/a.test.ts > s > t\n"}}
        comments = [{"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": "### Option: Human pushes from the existing worktree **Recommended**\nx",
                     "createdAt": "2026-10-15T00:00:00Z"}]

        rows = [{"number": 5, "comments": comments}]

        def gh(repo, args):
            return rows if args[0] == "issue" else []

        with row_comments(rows), patch("consumer.waiting._gh_json", side_effect=gh):
            out = precondition.reroute_needs_human([R])
        self.assertIn("retry with the failing tests as evidence", out[R][0])
        self.assertTrue(self.rec["rerouted"])
        self.assertTrue(any("withdrawn" in c for c in self.comments))

    def test_a_decision_from_something_else_is_left_alone(self):
        self.rec = {"failure": {"agent": "builder", "outcome": "COULD_NOT_FIX", "cause": "x", "detail": "y"}}
        rows = [{"number": 5, "comments": [{"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": "### Option: A\nx"}]}]
        with row_comments(rows), patch("consumer.waiting._gh_json", side_effect=lambda r, a: rows if a[0] == "issue" else []):
            self.assertEqual(precondition.reroute_needs_human([R]), {})


if __name__ == "__main__":
    unittest.main()
