import os
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from consumer import build, dispatch, implement


def completed(returncode=0, stdout="", stderr=""):
    return MagicMock(returncode=returncode, stdout=stdout, stderr=stderr)


FAKE_ENV = {**os.environ, "GH_TOKEN": "fake-token-for-tests"}


class RunFixTest(unittest.TestCase):
    def setUp(self):
        self.workdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.workdir, True)

    def tearDown(self):
        dispatch.cleanup(self.workdir)

    @patch("consumer.build.env_for")
    @patch("consumer.build._run")
    def test_happy_path_returns_token_and_full_text(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV

        def fake_run(args, cwd=None, env=None, timeout=None):
            if args[1:3] == ["-m", "consumer.runner"]:
                Path(args[5]).write_text('{"result": "fixed it.\\nVERDICT: FIXED"}')
                return completed(0)
            return completed(0, stdout="FIXED\n")

        mock_run.side_effect = fake_run
        token, full_text = build.run_fix(self.workdir, "fix this", "owner/repo")
        self.assertEqual(token, "FIXED")
        self.assertIn("fixed it", full_text)

    @patch("consumer.build.env_for")
    @patch("consumer.build._run")
    def test_output_path_is_never_inside_the_subject_workdir(self, mock_run, mock_env):
        # Fail-first target: the output file used to be written
        # straight into workdir, so this module's own git add -A picked it up and
        # committed builder-output.json to `dev` for real.
        mock_env.return_value = FAKE_ENV
        seen_paths = []

        def fake_run(args, cwd=None, env=None, timeout=None):
            if args[1:3] == ["-m", "consumer.runner"]:
                path = Path(args[5])
                seen_paths.append(path)
                path.write_text('{"result": "VERDICT: FIXED"}')
                return completed(0)
            return completed(0, stdout="FIXED\n")

        mock_run.side_effect = fake_run
        build.run_fix(self.workdir, "fix this", "owner/repo")

        self.assertEqual(len(seen_paths), 1)
        self.assertFalse(seen_paths[0].parent.is_relative_to(self.workdir))

    @patch("consumer.build.env_for")
    @patch("consumer.build._run")
    def test_no_output_returns_none_with_explanation(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(1)
        token, full_text = build.run_fix(self.workdir, "fix this", "owner/repo")
        self.assertIsNone(token)
        self.assertIn("no output at all", full_text)


class BuildFixBriefTest(unittest.TestCase):
    def test_includes_title_findings_and_subject_path(self):
        brief = build.build_fix_brief("the title", "the findings text", Path("/tmp/x"))
        self.assertIn("the title", brief)
        self.assertIn("the findings text", brief)
        self.assertIn("/tmp/x", brief)

    def test_forbids_committing_in_the_brief_itself(self):
        brief = build.build_fix_brief("t", "f", Path("/tmp/x"))
        self.assertIn("do not commit or push", brief)

    def test_narrows_gate_to_the_named_failing_test(self):
        for brief in (build.build_fix_brief("t", "f", Path("/tmp/x")),
                      build.build_retry_brief("t", "f", Path("/tmp/x"), "failed")):
            self.assertIn("run only the failing test", brief)
            self.assertNotIn("scripts/verify.sh", brief)
            self.assertIn("pg-test lane", brief)  # the lane stays forbidden ...
            self.assertIn("is still one test: run just it against", brief)  # ... one named PG test runs through the harness
            self.assertIn("Never call docker yourself", brief)

    def test_install_status_included_when_given(self):
        brief = build.build_fix_brief("t", "f", Path("/tmp/x"), "npm ci succeeded")
        self.assertIn("npm ci succeeded", brief)


class CommitAndPushTest(unittest.TestCase):
    def setUp(self):
        self.workdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.workdir, True)

    def tearDown(self):
        dispatch.cleanup(self.workdir)

    @patch("consumer.build.env_for")
    @patch("consumer.build._run")
    def test_empty_diff_refuses_to_commit(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.side_effect = [completed(0), completed(0, stdout=""), completed(0, stdout="0\n")]  # add, status, ahead
        pushed, reason = build.commit_and_push(self.workdir, "some-branch", "owner/repo")
        self.assertFalse(pushed)
        self.assertIn("no real diff", reason)
        self.assertEqual(mock_run.call_count, 3)  # never reaches commit/push

    @patch("consumer.build.env_for")
    @patch("consumer.build._run")
    def test_real_diff_commits_and_pushes(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.side_effect = [completed(0), completed(0, stdout=" M file.py\n"), completed(0), completed(0), completed(0)]
        pushed, reason = build.commit_and_push(self.workdir, "some-branch", "owner/repo")
        self.assertTrue(pushed)
        self.assertEqual(reason, "pushed")
        push_call = mock_run.call_args_list[-1]
        self.assertIn("HEAD:some-branch", push_call[0][0])
        self.assertEqual(push_call.kwargs.get("env", {}).get("GH_TOKEN"), FAKE_ENV["GH_TOKEN"])
        self.assertNotEqual(push_call.kwargs["env"].get("TMPDIR"), FAKE_ENV.get("TMPDIR"))

    @patch("consumer.build.env_for")
    @patch("consumer.build._run")
    def test_push_failure_is_reported_not_swallowed(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.side_effect = [
            completed(0), completed(0, stdout=" M file.py\n"), completed(0), completed(0),
            completed(1, stderr="! [remote rejected] pre-push hook declined"),
        ]
        pushed, reason = build.commit_and_push(self.workdir, "some-branch", "owner/repo")
        self.assertFalse(pushed)
        self.assertIn("pre-push hook declined", reason)


class FixBrokenPrTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.poll.fetch_pr", return_value={})
        p.start()
        self.addCleanup(p.stop)
        d = patch("consumer.build.apply_route")  # COULD_NOT_FIX is needs-human through its route (escalate.fail)
        self.route = d.start()
        self.addCleanup(d.stop)

    @patch("consumer.build.env_for")
    @patch("consumer.build.cleanup")
    @patch("consumer.build.commit_and_push")
    @patch("consumer.build.run_fix")
    @patch("consumer.build.checkout_pr_branch")
    @patch("consumer.build.post_comment")
    def test_fixed_verdict_with_successful_push(
        self, mock_comment, mock_checkout, mock_run_fix, mock_push, mock_cleanup, mock_env
    ):
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run_fix.return_value = ("FIXED", "I fixed it and verified")
        mock_push.return_value = (True, "pushed")
        mock_env.return_value = FAKE_ENV

        outcome = build.fix_broken_pr("owner/repo", 5, "some-branch", "title", "Prosecutor verdict: **BROKEN**\n\nsome findings")

        mock_push.assert_called_once_with(Path("/tmp/fake-workdir"), "some-branch", "owner/repo")
        self.assertIn("FIXED", outcome)
        self.assertIn("pushed", outcome)
        mock_comment.assert_not_called()  # a real fix speaks for itself via the new synchronize event
        mock_cleanup.assert_called_once_with(Path("/tmp/fake-workdir"))

    @patch("consumer.build.env_for")
    @patch("consumer.build.cleanup")
    @patch("consumer.build.commit_and_push")
    @patch("consumer.build.run_fix")
    @patch("consumer.build.checkout_pr_branch")
    @patch("consumer.build.post_comment")
    def test_could_not_fix_retries_once_then_comments_and_does_not_push(
        self, mock_comment, mock_checkout, mock_run_fix, mock_push, mock_cleanup, mock_env
    ):
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run_fix.return_value = ("COULD_NOT_FIX", "needs a design decision I can't make")
        mock_env.return_value = FAKE_ENV

        outcome = build.fix_broken_pr("owner/repo", 5, "some-branch", "title", "Prosecutor verdict: **BROKEN**\n\nsome findings")

        # One real attempt, one self-correction retry -- hardcoded to 2, not
        # build.MAX_ATTEMPTS, so this actually catches a regression to the constant itself.
        self.assertEqual(mock_run_fix.call_count, 2)
        mock_push.assert_not_called()
        mock_comment.assert_not_called()  # fail() posts the one comment
        self.assertIn("COULD_NOT_FIX", outcome)
        self.assertIn("after 2 attempts", outcome)
        self.route.assert_called_once()  # no fleet-detected fault: stalled, never a DECISION
        self.assertEqual(self.route.call_args.args[:2], ("builder", "COULD_NOT_FIX"))
        self.assertIn("needs a design decision", self.route.call_args.kwargs["detail"])
        self.assertEqual(self.route.call_args.kwargs["cause"], "builder verdict: COULD_NOT_FIX")

    @patch("consumer.build.env_for")
    @patch("consumer.build.cleanup")
    @patch("consumer.build.commit_and_push")
    @patch("consumer.build.run_fix")
    @patch("consumer.build.checkout_pr_branch")
    @patch("consumer.build.post_comment")
    def test_fixed_verdict_but_push_fails_retries_once_then_reports_not_silent(
        self, mock_comment, mock_checkout, mock_run_fix, mock_push, mock_cleanup, mock_env
    ):
        # Same silent-failure class fixed in decide.py/closure.py: a FIXED verdict whose
        # push actually failed must not read as if the fix landed -- and now gets one
        # retry before giving up (a transient CI condition that a
        # fresh clone, moments later, does not reproduce).
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run_fix.return_value = ("FIXED", "I fixed it")
        mock_push.return_value = (False, "git push failed: remote rejected")
        mock_env.return_value = FAKE_ENV

        outcome = build.fix_broken_pr("owner/repo", 5, "some-branch", "title", "Prosecutor verdict: **BROKEN**\n\nsome findings")

        self.assertEqual(mock_run_fix.call_count, 2)
        self.assertEqual(mock_push.call_count, 2)
        mock_comment.assert_not_called()
        self.assertIn("remote rejected", self.route.call_args.kwargs["detail"])
        self.assertIn("not pushed", outcome)

    @patch("consumer.build.env_for")
    @patch("consumer.build.cleanup")
    @patch("consumer.build.commit_and_push")
    @patch("consumer.build.run_fix")
    @patch("consumer.build.checkout_pr_branch")
    @patch("consumer.build.post_comment")
    def test_self_correction_on_second_attempt_pushes_and_never_comments(
        self, mock_comment, mock_checkout, mock_run_fix, mock_push, mock_cleanup, mock_env
    ):
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run_fix.side_effect = [
            ("FIXED", "I fixed it"),
            ("FIXED", "fixed the transient failure and verified"),
        ]
        mock_push.side_effect = [
            (False, "git push failed: transient CI test failure"),
            (True, "pushed"),
        ]
        mock_env.return_value = FAKE_ENV

        outcome = build.fix_broken_pr("owner/repo", 5, "some-branch", "title", "Prosecutor verdict: **BROKEN**\n\nsome findings")

        self.assertEqual(mock_run_fix.call_count, 2)
        self.assertEqual(mock_push.call_count, 2)
        second_brief = mock_run_fix.call_args_list[1][0][1]
        self.assertIn("transient CI test failure", second_brief)
        mock_comment.assert_not_called()
        self.assertIn("FIXED", outcome)
        self.assertIn("self-correcting", outcome)

    @patch("consumer.build.env_for")
    @patch("consumer.build.cleanup")
    @patch("consumer.build.commit_and_push")
    @patch("consumer.build.run_fix")
    @patch("consumer.build.checkout_pr_branch")
    @patch("consumer.build.post_comment")
    def test_gate_failure_in_push_goes_back_to_builder_before_parking(
        self, mock_comment, mock_checkout, mock_run_fix, mock_push, mock_cleanup, mock_env
    ):
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run_fix.return_value = ("FIXED", "done")
        mock_push.side_effect = [
            (False, "git push failed: ruff E501 line too long (104 > 100)"),
            (True, "pushed"),
        ]
        mock_env.return_value = FAKE_ENV

        outcome = build.fix_broken_pr("owner/repo", 5, "some-branch", "title", "Prosecutor verdict: **BROKEN**\n\nsome findings")

        self.assertEqual(mock_run_fix.call_count, 2)
        self.assertIn("E501", mock_run_fix.call_args_list[1][0][1])  # hook output reaches the builder
        self.assertEqual([c.args[:2] for c in self.route.call_args_list], [("builder", "FIXED")])  # not stalled
        mock_comment.assert_not_called()
        self.assertIn("FIXED", outcome)

    @patch("consumer.build.env_for")
    @patch("consumer.build.cleanup")
    @patch("consumer.build.run_fix")
    @patch("consumer.build.checkout_pr_branch")
    def test_cleanup_runs_even_if_fix_raises(self, mock_checkout, mock_run_fix, mock_cleanup, mock_env):
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run_fix.side_effect = RuntimeError("boom")
        mock_env.return_value = FAKE_ENV

        with self.assertRaises(RuntimeError):
            build.fix_broken_pr("owner/repo", 5, "some-branch", "title", "Prosecutor verdict: **BROKEN**\n\nsome findings")

        mock_cleanup.assert_called_once_with(Path("/tmp/fake-workdir"))

    @patch("consumer.build.env_for")
    @patch("consumer.build.install_dependencies")
    @patch("consumer.build.cleanup")
    @patch("consumer.build.commit_and_push")
    @patch("consumer.build.run_fix")
    @patch("consumer.build.checkout_pr_branch")
    @patch("consumer.build.post_comment")
    def test_install_dependencies_runs_and_its_status_reaches_the_brief(
        self, mock_comment, mock_checkout, mock_run_fix, mock_push, mock_cleanup, mock_install, mock_env
    ):
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run_fix.return_value = ("FIXED", "I fixed it and verified")
        mock_push.return_value = (True, "pushed")
        mock_install.return_value = "npm ci succeeded"
        mock_env.return_value = FAKE_ENV

        build.fix_broken_pr("owner/repo", 5, "some-branch", "title", "Prosecutor verdict: **BROKEN**\n\nsome findings")

        mock_install.assert_called_once()
        self.assertEqual(mock_install.call_args[0][0], Path("/tmp/fake-workdir"))
        passed_brief = mock_run_fix.call_args[0][1]
        self.assertIn("npm ci succeeded", passed_brief)


class NoDiffRecoveryTest(unittest.TestCase):
    """A builder run with no diff re-runs or updates the PR before it goes to needs-human."""

    def setUp(self):
        for target, kw in (("consumer.build.apply_route", {}), ("consumer.build.cleanup", {}),
                           ("consumer.build.env_for", {"return_value": FAKE_ENV}),
                           ("consumer.build.install_dependencies", {"return_value": ""}),
                           ("consumer.build.update_from_base", {}),
                           ("consumer.build.pr_owner_input_section", {"return_value": ""}),
                           ("consumer.build.checkout_pr_branch", {"return_value": Path("/tmp/fake-workdir")}),
                           ("consumer.build.write_dispatch_status", {}),
                           ("consumer.build.run_fix", {"return_value": ("FIXED", "nothing to change")}),
                           ("consumer.build.commit_and_push", {"return_value": (False, "no real diff to commit")}),
                           ("consumer.decide.current_head_sha", {"return_value": "abc12345"}),
                           ("consumer.decide.wait_for_checks", {}),
                           ("consumer.decide.ci_failure_brief", {"return_value": "\n\nERR_PNPM_RECURSIVE_RUN_FIRST_FAIL"})):
            p = patch(target, **kw)
            setattr(self, target.rsplit(".", 1)[1], p.start())
            self.addCleanup(p.stop)

    def _checks(self, behind, attempt):
        d = [{"name": "JS", "job_id": 9, "run_id": 3, "runner_lost": None, "attempt": attempt}]
        p1 = patch("consumer.decide.behind_base", return_value=behind)
        p2 = patch("consumer.decide.failed_check_details", return_value=d)
        p3 = patch("consumer.decide.rerun_jobs", return_value=True)
        self.behind_base, self.details, rerun = p1.start(), p2.start(), p3.start()
        for p in (p1, p2, p3):
            self.addCleanup(p.stop)
        return rerun

    def test_fixed_without_diff_at_base_reruns_the_check_and_waits(self):
        rerun = self._checks(behind=False, attempt=1)
        out = build.fix_broken_pr("o/r", 5, "br", "t", "f")
        rerun.assert_called_once_with("o/r", [(3, 9)])
        self.wait_for_checks.assert_called_once()
        self.assertEqual(self.wait_for_checks.call_args.args[:3], ("o/r", 5, "abc12345"))
        self.apply_route.assert_not_called()  # not needs-human
        self.assertEqual(self.run_fix.call_count, 1)
        self.assertIn("re-ran JS", out)

    def test_rerun_failing_again_at_same_head_goes_to_needs_human_with_log_lines(self):
        rerun = self._checks(behind=False, attempt=2)
        build.fix_broken_pr("o/r", 5, "br", "t", "f")
        rerun.assert_not_called()
        self.wait_for_checks.assert_not_called()
        self.assertEqual(self.apply_route.call_args.args[:2], ("builder", "COULD_NOT_FIX"))
        self.assertIn("ERR_PNPM_RECURSIVE_RUN_FIRST_FAIL", self.apply_route.call_args.kwargs["detail"])
        self.assertIn("nothing to change", self.apply_route.call_args.kwargs["detail"])

    def test_behind_base_is_updated_from_base_not_rerun(self):
        rerun = self._checks(behind=True, attempt=1)
        with patch("consumer.decide.update_branch", return_value=True) as upd, \
                patch("consumer.decide.head_after_update", return_value="new67890"):
            out = build.fix_broken_pr("o/r", 5, "br", "t", "f")
        upd.assert_called_once_with("o/r", 5)
        rerun.assert_not_called()
        self.assertEqual(self.wait_for_checks.call_args.args[:3], ("o/r", 5, "new67890"))
        self.apply_route.assert_not_called()
        self.assertIn("updated from base", out)


if __name__ == "__main__":
    unittest.main()


class FleetDispatchFileRealGitTest(unittest.TestCase):
    """Real git, local only: the dispatch file never shows up and tracked copies are dropped."""

    def _repo(self):
        import subprocess
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        def git(*a):
            return subprocess.run(["git", *a], cwd=d, capture_output=True, text=True, check=True).stdout
        git("init", "-q")
        git("config", "user.email", "t@t")
        git("config", "user.name", "t")
        (d / "sub").mkdir()
        (d / ".fleet-dispatch.json").write_text("{}")
        (d / "sub" / ".fleet-dispatch.json").write_text("{}")
        (d / "a.txt").write_text("a")
        git("add", "-A")
        git("commit", "-q", "-m", "init")
        return d, git

    def _stub(self, module, d):
        import subprocess
        real = subprocess.run
        calls = []
        def fake_run(args, cwd=None, env=None, timeout=None):
            if args[:2] in (["git", "push"], ["gh", "pr"]):
                calls.append(args)
                return subprocess.CompletedProcess(args, 0, "https://github.com/o/r/pull/1\n", "")
            if args[:2] == ["git", "rev-list"]:
                return subprocess.CompletedProcess(args, 0, "0\n", "")
            return real(args, cwd=cwd, capture_output=True, text=True)
        return patch.multiple(module, _run=fake_run, env_for=lambda r: FAKE_ENV,
                              push_env=lambda w, e: (e, None)), calls

    def test_status_file_is_written_inside_dot_git_and_invisible(self):
        import subprocess
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        subprocess.run(["git", "init", "-q"], cwd=d, check=True)
        dispatch.write_dispatch_status(d, "o/r", 1, "building")
        self.assertTrue((d / ".git" / "fleet-dispatch.json").exists())
        out = subprocess.run(["git", "status", "--porcelain"], cwd=d, capture_output=True, text=True).stdout
        self.assertEqual(out, "")

    def test_dispatch_status_alone_is_no_real_diff(self):
        d, git = self._repo()
        (d / ".fleet-dispatch.json").unlink()
        (d / "sub" / ".fleet-dispatch.json").unlink()
        dispatch.write_dispatch_status(d, "o/r", 1, "building")
        p, _ = self._stub(build, d)
        with p:
            ok, reason = build.commit_and_push(d, "b", "o/r")
        self.assertFalse(ok)
        self.assertIn("no real diff", reason)

    def test_deletion_of_dispatch_file_alone_is_no_real_diff(self):
        d, git = self._repo()
        git("rm", "-q", ".fleet-dispatch.json")
        p, _ = self._stub(build, d)
        with p:
            ok, reason = build.commit_and_push(d, "b", "o/r")
        self.assertFalse(ok)
        self.assertIn("no real diff", reason)

    def test_build_commits_change_and_deletes_tracked_copies(self):
        d, git = self._repo()
        (d / "a.txt").write_text("changed")
        p, _ = self._stub(build, d)
        with p:
            ok, _ = build.commit_and_push(d, "b", "o/r")
        self.assertTrue(ok)
        self.assertEqual(git("ls-files").split(), ["a.txt"])

    def test_implement_commits_change_and_deletes_tracked_copies(self):
        d, git = self._repo()
        (d / "a.txt").write_text("changed")
        p, _ = self._stub(implement, d)
        with p, patch.object(implement, "collect_trailers", return_value=[]):
            url, _ = implement.commit_push_and_open_pr(d, "b", "o/r", 5, "t", "main")
        self.assertIsNotNone(url)
        self.assertEqual(git("ls-files").split(), ["a.txt"])


class CommitPushTmpdirTest(unittest.TestCase):
    def test_commit_and_push_runs_with_agent_tmpdir(self):
        from unittest import mock
        from consumer import build

        seen = {}

        def fake(workdir, head_ref, repo, env):
            seen["tmpdir"] = env.get("TMPDIR")
            seen["tf"] = env.get("TF_PLUGIN_CACHE_DIR")
            return True, "pushed"

        with mock.patch.object(build, "_commit_and_push", fake), mock.patch.object(build, "env_for", lambda r: {"PATH": "/usr/bin"}):
            self.assertEqual(build.commit_and_push(Path("."), "h", "o/r"), (True, "pushed"))
        self.assertTrue(seen["tmpdir"])
        self.assertTrue(seen["tf"])
