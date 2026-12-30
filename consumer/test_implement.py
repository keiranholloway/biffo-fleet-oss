import os
import shutil
import tempfile
import unittest
from pathlib import Path
from consumer._testing import no_decider
from consumer import issue_state
from consumer.transition import Item
from unittest.mock import MagicMock, patch
from consumer.owner_comments import OwnerInput

from consumer import dispatch, implement


# A write to `ready` reads the labels first (a no-op write dispatches nothing), and the pre-claim
# re-triage reads them and spends the budget: none of that reaches gh or the record in these tests.
_LABEL_PATCHES = [patch("consumer.transition._labels_of", return_value=set()),
                  patch("consumer.poll.current_issue_labels", return_value={"ready"}),
                  patch("consumer.budget.allow", return_value=True),
                  # No owner approval trailer: the comments read (a gh read, which fails here) are not the subject.
                  patch("consumer.implement.collect_trailers", return_value=[])]


def _start_label_patches():
    for p in _LABEL_PATCHES:
        p.start()
        globals().setdefault("_started", []).append(p)


def _stop_label_patches():
    for p in globals().pop("_started", []):
        p.stop()



def completed(returncode=0, stdout="", stderr=""):
    return MagicMock(returncode=returncode, stdout=stdout, stderr=stderr)


FAKE_ENV = {**os.environ, "GH_TOKEN": "fake-token-for-tests"}


def setUpModule():
    _start_label_patches()


def tearDownModule():
    _stop_label_patches()


class PostMergeBodyTest(unittest.TestCase):
    def test_extract_section_and_fallback(self):
        self.assertEqual(implement.extract_post_merge_items("x\n### Verified after merge\n- a\n- b\nVERDICT: DONE_PENDING_POST_MERGE"), "- a\n- b")
        self.assertEqual(implement.extract_post_merge_items("only prose\nVERDICT: DONE_PENDING_POST_MERGE"), "only prose")

    @patch("consumer.implement.env_for", return_value=FAKE_ENV)
    @patch("consumer.implement._run")
    def test_pr_body_lists_post_merge_items(self, mock_run, _env):
        mock_run.return_value = completed(0, stdout=" M f\n")
        implement.commit_push_and_open_pr(Path("/tmp/x"), "b", "owner/repo", 5, "t", "main", "body", post_merge_items="- release")
        create = [c.args[0] for c in mock_run.call_args_list if c.args[0][:3] == ["gh", "pr", "create"]][0]
        pr_body = create[create.index("--body") + 1]
        self.assertIn("### Verified after merge\n\n- release", pr_body)


class InstancesBodyTest(unittest.TestCase):
    """biffo-fleet#1144: the instances of the issue's cause the implementer lists reach the PR body."""

    MESSAGE = ("fixed.\n\n### Instances of this cause\n- a.py: fixed\n#997 b.py: not fixed\n\n"
               "### Verification\nran tests\n\nVERDICT: DONE")

    def setUp(self):
        p = patch("consumer.closure_gaps.fetch_raw_comments", return_value=[])
        p.start()
        self.addCleanup(p.stop)

    def test_extract_section_or_nothing(self):
        self.assertEqual(implement.extract_instances(self.MESSAGE), "- a.py: fixed\n#997 b.py: not fixed")
        self.assertEqual(implement.extract_instances("only prose\nVERDICT: DONE"), "")

    @patch("consumer.implement.owner_input", return_value=OwnerInput([], ""))
    @patch("consumer.waiting.wait_for_merge", return_value=True)
    @patch("consumer.implement.env_for", return_value=FAKE_ENV)
    @patch("consumer.transition._write_issue")
    @patch("consumer.implement.run_implement")
    @patch("consumer.implement.checkout_new_branch", return_value=(Path("fake-workdir"), "fleet/issue-5"))
    @patch("consumer.implement.cleanup")
    @patch("consumer.implement.route_to_open_pr", return_value=None)
    @patch("consumer.implement.commit_push_and_open_pr", return_value=("https://github.com/owner/repo/pull/99", "opened"))
    def test_a_done_run_hands_its_instances_to_the_pr(self, mock_pr, _route, _cleanup, _checkout, mock_impl, *_):
        mock_impl.return_value = ("DONE", self.MESSAGE)
        implement.implement_issue("owner/repo", 5, "title", "body", "main")
        self.assertEqual(mock_pr.call_args.kwargs["instances"], "- a.py: fixed\n#997 b.py: not fixed")

    @patch("consumer.implement.env_for", return_value=FAKE_ENV)
    @patch("consumer.implement._run")
    def test_pr_body_lists_the_instances(self, mock_run, _env):
        mock_run.return_value = completed(0, stdout=" M f\n")
        implement.commit_push_and_open_pr(Path("fake-workdir"), "b", "owner/repo", 5, "t", "main", "body",
                                          instances="- a.py: fixed")
        create = next(c.args[0] for c in mock_run.call_args_list if c.args[0][:3] == ["gh", "pr", "create"])
        self.assertIn("### Instances of this cause\n\n- a.py: fixed", create[create.index("--body") + 1])


class RunImplementTest(unittest.TestCase):
    def setUp(self):
        self.workdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.workdir, True)

    def tearDown(self):
        dispatch.cleanup(self.workdir)

    @patch("consumer.implement.env_for")
    @patch("consumer.implement._run")
    def test_happy_path_returns_token_and_full_text(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV

        def fake_run(args, cwd=None, env=None, timeout=None):
            if args[1:3] == ["-m", "consumer.runner"]:
                Path(args[5]).write_text('{"result": "implemented it.\\nVERDICT: DONE"}')
                return completed(0)
            return completed(0, stdout="DONE\n")

        mock_run.side_effect = fake_run
        token, full_text = implement.run_implement(self.workdir, "implement this", "owner/repo")
        self.assertEqual(token, "DONE")
        self.assertIn("implemented it", full_text)

    @patch("consumer.implement.env_for")
    @patch("consumer.implement._run")
    def test_output_path_is_never_inside_the_subject_workdir(self, mock_run, mock_env):
        # Fail-first target: the output file used to be written
        # straight into workdir, so this module's own git add -A picked it up and
        # committed implementer-output.json to `dev` for real.
        mock_env.return_value = FAKE_ENV
        seen_paths = []

        def fake_run(args, cwd=None, env=None, timeout=None):
            if args[1:3] == ["-m", "consumer.runner"]:
                path = Path(args[5])
                seen_paths.append(path)
                path.write_text('{"result": "VERDICT: DONE"}')
                return completed(0)
            return completed(0, stdout="DONE\n")

        mock_run.side_effect = fake_run
        implement.run_implement(self.workdir, "implement this", "owner/repo")

        self.assertEqual(len(seen_paths), 1)
        self.assertFalse(seen_paths[0].parent.is_relative_to(self.workdir))

    @patch("consumer.implement.env_for")
    @patch("consumer.implement._run")
    def test_no_output_returns_none_with_explanation(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(1)
        token, full_text = implement.run_implement(self.workdir, "implement this", "owner/repo")
        self.assertIsNone(token)
        self.assertIn("no output at all", full_text)


class BuildImplementBriefTest(unittest.TestCase):
    def test_includes_title_body_and_subject_path(self):
        brief = implement.build_implement_brief("the title", "the full body", Path("/tmp/x"))
        self.assertIn("the title", brief)
        self.assertIn("the full body", brief)
        self.assertIn("/tmp/x", brief)

    def test_runs_own_tests_first_and_leaves_full_suite_to_gate(self):
        for brief in (implement.build_implement_brief("t", "b", Path("/tmp/x")),
                      implement.build_retry_brief("t", "b", Path("/tmp/x"), "f")):
            self.assertIn("tests you wrote or touched", brief)
            self.assertIn("Do NOT run the repo's full", brief)

    def test_briefs_carry_no_template_ownership_instruction(self):
        for brief in (implement.build_implement_brief("t", "b", Path("/tmp/x")),
                      implement.build_retry_brief("t", "b", Path("/tmp/x"), "f")):
            self.assertNotIn("template-owned", brief.lower())
            self.assertNotIn("templateowned", brief.lower())

    def test_forbids_committing_in_the_brief_itself(self):
        brief = implement.build_implement_brief("t", "b", Path("/tmp/x"))
        self.assertIn("Do not commit or push", brief)

    def test_install_status_included_when_given(self):
        brief = implement.build_implement_brief("t", "b", Path("/tmp/x"), "npm ci succeeded")
        self.assertIn("npm ci succeeded", brief)


class BuildRetryBriefTest(unittest.TestCase):
    def test_includes_title_body_subject_path_and_previous_failure(self):
        brief = implement.build_retry_brief("the title", "the full body", Path("/tmp/x"), "git push failed: hook declined")
        self.assertIn("the title", brief)
        self.assertIn("the full body", brief)
        self.assertIn("/tmp/x", brief)
        self.assertIn("git push failed: hook declined", brief)

    def test_forbids_committing_in_the_brief_itself(self):
        brief = implement.build_retry_brief("t", "b", Path("/tmp/x"), "some failure")
        self.assertIn("Do not commit or push", brief)


class PrBodyCarriesIssueTextTest(unittest.TestCase):
    @patch("consumer.implement.env_for")
    @patch("consumer.implement._run")
    def test_pr_body_includes_issue_body(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.side_effect = [
            completed(0), completed(0, stdout=" M f\n"), completed(0), completed(0),
            completed(1),  # rev-parse: no origin/<branch>, a plain push
            completed(0),
            completed(0, stdout="https://github.com/owner/repo/pull/99\n"),
        ]
        workdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, workdir, True)
        try:
            implement.commit_push_and_open_pr(workdir, "b", "owner/repo", 5, "t", "main", "The issue body text")
        finally:
            dispatch.cleanup(workdir)
        args = mock_run.call_args_list[-1][0][0]
        body = args[args.index("--body") + 1]
        self.assertIn("Refs #5", body)
        self.assertIn("The issue body text", body)


class CommitPushAndOpenPrTest(unittest.TestCase):
    def setUp(self):
        self.workdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.workdir, True)

    def tearDown(self):
        dispatch.cleanup(self.workdir)

    @patch("consumer.implement.env_for")
    @patch("consumer.implement._run")
    def test_empty_diff_refuses_and_never_opens_a_pr(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.side_effect = [completed(0), completed(0, stdout=""), completed(0, stdout="0\n")]  # add, status (empty), ahead=0
        pr_url, reason = implement.commit_push_and_open_pr(self.workdir, "fleet/issue-5", "owner/repo", 5, "title", "main", "body")
        self.assertIsNone(pr_url)
        self.assertIn("no real diff", reason)
        self.assertEqual(mock_run.call_count, 3)  # never reaches commit/push/pr-create

    @patch("consumer.implement.env_for")
    @patch("consumer.implement._run")
    def test_no_new_diff_but_local_commit_ahead_still_pushes(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.side_effect = [
            completed(0), completed(0, stdout=""), completed(0, stdout="1\n"),  # add, status, ahead
            completed(1),  # rev-parse: no origin/<branch>, a plain push
            completed(0),  # push (no new commit)
            completed(0, stdout="https://github.com/owner/repo/pull/99\n"),
        ]
        pr_url, _ = implement.commit_push_and_open_pr(self.workdir, "fleet/issue-5", "owner/repo", 5, "title", "main", "body")
        self.assertEqual(pr_url, "https://github.com/owner/repo/pull/99")
        self.assertFalse(any(c.args[0][:2] == ["git", "commit"] for c in mock_run.call_args_list))

    @patch("consumer.implement.env_for")
    @patch("consumer.implement._run")
    def test_push_timeout_is_enforced_and_reported(self, mock_run, mock_env):
        import subprocess
        mock_env.return_value = FAKE_ENV

        def fake(args, cwd=None, env=None, timeout=None):
            if args[:2] == ["git", "push"]:
                self.assertEqual(timeout, implement.HEAVY_HOOK_PUSH_TIMEOUT_SECONDS)
                raise subprocess.TimeoutExpired(args, timeout)
            return completed(0, stdout=" M f\n")

        mock_run.side_effect = fake
        pr_url, reason = implement.commit_push_and_open_pr(self.workdir, "b", "example-owner/biffo-template", 5, "t", "main", "body")
        self.assertIsNone(pr_url)
        self.assertIn("git push timed out after 900s", reason)

    def test_non_heavy_repo_push_uses_agent_timeout(self):
        self.assertEqual(implement.push_timeout_for("other/repo"), implement.AGENT_TIMEOUT_SECONDS)

    @patch("consumer.implement.env_for")
    @patch("consumer.implement._run")
    def test_real_diff_commits_pushes_and_opens_pr(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.side_effect = [
            completed(0),  # add
            completed(0, stdout=" M file.py\n"),  # status
            completed(0),  # git rm --cached
            completed(0),  # commit
            completed(1),  # rev-parse: no origin/<branch>, a plain push
            completed(0),  # push
            completed(0, stdout="https://github.com/owner/repo/pull/99\n"),  # pr create
        ]
        pr_url, reason = implement.commit_push_and_open_pr(self.workdir, "fleet/issue-5", "owner/repo", 5, "a raw issue title", "main")
        self.assertEqual(pr_url, "https://github.com/owner/repo/pull/99")
        self.assertEqual(reason, "opened")

        pr_call = mock_run.call_args_list[-1]
        self.assertIn("Refs #5", " ".join(pr_call[0][0]))
        # A raw issue title is not a Conventional Commits subject, and a squash-merge
        # makes the PR title the resulting commit subject on repos whose release
        # tooling derives a version bump from it -- a repo's
        # own Release Guards check can fail on exactly this.
        title_index = pr_call[0][0].index("--title") + 1
        self.assertEqual(pr_call[0][0][title_index], "feat: a raw issue title")

    @patch("consumer.implement.env_for")
    @patch("consumer.implement._run")
    def test_pr_create_failure_returns_none_with_reason(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.side_effect = [
            completed(0), completed(0, stdout=" M file.py\n"), completed(0), completed(0),
            completed(1),  # rev-parse: no origin/<branch>, a plain push
            completed(0),
            completed(1, stderr="pr create failed"),
        ]
        pr_url, reason = implement.commit_push_and_open_pr(self.workdir, "fleet/issue-5", "owner/repo", 5, "title", "main", "body")
        self.assertIsNone(pr_url)
        self.assertIn("pr create failed", reason)

    @patch("consumer.implement.env_for")
    @patch("consumer.implement._run")
    def test_push_failure_returns_none_before_ever_creating_a_pr(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.side_effect = [
            completed(0), completed(0, stdout=" M file.py\n"), completed(0), completed(0),  # add, status, rm, commit
            completed(1),  # rev-parse: no origin/<branch>, a plain push
            completed(1, stderr=" ! [remote rejected] HEAD -> fleet/issue-5 (pre-receive hook declined)"),
        ]
        pr_url, reason = implement.commit_push_and_open_pr(self.workdir, "fleet/issue-5", "owner/repo", 5, "title", "main", "body")
        self.assertIsNone(pr_url)
        self.assertTrue(reason.startswith("git push failed: remote rejected (pre-receive hook declined)"), reason)
        self.assertEqual(mock_run.call_count, 6)  # never reaches pr create


@patch("consumer.implement.route_to_open_pr", new=lambda *a, **k: None)
class ImplementIssueTranscriptTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.closure_gaps.fetch_raw_comments", return_value=[])
        p.start()
        self.addCleanup(p.stop)
        patcher = patch("consumer.implement.owner_input", return_value=OwnerInput([], ""))
        patcher.start()
        self.addCleanup(patcher.stop)

    @patch("consumer.implement.env_for")
    @patch("consumer.implement.post_comment_on_issue")
    @patch("consumer.transition._write_issue")
    @patch("consumer.implement.commit_push_and_open_pr")
    @patch("consumer.implement.run_implement")
    @patch("consumer.implement.checkout_new_branch")
    @patch("consumer.implement.cleanup")
    def test_done_but_no_diff_preserves_transcript_and_references_it(
        self, mock_cleanup, mock_checkout, mock_run_impl, mock_pr, mock_set_state, mock_comment, mock_env
    ):
        import tempfile
        mock_checkout.return_value = (Path("/tmp/fake-workdir"), "fleet/issue-5")
        mock_run_impl.return_value = ("DONE", "I did the thing")
        mock_pr.return_value = (None, implement.NO_DIFF_REASON)
        mock_env.return_value = FAKE_ENV
        with tempfile.TemporaryDirectory() as d, patch.object(implement, "TRANSCRIPT_DIR", Path(d)), \
                patch("consumer.escalate.fail", return_value=True) as failed:
            implement.implement_issue("owner/repo", 5, "title", "body", "main")
            files = sorted(Path(d).iterdir())
            self.assertEqual(len(files), 2)
            self.assertEqual(files[0].read_text(), "I did the thing")
            body = failed.call_args.args[4]  # the failure's detail: what failed
            for f in files:
                self.assertIn(str(f), body)

    @patch("consumer.implement.env_for")
    @patch("consumer.implement.post_comment_on_issue")
    @patch("consumer.transition._write_issue")
    @patch("consumer.implement.commit_push_and_open_pr")
    @patch("consumer.implement.run_implement")
    @patch("consumer.implement.checkout_new_branch")
    @patch("consumer.implement.cleanup")
    def test_other_failures_do_not_preserve_transcript(
        self, mock_cleanup, mock_checkout, mock_run_impl, mock_pr, mock_set_state, mock_comment, mock_env
    ):
        import tempfile
        mock_checkout.return_value = (Path("/tmp/fake-workdir"), "fleet/issue-5")
        mock_run_impl.return_value = ("DONE", "x")
        mock_pr.return_value = (None, "git push failed: nope")
        mock_env.return_value = FAKE_ENV
        with tempfile.TemporaryDirectory() as d, patch.object(implement, "TRANSCRIPT_DIR", Path(d)), \
                patch("consumer.escalate.fail", return_value=True) as failed:
            implement.implement_issue("owner/repo", 5, "title", "body", "main")
            self.assertEqual(list(Path(d).iterdir()), [])
            self.assertNotIn("transcript", failed.call_args.args[4])


@patch("consumer.implement.route_to_open_pr", new=lambda *a, **k: None)
@no_decider
class DefaultBranchCiTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.closure_gaps.fetch_raw_comments", return_value=[])
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.waiting.find_record", return_value=(None, None))  # a readable item with no record
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.waiting.update_record", return_value=True)  # ... whose record can be written
        p.start()
        self.addCleanup(p.stop)

    @patch("consumer.implement.env_for")
    @patch("consumer.implement.post_comment_on_issue")
    @patch("consumer.transition._write_issue")
    @patch("consumer.implement.run_implement", return_value=("COULD_NOT_COMPLETE", "stuck"))
    @patch("consumer.implement.checkout_new_branch", return_value=(Path("/tmp/fake-workdir"), "fleet/issue-5"))
    @patch("consumer.implement.cleanup")
    def test_default_branch_ci_reaches_the_first_and_the_retry_brief(self, _c, _co, mock_run, _s, _cm, mock_env):
        mock_env.return_value = FAKE_ENV
        ci = "\n\n## CI on the default branch (GitHub Actions on `main` at `abc12345`)\n- JS audit: success"
        with patch("consumer.implement.owner_input", return_value=OwnerInput([], "")), \
                patch("consumer.implement.default_branch_ci_evidence", return_value=ci) as evidence:
            implement.implement_issue("owner/repo", 5, "title", "body", "main")
        self.assertEqual(evidence.call_args.args[:2], ("owner/repo", "main"))
        self.assertEqual(mock_run.call_count, 2)
        for call in mock_run.call_args_list:
            self.assertIn("- JS audit: success", call.args[1])


@patch("consumer.implement.route_to_open_pr", new=lambda *a, **k: None)
class ImplementIssueTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.closure_gaps.fetch_raw_comments", return_value=[])
        p.start()
        self.addCleanup(p.stop)
        patcher = patch("consumer.implement.owner_input", return_value=OwnerInput([], ""))
        patcher.start()
        self.addCleanup(patcher.stop)
        waits = patch("consumer.waiting.wait_for_merge", return_value=True)
        self.wait_for_merge = waits.start()
        self.addCleanup(waits.stop)

    @patch("consumer.implement.env_for")
    @patch("consumer.implement.post_comment_on_issue")
    @patch("consumer.transition._write_issue")
    @patch("consumer.implement.commit_push_and_open_pr")
    @patch("consumer.implement.run_implement")
    @patch("consumer.implement.checkout_new_branch")
    @patch("consumer.implement.cleanup")
    def test_done_pending_post_merge_opens_pr_with_items(
        self, mock_cleanup, mock_checkout, mock_run_impl, mock_pr, mock_set_state, mock_comment, mock_env
    ):
        mock_checkout.return_value = (Path("/tmp/fake-workdir"), "fleet/issue-5")
        mock_run_impl.return_value = (
            "DONE_PENDING_POST_MERGE",
            "fixed.\n\n### Verified after merge\n- core-v release: check tag\n\nVERDICT: DONE_PENDING_POST_MERGE",
        )
        mock_pr.return_value = ("https://github.com/owner/repo/pull/99", "opened")
        mock_env.return_value = FAKE_ENV

        outcome = implement.implement_issue("owner/repo", 5, "title", "body", "main")

        self.assertEqual(mock_run_impl.call_count, 1)
        self.assertEqual(mock_pr.call_args.kwargs["post_merge_items"], "- core-v release: check tag")
        self.assertIn("pull/99", outcome)
        mock_set_state.assert_not_called()  # the issue's wait on its PR writes `waiting`
        self.wait_for_merge.assert_called_once_with(Item("owner/repo", 5), 99)
        mock_comment.assert_not_called()

    @patch("consumer.implement.env_for")
    @patch("consumer.implement.post_comment_on_issue")
    @patch("consumer.transition._write_issue")
    @patch("consumer.implement.commit_push_and_open_pr")
    @patch("consumer.implement.check_issue_closure")
    @patch("consumer.implement.run_implement")
    @patch("consumer.implement.checkout_new_branch")
    @patch("consumer.implement.cleanup")
    def test_already_done_dispatches_closure_check_never_needs_human(
        self, mock_cleanup, mock_checkout, mock_run_impl, mock_closure, mock_pr, mock_set_state, mock_comment, mock_env
    ):
        mock_checkout.return_value = (Path("/tmp/fake-workdir"), "fleet/issue-5")
        mock_run_impl.return_value = ("ALREADY_DONE", "HEAD already has it")
        mock_closure.return_value = "CLOSE: closed"
        mock_env.return_value = FAKE_ENV

        outcome = implement.implement_issue("owner/repo", 5, "title", "body", "main")

        self.assertEqual(mock_run_impl.call_count, 1)
        mock_closure.assert_called_once()
        mock_pr.assert_not_called()
        mock_set_state.assert_not_called()
        mock_comment.assert_not_called()
        self.assertIn("ALREADY_DONE", outcome)

        # The closer left the issue claimed (no state of its own): the claim is released, never needs-human.
        mock_closure.return_value = "NONE: left open"
        with patch("consumer.transition._labels_of", return_value={"fleet-in-progress"}):
            implement.implement_issue("owner/repo", 5, "title", "body", "main")
        mock_set_state.assert_called_once_with(Item("owner/repo", 5), issue_state.STATE_READY)
        mock_comment.assert_not_called()

    @patch("consumer.implement.env_for")
    @patch("consumer.implement.post_comment_on_issue")
    @patch("consumer.transition._write_issue")
    @patch("consumer.implement.commit_push_and_open_pr")
    @patch("consumer.implement.run_implement")
    @patch("consumer.implement.checkout_new_branch")
    @patch("consumer.implement.cleanup")
    def test_done_verdict_with_successful_pr_open(
        self, mock_cleanup, mock_checkout, mock_run_impl, mock_pr, mock_set_state, mock_comment, mock_env
    ):
        mock_checkout.return_value = (Path("/tmp/fake-workdir"), "fleet/issue-5")
        mock_run_impl.return_value = ("DONE", "implemented and verified")
        mock_pr.return_value = ("https://github.com/owner/repo/pull/99", "opened")
        mock_env.return_value = FAKE_ENV

        outcome = implement.implement_issue("owner/repo", 5, "title", "body", "main")

        mock_pr.assert_called_once_with(Path("/tmp/fake-workdir"), "fleet/issue-5", "owner/repo", 5, "title", "main", "body")
        self.assertIn("DONE", outcome)
        self.assertIn("pull/99", outcome)
        mock_set_state.assert_not_called()  # the issue's wait on its PR writes `waiting`
        self.wait_for_merge.assert_called_once_with(Item("owner/repo", 5), 99)
        mock_cleanup.assert_called_once_with(Path("/tmp/fake-workdir"))

    @patch("consumer.implement.env_for")
    @patch("consumer.implement.post_comment_on_issue")
    @patch("consumer.transition._write_issue")
    @patch("consumer.implement.commit_push_and_open_pr")
    @patch("consumer.implement.run_implement")
    @patch("consumer.implement.checkout_new_branch")
    @patch("consumer.implement.cleanup")
    def test_could_not_complete_self_corrects_once_then_needs_human(
        self, mock_cleanup, mock_checkout, mock_run_impl, mock_pr, mock_set_state, mock_comment, mock_env
    ):
        mock_checkout.return_value = (Path("/tmp/fake-workdir"), "fleet/issue-5")
        mock_run_impl.return_value = ("COULD_NOT_COMPLETE", "issue is ambiguous about X")
        mock_env.return_value = FAKE_ENV

        with patch("consumer.escalate.fail", return_value=True) as failed:
            outcome = implement.implement_issue("owner/repo", 5, "title", "body", "main")

        # One real attempt, one self-correction retry -- never a loop. Hardcoded to 2, not
        # implement.MAX_ATTEMPTS, so this actually catches a regression to the constant itself.
        self.assertEqual(mock_run_impl.call_count, 2)
        mock_pr.assert_not_called()
        mock_set_state.assert_not_called()
        mock_comment.assert_not_called()  # fail() posts the one comment
        self.assertEqual(failed.call_args.args[1:4], ("implementer", "RETRIES_EXHAUSTED",
                                                     "implementer verdict: COULD_NOT_COMPLETE"))
        self.assertIn("issue is ambiguous about X", failed.call_args.args[4])
        self.assertIn("COULD_NOT_COMPLETE", outcome)
        self.assertIn("after 2 attempts", outcome)

    @patch("consumer.escalate.fail_on_fault")
    @patch("consumer.implement.env_for")
    @patch("consumer.implement.post_comment_on_issue")
    @patch("consumer.transition._write_issue")
    @patch("consumer.implement.commit_push_and_open_pr")
    @patch("consumer.implement.run_implement")
    @patch("consumer.implement.checkout_new_branch")
    @patch("consumer.implement.cleanup")
    def test_done_verdict_but_pr_open_fails_self_corrects_once_then_needs_human(
        self, mock_cleanup, mock_checkout, mock_run_impl, mock_pr, mock_set_state, mock_comment, mock_env, mock_gap
    ):
        # Same silent-failure class fixed in build.py/decide.py: a DONE verdict whose PR
        # never actually opened must not read as if the work landed -- and now gets one
        # retry before routing to a human (a real local-gate test
        # failure that a second pass could plausibly fix).
        mock_checkout.return_value = (Path("/tmp/fake-workdir"), "fleet/issue-5")
        mock_run_impl.return_value = ("DONE", "implemented it")
        mock_pr.return_value = (None, "git push failed: ! [remote rejected] pre-push hook declined")
        mock_env.return_value = FAKE_ENV

        with patch("consumer.escalate.fail", return_value=True) as failed:
            outcome = implement.implement_issue("owner/repo", 5, "title", "body", "main")

        self.assertEqual(mock_run_impl.call_count, 2)
        self.assertEqual(mock_pr.call_count, 2)
        # A rejected push is no environment fault: needs-human with the failure, never a decision.
        mock_gap.assert_not_called()
        mock_set_state.assert_not_called()
        mock_comment.assert_not_called()
        self.assertIn("pre-push hook declined", failed.call_args.args[4])
        self.assertIn("needs-human", outcome)

    @patch("consumer.implement.env_for")
    @patch("consumer.implement.post_comment_on_issue")
    @patch("consumer.transition._write_issue")
    @patch("consumer.implement.commit_push_and_open_pr")
    @patch("consumer.implement.run_implement")
    @patch("consumer.implement.checkout_new_branch")
    @patch("consumer.implement.cleanup")
    def test_self_correction_on_second_attempt_opens_pr_and_waits_on_it(
        self, mock_cleanup, mock_checkout, mock_run_impl, mock_pr, mock_set_state, mock_comment, mock_env
    ):
        mock_checkout.return_value = (Path("/tmp/fake-workdir"), "fleet/issue-5")
        mock_run_impl.side_effect = [
            ("DONE", "implemented it"),
            ("DONE", "fixed the failing test and implemented it"),
        ]
        mock_pr.side_effect = [
            (None, "git push failed: test failure in core-manifest.test.ts"),
            ("https://github.com/owner/repo/pull/100", "opened"),
        ]
        mock_env.return_value = FAKE_ENV

        outcome = implement.implement_issue("owner/repo", 5, "title", "body", "main")

        self.assertEqual(mock_run_impl.call_count, 2)
        self.assertEqual(mock_pr.call_count, 2)
        # The retry's brief must carry the first attempt's own failure forward, verbatim.
        second_brief = mock_run_impl.call_args_list[1][0][1]
        self.assertIn("core-manifest.test.ts", second_brief)
        mock_set_state.assert_not_called()  # the issue's wait on its PR writes `waiting`
        self.wait_for_merge.assert_called_once_with(Item("owner/repo", 5), 100)
        mock_comment.assert_not_called()
        self.assertIn("DONE", outcome)
        self.assertIn("pull/100", outcome)
        self.assertIn("self-correcting", outcome)

    @patch("consumer.implement.env_for")
    @patch("consumer.implement.run_implement")
    @patch("consumer.implement.checkout_new_branch")
    @patch("consumer.implement.cleanup")
    def test_cleanup_runs_even_if_implement_raises(self, mock_cleanup, mock_checkout, mock_run_impl, mock_env):
        mock_checkout.return_value = (Path("/tmp/fake-workdir"), "fleet/issue-5")
        mock_run_impl.side_effect = RuntimeError("boom")
        mock_env.return_value = FAKE_ENV

        with self.assertRaises(RuntimeError):
            implement.implement_issue("owner/repo", 5, "title", "body", "main")

        mock_cleanup.assert_called_once_with(Path("/tmp/fake-workdir"))

    @patch("consumer.implement.env_for")
    @patch("consumer.implement.install_dependencies")
    @patch("consumer.implement.post_comment_on_issue")
    @patch("consumer.transition._write_issue")
    @patch("consumer.implement.commit_push_and_open_pr")
    @patch("consumer.implement.run_implement")
    @patch("consumer.implement.checkout_new_branch")
    @patch("consumer.implement.cleanup")
    def test_install_dependencies_runs_and_its_status_reaches_the_brief(
        self, mock_cleanup, mock_checkout, mock_run_impl, mock_pr, mock_set_state, mock_comment, mock_install, mock_env
    ):
        mock_checkout.return_value = (Path("/tmp/fake-workdir"), "fleet/issue-5")
        mock_run_impl.return_value = ("DONE", "implemented and verified")
        mock_pr.return_value = ("https://github.com/owner/repo/pull/99", "opened")
        mock_install.return_value = "npm ci succeeded"
        mock_env.return_value = FAKE_ENV

        implement.implement_issue("owner/repo", 5, "title", "body", "main")

        mock_install.assert_called_once()
        self.assertEqual(mock_install.call_args[0][0], Path("/tmp/fake-workdir"))
        passed_brief = mock_run_impl.call_args[0][1]
        self.assertIn("npm ci succeeded", passed_brief)

    @patch("consumer.implement.env_for")
    @patch("consumer.implement.post_comment_on_issue")
    @patch("consumer.transition._write_issue")
    @patch("consumer.implement.commit_push_and_open_pr")
    @patch("consumer.implement.run_implement")
    @patch("consumer.implement.checkout_new_branch")
    @patch("consumer.implement.cleanup")
    @patch("consumer.implement.owner_input")
    def test_owner_comment_reaches_the_implement_brief_not_only_the_body(
        self, mock_owner_comments, mock_cleanup, mock_checkout, mock_run_impl, mock_pr, mock_set_state, mock_comment, mock_env
    ):
        # The whole point of this fix: a real human correction posted as a COMMENT
        # (confirming a release, naming a corrected fix sequence) must reach the
        # implementer, not just whatever the stale issue body still says.
        mock_checkout.return_value = (Path("/tmp/fake-workdir"), "fleet/issue-5")
        mock_run_impl.return_value = ("DONE", "implemented per the owner's correction")
        mock_pr.return_value = ("https://github.com/owner/repo/pull/99", "opened")
        mock_env.return_value = FAKE_ENV
        mock_owner_comments.return_value = OwnerInput([
            {"author": {"login": "example-owner"}, "authorAssociation": "OWNER",
             "body": "Confirmed: ship the v2 sequence, not v1.", "createdAt": "2031-09-30T10:00:00Z"}
        ], "")

        implement.implement_issue("owner/repo", 5, "title", "the stale body still says v1", "main")

        mock_owner_comments.assert_called_once()
        self.assertEqual(mock_owner_comments.call_args[0][0][:2], ("owner/repo", 5))
        passed_brief = mock_run_impl.call_args[0][1]
        self.assertIn("Owner decisions / corrections (newest last)", passed_brief)
        self.assertIn("Confirmed: ship the v2 sequence, not v1.", passed_brief)
        self.assertIn("overrides the body where they conflict", passed_brief)

    @patch("consumer.implement.env_for")
    @patch("consumer.implement.post_comment_on_issue")
    @patch("consumer.transition._write_issue")
    @patch("consumer.implement.commit_push_and_open_pr")
    @patch("consumer.implement.run_implement")
    @patch("consumer.implement.checkout_new_branch")
    @patch("consumer.implement.cleanup")
    @patch("consumer.implement.owner_input")
    def test_owner_comment_also_reaches_the_retry_brief(
        self, mock_owner_comments, mock_cleanup, mock_checkout, mock_run_impl, mock_pr, mock_set_state, mock_comment, mock_env
    ):
        mock_checkout.return_value = (Path("/tmp/fake-workdir"), "fleet/issue-5")
        mock_run_impl.side_effect = [
            ("COULD_NOT_COMPLETE", "ambiguous"),
            ("DONE", "implemented per the owner's correction"),
        ]
        mock_pr.return_value = ("https://github.com/owner/repo/pull/100", "opened")
        mock_env.return_value = FAKE_ENV
        mock_owner_comments.return_value = OwnerInput([
            {"author": {"login": "example-owner"}, "authorAssociation": "OWNER",
             "body": "Use approach B, not A.", "createdAt": "2031-09-30T10:00:00Z"}
        ], "")

        implement.implement_issue("owner/repo", 5, "title", "body", "main")

        retry_brief = mock_run_impl.call_args_list[1][0][1]
        self.assertIn("Use approach B, not A.", retry_brief)
        # Only fetched once -- not re-fetched per retry attempt.
        mock_owner_comments.assert_called_once()
        self.assertEqual(mock_owner_comments.call_args[0][0][:2], ("owner/repo", 5))


class PostCommentOnIssueTest(unittest.TestCase):
    @patch("consumer.implement.env_for")
    @patch("consumer.implement._run")
    def test_success_returns_true(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(0)
        self.assertTrue(implement.post_comment_on_issue("owner/repo", 5, "body"))

    @patch("consumer.implement.env_for")
    @patch("consumer.implement._run")
    def test_failure_returns_false_not_raises(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(1, stderr="not found")
        self.assertFalse(implement.post_comment_on_issue("owner/repo", 5, "body"))


if __name__ == "__main__":
    unittest.main()


class GapSectionTest(unittest.TestCase):
    def test_gap_list_reaches_brief(self):
        from consumer import closure_gaps
        comments = [{"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": "x\n" + closure_gaps.format_marker(["Gap A -- detail"])}]
        with patch("consumer.closure_gaps.fetch_raw_comments", return_value=comments):
            section = closure_gaps.fetch_gaps_section("o/r", 1)
        brief = implement.build_implement_brief("t", "b", Path("/tmp/x"), "", section)
        self.assertIn("Gap A -- detail", brief)


@patch("consumer.implement.route_to_open_pr", new=lambda *a, **k: None)
@no_decider
class PrePushHookRetryTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.closure_gaps.fetch_raw_comments", return_value=[])
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.implement.owner_input", return_value=OwnerInput([], ""))
        p.start()
        self.addCleanup(p.stop)
        waits = patch("consumer.waiting.wait_for_merge", return_value=True)
        self.wait_for_merge = waits.start()
        self.addCleanup(waits.stop)

    @patch("consumer.implement.env_for", return_value=FAKE_ENV)
    @patch("consumer.implement.post_comment_on_issue")
    @patch("consumer.transition._write_issue")
    @patch("consumer.implement.commit_push_and_open_pr")
    @patch("consumer.implement.run_implement")
    @patch("consumer.implement.checkout_new_branch")
    @patch("consumer.implement.cleanup")
    def test_hook_failure_retries_with_hook_output_then_opens_pr(
        self, _c, mock_checkout, mock_run_impl, mock_pr, mock_state, mock_comment, _env
    ):
        mock_checkout.return_value = (Path("/tmp/fake-workdir"), "fleet/issue-5")
        mock_run_impl.return_value = ("DONE", "done")
        mock_pr.side_effect = [
            (None, "git push failed: pyright FAIL: 3 errors"),
            ("https://github.com/owner/repo/pull/7", "opened"),
        ]
        outcome = implement.implement_issue("owner/repo", 5, "title", "body", "main")
        self.assertEqual(mock_run_impl.call_count, 2)
        retry_brief = mock_run_impl.call_args_list[1].args[1]
        self.assertIn("pyright FAIL: 3 errors", retry_brief)
        self.assertIn("pull/7", outcome)
        mock_state.assert_not_called()  # the issue's wait on its PR writes `waiting`
        self.wait_for_merge.assert_called_once_with(Item("owner/repo", 5), 7)
        mock_comment.assert_not_called()

    @patch("consumer.implement.env_for", return_value=FAKE_ENV)
    @patch("consumer.implement.post_comment_on_issue")
    @patch("consumer.transition._write_issue")
    @patch("consumer.implement.commit_push_and_open_pr")
    @patch("consumer.implement.run_implement")
    @patch("consumer.implement.checkout_new_branch")
    @patch("consumer.implement.cleanup")
    def test_hook_failure_twice_is_needs_human_with_output(
        self, _c, mock_checkout, mock_run_impl, mock_pr, mock_state, mock_comment, _env
    ):
        mock_checkout.return_value = (Path("/tmp/fake-workdir"), "fleet/issue-5")
        mock_run_impl.return_value = ("DONE", "done")
        mock_pr.return_value = (None, "git push failed: pyright FAIL")
        with patch("consumer.escalate.fail", return_value=True) as failed:
            implement.implement_issue("owner/repo", 5, "title", "body", "main")
        self.assertEqual(mock_run_impl.call_count, implement.MAX_ATTEMPTS)
        mock_state.assert_not_called()
        mock_comment.assert_not_called()
        body = failed.call_args.args[4]
        self.assertNotIn("Blocker class: FLEET FAULT", body)
        self.assertIn("pyright FAIL", body)

    @patch("consumer.escalate.file_capability_gap")
    @patch("consumer.decision.run_decider")
    @patch("consumer.escalate._post", return_value=True)
    @patch("consumer.implement.env_for", return_value=FAKE_ENV)
    @patch("consumer.implement.post_comment_on_issue")
    @patch("consumer.transition._write_issue", return_value=True)
    @patch("consumer.implement.commit_push_and_open_pr")
    @patch("consumer.implement.run_implement")
    @patch("consumer.implement.checkout_new_branch")
    @patch("consumer.implement.cleanup")
    def test_hook_rejection_comment_has_the_hook_output_and_the_options_files_no_gap_and_runs_no_decider(
        self, _c, mock_checkout, mock_run_impl, mock_pr, mock_state, mock_comment, _env,
        mock_post, mock_decider, mock_gap
    ):
        mock_checkout.return_value = (Path("/tmp/fake-workdir"), "fleet/issue-5")
        mock_run_impl.return_value = ("DONE", "done")
        hook_output = "\n".join(f"hook line {i}: check output" for i in range(400)) + "\nFINAL: verify failed"
        mock_pr.return_value = (None, f"git push failed: {hook_output}")
        rec = {}
        with patch("consumer.waiting.find_record", side_effect=lambda item: (1, dict(rec)) if rec else (None, None)), \
                patch("consumer.waiting.update_record", side_effect=lambda item, **ch: rec.update(ch) or True):
            implement.implement_issue("owner/repo", 5, "title", "body", "main")  # needs-human at once
            implement.implement_issue("owner/repo", 5, "title", "body", "main")  # the same failure: silent
        mock_gap.assert_not_called()
        mock_decider.assert_not_called()
        self.assertEqual([c.args[1] for c in mock_state.call_args_list], [issue_state.STATE_NEEDS_HUMAN] * 2)
        mock_post.assert_called_once()
        comment = mock_post.call_args[0][1]
        self.assertEqual(comment.count("### Option:"), 2)  # a failure nothing waits on is a DECISION with options
        self.assertIn("hook line 0: check output", comment)
        self.assertIn("Needs a person", comment)
        self.assertLessEqual(len(comment), 65536)

    @patch("consumer.escalate.fail_on_fault", return_value=True)
    @patch("consumer.implement.env_for", return_value=FAKE_ENV)
    @patch("consumer.implement.post_comment_on_issue")
    @patch("consumer.transition._write_issue")
    @patch("consumer.implement.commit_push_and_open_pr")
    @patch("consumer.implement.run_implement")
    @patch("consumer.implement.checkout_new_branch")
    @patch("consumer.implement.cleanup")
    def test_push_timeout_is_reported_and_not_retried(
        self, _c, mock_checkout, mock_run_impl, mock_pr, mock_state, mock_comment, _env, mock_gap
    ):
        mock_checkout.return_value = (Path("/tmp/fake-workdir"), "fleet/issue-5")
        mock_run_impl.return_value = ("DONE", "done")
        mock_pr.return_value = (None, "git push timed out after 900s (hung)")
        implement.implement_issue("owner/repo", 5, "title", "body", "main")
        self.assertEqual(mock_run_impl.call_count, 1)
        mock_gap.assert_called_once()
        self.assertEqual(mock_gap.call_args[0][3].kind, "push timeout")
        mock_state.assert_not_called()
        mock_comment.assert_not_called()  # fail_on_fault() posts the one comment
        self.assertIn("timed out after 900s", mock_gap.call_args[0][3].detail)


class NarrowedGateStaticChecksTest(unittest.TestCase):
    """Issue: a narrowed gate must still run the fast static checks (lint, format, types)."""

    def test_both_narrowed_briefs_list_the_static_checks(self):
        from consumer import build
        for brief in (build.GATE_BRIEF, implement.GATE_BRIEF):
            self.assertIn("ruff check --fix", brief)
            self.assertIn("ruff format", brief)
            self.assertIn("type check", brief)
            self.assertIn("touched", brief)

    def test_simulated_agent_fixes_lint_violation_before_commit(self):
        """A fake agent follows its brief: introduces a 117-char comment (E501, limit 100), and
        runs the static checks only if the brief tells it to. The commit hook then must pass."""
        from consumer import build

        def fake_ruff_fix(path):  # stands in for `ruff check --fix` / `ruff format`
            lines = path.read_text().splitlines()
            path.write_text("\n".join(l if len(l) <= 100 else l[:100].rstrip() for l in lines) + "\n")

        def pre_commit_hook(path):
            bad = [l for l in path.read_text().splitlines() if len(l) > 100]
            return (1, "E501 line too long") if bad else (0, "")

        for brief in (build.GATE_BRIEF, implement.GATE_BRIEF):
            d = tempfile.mkdtemp()
            self.addCleanup(shutil.rmtree, d, True)
            f = Path(d) / "mod.py"
            f.write_text("# " + "x" * 115 + "\nVALUE = 1\n")  # 117 chars
            ran_named_tests_only = "Do NOT run" in brief
            self.assertTrue(ran_named_tests_only)
            if "ruff check --fix" in brief:
                fake_ruff_fix(f)
            code, out = pre_commit_hook(f)
            self.assertEqual((code, out), (0, ""), "commit-hook failure would reach the item")
