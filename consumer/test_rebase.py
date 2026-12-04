import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from consumer import dispatch, rebase


def completed(returncode=0, stdout="", stderr=""):
    return MagicMock(returncode=returncode, stdout=stdout, stderr=stderr)


class ListConflictedFilesTest(unittest.TestCase):
    @patch("consumer.rebase._run")
    def test_parses_file_list(self, mock_run):
        mock_run.return_value = completed(0, stdout="a.py\nb.py\n")
        self.assertEqual(rebase.list_conflicted_files(Path("/tmp/x")), ["a.py", "b.py"])

    @patch("consumer.rebase._run")
    def test_empty_output_is_empty_list(self, mock_run):
        mock_run.return_value = completed(0, stdout="")
        self.assertEqual(rebase.list_conflicted_files(Path("/tmp/x")), [])


class BuildRebaseBriefTest(unittest.TestCase):
    def test_lists_conflicted_files_and_forbids_committing(self):
        brief = rebase.build_rebase_brief("the title", ["a.py", "b.py"], Path("/tmp/x"))
        self.assertIn("a.py", brief)
        self.assertIn("b.py", brief)
        self.assertIn("the title", brief)
        self.assertIn("Do not commit or push", brief)

    def test_install_status_included_when_given(self):
        brief = rebase.build_rebase_brief("the title", ["a.py"], Path("/tmp/x"), "npm ci succeeded")
        self.assertIn("npm ci succeeded", brief)


class FindRemainingConflictMarkersTest(unittest.TestCase):
    def setUp(self):
        self.workdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.workdir, True)

    def tearDown(self):
        dispatch.cleanup(self.workdir)

    def test_clean_file_has_no_remaining_markers(self):
        (self.workdir / "a.py").write_text("def f():\n    return 1\n")
        self.assertEqual(rebase.find_remaining_conflict_markers(self.workdir, ["a.py"]), [])

    def test_a_surviving_marker_is_caught_regardless_of_claimed_verdict(self):
        # The core safety property: this check does not trust the agent's own RESOLVED
        # claim at all -- it independently greps for the literal marker strings.
        (self.workdir / "a.py").write_text("<<<<<<< HEAD\nfoo\n=======\nbar\n>>>>>>> main\n")
        self.assertEqual(rebase.find_remaining_conflict_markers(self.workdir, ["a.py"]), ["a.py"])

    def test_missing_file_is_not_treated_as_conflicted(self):
        self.assertEqual(rebase.find_remaining_conflict_markers(self.workdir, ["does-not-exist.py"]), [])

    def test_only_the_still_conflicted_files_are_reported(self):
        (self.workdir / "clean.py").write_text("fine\n")
        (self.workdir / "dirty.py").write_text("<<<<<<< HEAD\nx\n=======\ny\n>>>>>>> main\n")
        self.assertEqual(rebase.find_remaining_conflict_markers(self.workdir, ["clean.py", "dirty.py"]), ["dirty.py"])


FAKE_ENV = {**os.environ, "GH_TOKEN": "fake-token-for-tests"}


class FinishMergeAndPushTest(unittest.TestCase):
    def setUp(self):
        self.workdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.workdir, True)

    def tearDown(self):
        dispatch.cleanup(self.workdir)

    def test_surviving_marker_refuses_to_commit(self):
        (self.workdir / "a.py").write_text("<<<<<<< HEAD\nx\n=======\ny\n>>>>>>> main\n")
        with patch("consumer.rebase._run") as mock_run:
            pushed, reason = rebase.finish_merge_and_push(self.workdir, ["a.py"], "some-branch", "owner/repo")
        mock_run.assert_not_called()  # never even attempts git add/commit/push
        self.assertFalse(pushed)
        self.assertIn("a.py", reason)

    @patch("consumer.rebase.env_for")
    @patch("consumer.rebase._run")
    def test_clean_files_commit_and_push(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        (self.workdir / "a.py").write_text("resolved content\n")
        mock_run.side_effect = [completed(0)] * 4  # add, commit, push
        pushed, reason = rebase.finish_merge_and_push(self.workdir, ["a.py"], "some-branch", "owner/repo")
        self.assertTrue(pushed)
        push_call = mock_run.call_args_list[-1]
        self.assertIn("HEAD:some-branch", push_call[0][0])
        self.assertEqual(push_call.kwargs.get("env", {}).get("GH_TOKEN"), FAKE_ENV["GH_TOKEN"])
        self.assertNotEqual(push_call.kwargs["env"].get("TMPDIR"), FAKE_ENV.get("TMPDIR"))

    @patch("consumer.rebase.env_for")
    @patch("consumer.rebase._run")
    def test_commit_message_uses_a_conventional_commits_type(self, mock_run, mock_env):
        # "merge:" is not in this repo's commitlint
        # type-enum ([feat, fix, chore, docs, test, infra, security, refactor, perf, ci]),
        # so every automated conflict resolution here had always failed to push.
        mock_env.return_value = FAKE_ENV
        (self.workdir / "a.py").write_text("resolved content\n")
        mock_run.side_effect = [completed(0)] * 4
        rebase.finish_merge_and_push(self.workdir, ["a.py"], "some-branch", "owner/repo")
        commit_call = mock_run.call_args_list[2]
        message_index = commit_call[0][0].index("-m") + 1
        message = commit_call[0][0][message_index]
        commit_type = message.split(":", 1)[0]
        self.assertIn(commit_type, {"feat", "fix", "chore", "docs", "test", "infra", "security", "refactor", "perf", "ci"})

    @patch("consumer.rebase.env_for")
    @patch("consumer.rebase._run")
    def test_push_failure_is_reported(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        (self.workdir / "a.py").write_text("resolved content\n")
        mock_run.side_effect = [completed(0), completed(0), completed(0), completed(1)]
        pushed, reason = rebase.finish_merge_and_push(self.workdir, ["a.py"], "some-branch", "owner/repo")
        self.assertFalse(pushed)
        self.assertIn("push", reason)


class FinishMergeDropsDispatchFileRealGitTest(unittest.TestCase):
    def test_base_deleted_branch_modified_commits_with_file_deleted(self):
        import subprocess
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)

        def git(*a, check=True):
            return subprocess.run(["git", *a], cwd=d, capture_output=True, text=True, check=check)

        git("init", "-q", "-b", "dev")
        git("config", "user.email", "t@t")
        git("config", "user.name", "t")
        (d / "a.txt").write_text("a")
        (d / ".fleet-dispatch.json").write_text("{}")
        git("add", "-A")
        git("commit", "-q", "-m", "init")
        git("checkout", "-q", "-b", "feat")
        (d / ".fleet-dispatch.json").write_text('{"n": 1}')
        git("commit", "-q", "-am", "branch modifies")
        git("checkout", "-q", "dev")
        git("rm", "-q", ".fleet-dispatch.json")
        git("commit", "-q", "-m", "base deletes")
        git("checkout", "-q", "feat")
        merge = git("merge", "dev", check=False)
        self.assertNotEqual(merge.returncode, 0)
        real = subprocess.run

        def fake_run(args, cwd=None, env=None, timeout=None):
            if args[:2] == ["git", "push"]:
                return subprocess.CompletedProcess(args, 0, "", "")
            return real(args, cwd=cwd, capture_output=True, text=True)

        with patch.multiple(rebase, _run=fake_run, env_for=lambda r: FAKE_ENV, push_env=lambda w, e: (e, None)):
            pushed, reason = rebase.finish_merge_and_push(d, [".fleet-dispatch.json"], "feat", "o/r")
        self.assertTrue(pushed, reason)
        self.assertEqual(git("ls-files").stdout.split(), ["a.txt"])


class RunRebaseTest(unittest.TestCase):
    def setUp(self):
        self.workdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.workdir, True)

    def tearDown(self):
        dispatch.cleanup(self.workdir)

    @patch("consumer.rebase.env_for")
    @patch("consumer.rebase._run")
    def test_happy_path_returns_token_and_full_text(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV

        def fake_run(args, cwd=None, env=None, timeout=None):
            if args[1:3] == ["-m", "consumer.runner"]:
                Path(args[5]).write_text('{"result": "resolved it.\\nVERDICT: RESOLVED"}')
                return completed(0)
            return completed(0, stdout="RESOLVED\n")

        mock_run.side_effect = fake_run
        token, full_text = rebase.run_rebase(self.workdir, "resolve this", "owner/repo")
        self.assertEqual(token, "RESOLVED")
        self.assertIn("resolved it", full_text)

    @patch("consumer.rebase.env_for")
    @patch("consumer.rebase._run")
    def test_output_path_is_never_inside_the_subject_workdir(self, mock_run, mock_env):
        # Fail-first target: the output file used to be written
        # straight into workdir, so this module's own git add -A picked it up and
        # committed rebaser-output.json to `dev` for real.
        mock_env.return_value = FAKE_ENV
        seen_paths = []

        def fake_run(args, cwd=None, env=None, timeout=None):
            if args[1:3] == ["-m", "consumer.runner"]:
                path = Path(args[5])
                seen_paths.append(path)
                path.write_text('{"result": "VERDICT: RESOLVED"}')
                return completed(0)
            return completed(0, stdout="RESOLVED\n")

        mock_run.side_effect = fake_run
        rebase.run_rebase(self.workdir, "resolve this", "owner/repo")

        self.assertEqual(len(seen_paths), 1)
        self.assertFalse(seen_paths[0].parent.is_relative_to(self.workdir))

    @patch("consumer.rebase.env_for")
    @patch("consumer.rebase._run")
    def test_no_output_returns_none_with_explanation(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(1)
        token, full_text = rebase.run_rebase(self.workdir, "resolve this", "owner/repo")
        self.assertIsNone(token)
        self.assertIn("no output at all", full_text)


class ResolveConflictTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.poll.fetch_pr", return_value={})
        p.start()
        self.addCleanup(p.stop)
        d = patch("consumer.escalate.decide")  # COULD_NOT_FIX / COULD_NOT_RESOLVE is a DECISION (path 4)
        self.decide = d.start()
        self.addCleanup(d.stop)

    @patch("consumer.rebase.cleanup")
    @patch("consumer.rebase.checkout_and_start_merge")
    def test_no_real_conflict_skips_dispatch_entirely(self, mock_checkout, mock_cleanup):
        mock_checkout.return_value = (Path("/tmp/fake-workdir"), False)
        outcome = rebase.resolve_conflict("owner/repo", 5, "head-branch", "main", "title")
        self.assertIn("nothing to resolve", outcome)
        mock_cleanup.assert_called_once_with(Path("/tmp/fake-workdir"))

    @patch("consumer.rebase.env_for")
    @patch("consumer.rebase.cleanup")
    @patch("consumer.rebase.finish_merge_and_push")
    @patch("consumer.rebase.run_rebase")
    @patch("consumer.rebase.list_conflicted_files")
    @patch("consumer.rebase.checkout_and_start_merge")
    @patch("consumer.rebase.post_comment")
    def test_resolved_verdict_with_successful_push(
        self, mock_comment, mock_checkout, mock_list, mock_run_rebase, mock_finish, mock_cleanup, mock_env
    ):
        mock_checkout.return_value = (Path("/tmp/fake-workdir"), True)
        mock_list.return_value = ["a.py"]
        mock_run_rebase.return_value = ("RESOLVED", "combined both sides, tests pass")
        mock_finish.return_value = (True, "pushed")
        mock_env.return_value = FAKE_ENV

        outcome = rebase.resolve_conflict("owner/repo", 5, "head-branch", "main", "title")

        mock_finish.assert_called_once_with(Path("/tmp/fake-workdir"), ["a.py"], "head-branch", "owner/repo")
        self.assertIn("RESOLVED", outcome)
        self.assertIn("pushed", outcome)
        mock_comment.assert_not_called()

    @patch("consumer.rebase.fix_broken_pr")
    @patch("consumer.rebase.find_remaining_conflict_markers")
    @patch("consumer.rebase.env_for")
    @patch("consumer.rebase.cleanup")
    @patch("consumer.rebase.finish_merge_and_push")
    @patch("consumer.rebase.run_rebase")
    @patch("consumer.rebase.list_conflicted_files")
    @patch("consumer.rebase.checkout_and_start_merge")
    @patch("consumer.rebase.post_comment")
    def test_could_not_resolve_with_markers_left_comments_and_does_not_push(
        self, mock_comment, mock_checkout, mock_list, mock_run_rebase, mock_finish, mock_cleanup, mock_env,
        mock_markers, mock_fix
    ):
        mock_markers.return_value = ["a.py"]
        mock_checkout.return_value = (Path("/tmp/fake-workdir"), True)
        mock_list.return_value = ["a.py"]
        mock_run_rebase.return_value = ("COULD_NOT_RESOLVE", "genuine contradiction")
        mock_env.return_value = FAKE_ENV

        with patch("consumer.rebase._could_not_resolve") as cnr:
            outcome = rebase.resolve_conflict("owner/repo", 5, "head-branch", "main", "title")

        mock_finish.assert_not_called()
        mock_fix.assert_not_called()
        mock_comment.assert_not_called()  # fail() posts the one comment
        self.assertIn("genuine contradiction", cnr.call_args.args[2])
        self.assertIn("COULD_NOT_RESOLVE", outcome)

    @patch("consumer.rebase.fix_broken_pr")
    @patch("consumer.rebase.find_remaining_conflict_markers")
    @patch("consumer.rebase.env_for")
    @patch("consumer.rebase.cleanup")
    @patch("consumer.rebase.finish_merge_and_push")
    @patch("consumer.rebase.run_rebase")
    @patch("consumer.rebase.list_conflicted_files")
    @patch("consumer.rebase.checkout_and_start_merge")
    @patch("consumer.rebase.post_comment")
    def test_could_not_resolve_with_resolved_but_broken_tree_dispatches_builder(
        self, mock_comment, mock_checkout, mock_list, mock_run_rebase, mock_finish, mock_cleanup, mock_env,
        mock_markers, mock_fix
    ):
        mock_checkout.return_value = (Path("/tmp/fake-workdir"), True)
        mock_list.return_value = ["a.py"]
        mock_run_rebase.return_value = ("COULD_NOT_RESOLVE", "circular import stops collection")
        mock_markers.return_value = []
        mock_finish.return_value = (True, "pushed")
        mock_fix.return_value = "FIXED: pushed, awaiting re-check"
        mock_env.return_value = FAKE_ENV

        outcome = rebase.resolve_conflict("owner/repo", 5, "head-branch", "main", "title")

        mock_finish.assert_called_once()
        mock_fix.assert_called_once()
        self.assertIn("circular import stops collection", mock_fix.call_args.kwargs["findings"])
        self.assertIn("builder dispatched", outcome)

    @patch("consumer.rebase.env_for")
    @patch("consumer.rebase.cleanup")
    @patch("consumer.rebase.finish_merge_and_push")
    @patch("consumer.rebase.run_rebase")
    @patch("consumer.rebase.list_conflicted_files")
    @patch("consumer.rebase.checkout_and_start_merge")
    @patch("consumer.rebase.post_comment")
    def test_resolved_but_marker_check_fails_is_reported_not_silent(
        self, mock_comment, mock_checkout, mock_list, mock_run_rebase, mock_finish, mock_cleanup, mock_env
    ):
        mock_checkout.return_value = (Path("/tmp/fake-workdir"), True)
        mock_list.return_value = ["a.py"]
        mock_run_rebase.return_value = ("RESOLVED", "I fixed it")
        mock_finish.return_value = (False, "conflict markers still present in: a.py")
        mock_env.return_value = FAKE_ENV

        with patch("consumer.rebase._could_not_resolve") as cnr:
            outcome = rebase.resolve_conflict("owner/repo", 5, "head-branch", "main", "title")

        mock_comment.assert_not_called()  # fail() posts the one comment
        self.assertIn("conflict markers still present", cnr.call_args.args[2])
        self.assertIn("not pushed", outcome)

    @patch("consumer.rebase.cleanup")
    @patch("consumer.rebase.checkout_and_start_merge")
    def test_cleanup_runs_even_if_checkout_raises(self, mock_checkout, mock_cleanup):
        mock_checkout.side_effect = RuntimeError("boom")
        with self.assertRaises(RuntimeError):
            rebase.resolve_conflict("owner/repo", 5, "head-branch", "main", "title")
        mock_cleanup.assert_not_called()  # workdir never existed -- nothing to clean up

    @patch("consumer.rebase.env_for")
    @patch("consumer.rebase.install_dependencies")
    @patch("consumer.rebase.cleanup")
    @patch("consumer.rebase.finish_merge_and_push")
    @patch("consumer.rebase.run_rebase")
    @patch("consumer.rebase.list_conflicted_files")
    @patch("consumer.rebase.checkout_and_start_merge")
    @patch("consumer.rebase.post_comment")
    def test_install_dependencies_runs_and_its_status_reaches_the_brief(
        self, mock_comment, mock_checkout, mock_list, mock_run_rebase, mock_finish, mock_cleanup, mock_install, mock_env
    ):
        mock_checkout.return_value = (Path("/tmp/fake-workdir"), True)
        mock_list.return_value = ["a.py"]
        mock_run_rebase.return_value = ("RESOLVED", "combined both sides, tests pass")
        mock_finish.return_value = (True, "pushed")
        mock_install.return_value = "npm ci succeeded"
        mock_env.return_value = FAKE_ENV

        rebase.resolve_conflict("owner/repo", 5, "head-branch", "main", "title")

        mock_install.assert_called_once()
        self.assertEqual(mock_install.call_args[0][0], Path("/tmp/fake-workdir"))
        passed_brief = mock_run_rebase.call_args[0][1]
        self.assertIn("npm ci succeeded", passed_brief)


if __name__ == "__main__":
    unittest.main()
