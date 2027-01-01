import os
import shutil
import tempfile
import unittest
from pathlib import Path
from consumer import run_item
from consumer import issue_state
from consumer.transition import Item
from unittest.mock import MagicMock, patch
from consumer.owner_comments import OwnerInput

from consumer import dispatch, triage
from consumer.test_no_verdict import Fake
from consumer import no_verdict


# A write to `ready` reads the labels first (a no-op write dispatches nothing), and the pre-claim
# re-triage reads them and spends the budget: none of that reaches gh or the record in these tests.
_LABEL_PATCHES = [patch("consumer.transition._labels_of", return_value=set()),
                  patch("consumer.poll.current_issue_labels", return_value={"ready"}),
                  patch("consumer.budget.allow", return_value=True),
                  # the triage reads the labels for the epic route; unreadable labels now defer, so say "none"
                  patch("consumer.triage.epic_issue_labels", return_value=set())]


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


class BuildTriageBriefTest(unittest.TestCase):
    def test_includes_title_and_body_in_full(self):
        brief = triage.build_triage_brief("the title", "the full body text", Path("/tmp/x"))
        self.assertIn("the title", brief)
        self.assertIn("the full body text", brief)

    def test_includes_the_subject_repos_absolute_path(self):
        brief = triage.build_triage_brief("t", "b", Path("/tmp/some-workdir"))
        self.assertIn("/tmp/some-workdir", brief)


class RunTriageCheckTest(unittest.TestCase):
    def setUp(self):
        self.workdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.workdir, True)

    def tearDown(self):
        dispatch.cleanup(self.workdir)

    @patch("consumer.triage.agent_env_for")
    @patch("consumer.triage._run")
    def test_happy_path_returns_token_and_full_text(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV

        def fake_run(args, cwd=None, env=None, timeout=None):
            if args[1:3] == ["-m", "consumer.runner"]:
                Path(args[5]).write_text('{"result": "checked everything.\\nVERDICT: READY"}')
                return completed(0)
            return completed(0, stdout="READY\n")

        mock_run.side_effect = fake_run
        token, full_text = triage.run_triage_check(self.workdir, "check this issue", "owner/repo")
        self.assertEqual(token, "READY")
        self.assertIn("checked everything", full_text)

    @patch("consumer.triage.agent_env_for")
    @patch("consumer.triage._run")
    def test_invoked_from_orchestrator_home_with_workdir_as_subject_arg(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV

        def fake_run(args, cwd=None, env=None, timeout=None):
            if args[1:3] == ["-m", "consumer.runner"]:
                Path(args[5]).write_text('{"result": "VERDICT: READY"}')
                return completed(0)
            return completed(0, stdout="READY\n")

        mock_run.side_effect = fake_run
        triage.run_triage_check(self.workdir, "check this issue", "owner/repo")

        run_call = mock_run.call_args_list[0]
        args, kwargs = run_call
        self.assertEqual(kwargs.get("cwd"), dispatch.ORCHESTRATOR_HOME)
        self.assertEqual(kwargs.get("env"), FAKE_ENV)
        script_args = args[0]
        self.assertEqual(script_args[1:4], ["-m", "consumer.runner", "triage"])
        self.assertEqual(script_args[-1], str(self.workdir))

    @patch("consumer.triage.agent_env_for")
    @patch("consumer.triage._run")
    def test_output_path_is_never_inside_the_subject_workdir(self, mock_run, mock_env):
        # Fail-first target: the output file used to be
        # written straight into workdir, so build.py's/implement.py's/rebase.py's own
        # `git add -A` picked it up and committed it for real.
        mock_env.return_value = FAKE_ENV
        seen_paths = []

        def fake_run(args, cwd=None, env=None, timeout=None):
            if args[1:3] == ["-m", "consumer.runner"]:
                path = Path(args[5])
                seen_paths.append(path)
                path.write_text('{"result": "VERDICT: READY"}')
                return completed(0)
            return completed(0, stdout="READY\n")

        mock_run.side_effect = fake_run
        triage.run_triage_check(self.workdir, "check this issue", "owner/repo")

        self.assertEqual(len(seen_paths), 1)
        self.assertFalse(seen_paths[0].parent.is_relative_to(self.workdir))

    @patch("consumer.triage.agent_env_for")
    @patch("consumer.triage._run")
    def test_no_output_returns_none_with_explanation(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(1)
        token, full_text = triage.run_triage_check(self.workdir, "check this issue", "owner/repo")
        self.assertIsNone(token)
        self.assertIn("no output at all", full_text)

    @patch("consumer.triage.agent_env_for")
    @patch("consumer.triage._run")
    def test_extract_failure_returns_none_but_keeps_full_text(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV

        def fake_run(args, cwd=None, env=None, timeout=None):
            if args[1:3] == ["-m", "consumer.runner"]:
                Path(args[5]).write_text('{"result": "reasoning with no VERDICT line"}')
                return completed(0)
            return completed(1, stderr="no VERDICT line found")

        mock_run.side_effect = fake_run
        token, full_text = triage.run_triage_check(self.workdir, "check this issue", "owner/repo")
        self.assertIsNone(token)
        self.assertIn("reasoning with no VERDICT line", full_text)


class FormatNotReadyCommentTest(unittest.TestCase):
    def test_includes_reasoning(self):
        body = triage.format_not_ready_comment("the specific reasoning")
        self.assertIn("NOT_READY", body)
        self.assertIn("the specific reasoning", body)
        self.assertIn("labelled needs-human", body)
        self.assertNotIn("staying in triage", body)

    def test_label_failed_says_so(self):
        body = triage.format_not_ready_comment("r", False)
        self.assertIn("FAILED", body)


ENABLED = frozenset({"example-owner/fleet-dashboard", "example-owner/biffo-platform", "a/dup", "b/dup"})


class BareRepoResolutionTest(unittest.TestCase):
    def test_single_match_resolves(self):
        self.assertEqual(triage.resolve_bare_repo_name("fleet-dashboard", ENABLED), "example-owner/fleet-dashboard")

    def test_two_matches_do_not_resolve(self):
        self.assertIsNone(triage.resolve_bare_repo_name("dup", ENABLED))

    def test_no_match_does_not_resolve(self):
        self.assertIsNone(triage.resolve_bare_repo_name("nothing", ENABLED))

    def test_mentions_found_in_text_only_when_unambiguous(self):
        text = "dashboard work belongs in fleet-dashboard; also dup and biffo-platform-app"
        self.assertEqual(triage.find_bare_repo_mentions(text, ENABLED), ["example-owner/fleet-dashboard"])

    def test_resolved_repos_reach_the_brief(self):
        brief = triage.build_triage_brief("t", "b", Path("/tmp/x"), "", ["example-owner/fleet-dashboard"])
        self.assertIn("- example-owner/fleet-dashboard", brief)


class SplittingRoutesToEpicTest(unittest.TestCase):
    def test_needs_splitting_output_extracts_as_epic(self):
        from verdict.triage_tokens import extract
        token = extract("not one bounded unit, needs splitting; planner decomposes\nVERDICT: EPIC")
        self.assertEqual(token, "EPIC")

    def test_agent_brief_routes_splitting_to_epic_not_not_ready(self):
        text = (Path(__file__).resolve().parent.parent / ".claude/agents/triage.md").read_text()
        self.assertIn("needs splitting", text)
        self.assertIn("never `NOT_READY`", text)


class ExtractAskTest(unittest.TestCase):
    def test_extracts_ask_block(self):
        self.assertEqual(triage.extract_ask("why\n### Ask\nPick A or B?\nVERDICT: NOT_READY"), "Pick A or B?")

    def test_missing_or_empty_ask_is_none(self):
        self.assertIsNone(triage.extract_ask("reasons\nVERDICT: NOT_READY"))
        self.assertIsNone(triage.extract_ask("### Ask\n\nVERDICT: NOT_READY"))


class FormatEpicCommentTest(unittest.TestCase):
    def test_includes_reasoning(self):
        body = triage.format_epic_comment("this is a tracker for several other issues")
        self.assertIn("EPIC", body)
        self.assertIn("this is a tracker for several other issues", body)


@patch("consumer.triage.route_to_open_pr", new=lambda *a, **k: None)
class CheckReadyForTriageTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.discard_pr.resolved_discards", return_value=[])  # its read: no resolved decision
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.waiting.open_waits", return_value=[])
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.waiting.unacted_answer", return_value=None)
        p.start()
        self.addCleanup(p.stop)
        patcher = patch("consumer.triage.owner_input", return_value=OwnerInput([], ""))
        patcher.start()
        self.addCleanup(patcher.stop)

    @patch("consumer.transition._write_issue")
    @patch("consumer.triage.post_issue_comment")
    @patch("consumer.triage.run_triage_check")
    @patch("consumer.triage.checkout_pr")
    @patch("consumer.triage.cleanup")
    def test_ready_verdict_labels_ready_and_does_not_comment(
        self, mock_cleanup, mock_checkout, mock_run, mock_comment, mock_label
    ):
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run.return_value = ("READY", "checked both failure classes, found neither")
        mock_label.return_value = True

        outcome = triage.check_ready_for_triage("owner/repo", 42, "title", "body", "main")

        mock_label.assert_called_once_with(Item("owner/repo", 42), issue_state.STATE_READY)
        mock_comment.assert_not_called()
        self.assertIn("READY", outcome)
        self.assertIn("labelled ready", outcome)
        mock_cleanup.assert_called_once_with(Path("/tmp/fake-workdir"))

    @patch("consumer.transition._write_issue")
    @patch("consumer.triage.post_issue_comment")
    @patch("consumer.triage.run_triage_check")
    @patch("consumer.triage.checkout_pr")
    @patch("consumer.triage.cleanup")
    def test_not_ready_verdict_comments_and_labels_needs_human(
        self, mock_cleanup, mock_checkout, mock_run, mock_comment, mock_label
    ):
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run.return_value = ("NOT_READY", "the referenced script does not exist in this checkout\n### Ask\nWhich repo holds the script?\nOptions:\n- repo A\n- repo B\nVERDICT: NOT_READY")
        mock_label.return_value = True

        outcome = triage.check_ready_for_triage("owner/repo", 42, "title", "body", "main")

        mock_comment.assert_called_once()
        self.assertIn("the referenced script does not exist", mock_comment.call_args[0][2])
        mock_label.assert_called_once_with(Item("owner/repo", 42), issue_state.STATE_NEEDS_HUMAN)
        self.assertIn("NOT_READY", outcome)
        self.assertIn("labelled needs-human", outcome)

    def test_triage_not_ready_on_routed_issue_bounces_and_never_decides(self):
        with patch("consumer.triage.route_to_open_pr", return_value=None), \
                patch("consumer.triage.checkout_pr", return_value=Path("/tmp/fake")), \
                patch("consumer.triage.cleanup"), \
                patch("consumer.triage.run_triage_check",
                      return_value=("NOT_READY", "the diff will not apply\n### Ask\nFix it?\nVERDICT: NOT_READY")), \
                patch("consumer.triage.decide") as decide, \
                patch("consumer.extensions.biffo.template_routing.bounce", return_value="ok") as bounce:
            out = triage.check_ready_for_triage("example-owner/biffo-template", 2399, "t", "<!-- fleet-template-routing: o/inst#7 -->\nbody", "dev")
        decide.assert_not_called()
        bounce.assert_called_once()
        self.assertIn("bounced", out)

    @patch("consumer.transition._write_issue")
    @patch("consumer.triage.post_issue_comment")
    @patch("consumer.triage.run_triage_check")
    @patch("consumer.triage.checkout_pr")
    @patch("consumer.triage.cleanup")
    def test_not_ready_without_an_ask_is_counted_retried_once_then_waits(
        self, mock_cleanup, mock_checkout, mock_run, mock_comment, mock_label
    ):
        fake = Fake(self)
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run.return_value = ("NOT_READY", "vague reasons, no ask")

        outcome = triage.check_ready_for_triage("owner/repo", 42, "title", "body", "main")

        mock_comment.assert_not_called()
        mock_label.assert_not_called()
        self.assertEqual(mock_run.call_count, 2)
        self.assertTrue(no_verdict.waited(outcome), outcome)
        self.assertEqual(fake.labels[("owner/repo", 42)], {"waiting"})
        self.assertEqual([g["title"] for g in fake.gaps.values()], [no_verdict.GAP_TITLE])
        self.assertEqual(fake.needs_human, [])

    @patch("consumer.triage.decide")
    @patch("consumer.triage.run_triage_check")
    @patch("consumer.triage.checkout_pr", return_value=Path("fake-workdir"))
    @patch("consumer.triage.cleanup")
    def test_the_retry_after_a_not_ready_without_an_ask_is_acted_on(
        self, mock_cleanup, mock_checkout, mock_run, mock_decide
    ):
        fake = Fake(self)
        mock_run.side_effect = [("NOT_READY", "no ask"), ("NOT_READY", "x\n### Ask\nWhich?\n")]
        mock_decide.return_value.describe.return_value = "asked"

        with patch("consumer.waiting.unacted_answer", return_value=None):
            outcome = triage.check_ready_for_triage("owner/repo", 42, "title", "body", "main")

        self.assertEqual(outcome, "NOT_READY: asked")
        mock_decide.assert_called_once()
        self.assertEqual(fake.gaps, {})

    @patch("consumer.open_pr_dependency.depend_on_open_pr", return_value=True)
    @patch("consumer.open_pr_dependency.find_prs_introducing_symbols", return_value=[9])
    @patch("consumer.open_pr_dependency.list_open_prs", return_value=[])
    @patch("consumer.triage.run_triage_check",
           return_value=("NOT_READY", "no ask\n### Missing symbol: foo\n"))
    @patch("consumer.triage.checkout_pr", return_value=Path("fake-workdir"))
    @patch("consumer.triage.cleanup")
    def test_not_ready_without_an_ask_but_a_missing_symbol_in_a_pr_is_routed_once(
        self, mock_cleanup, mock_checkout, mock_run, mock_prs, mock_find, mock_depend
    ):
        fake = Fake(self)

        outcome = triage.check_ready_for_triage("owner/repo", 42, "title", "body", "main")

        self.assertTrue(outcome.startswith("BLOCKED_ON open PR(s) #9"), outcome)
        mock_run.assert_called_once()
        mock_depend.assert_called_once()
        self.assertEqual(fake.gaps, {})

    @patch("consumer.triage.epic_issue_labels", return_value={"epic"})
    @patch("consumer.triage.dispatch_planner", return_value="PLAN: posted")
    @patch("consumer.triage.run_triage_check", return_value=("NOT_READY", "no ask"))
    @patch("consumer.triage.checkout_pr", return_value=Path("fake-workdir"))
    @patch("consumer.triage.cleanup")
    def test_not_ready_without_an_ask_on_an_epic_goes_to_the_planner(
        self, mock_cleanup, mock_checkout, mock_run, mock_planner, mock_labels
    ):
        fake = Fake(self)

        outcome = triage.check_ready_for_triage("owner/repo", 42, "title", "body", "main")

        self.assertTrue(outcome.startswith("EPIC:"), outcome)
        mock_run.assert_called_once()
        mock_planner.assert_called_once()
        self.assertEqual(fake.gaps, {})

    @patch("consumer.transition._write_issue")
    @patch("consumer.triage.post_issue_comment")
    @patch("consumer.triage.run_triage_check", return_value=("BLOCKED_ON", "waiting on something"))
    @patch("consumer.triage.checkout_pr", return_value=Path("fake-workdir"))
    @patch("consumer.triage.cleanup")
    def test_blocked_on_without_a_target_is_counted_retried_once_then_waits(
        self, mock_cleanup, mock_checkout, mock_run, mock_comment, mock_label
    ):
        for keep_ready in (False, True):  # True: the pre-claim re-triage of a `ready` issue
            with self.subTest(keep_ready=keep_ready):
                fake = Fake(self)
                mock_run.reset_mock()

                outcome = triage.check_ready_for_triage(
                    "owner/repo", 42, "title", "body", "main", keep_ready=keep_ready)

                mock_comment.assert_not_called()
                mock_label.assert_not_called()
                self.assertEqual(mock_run.call_count, 2)
                self.assertTrue(no_verdict.waited(outcome), outcome)
                self.assertFalse(outcome.startswith("READY"), outcome)  # no claim
                self.assertEqual(fake.labels[("owner/repo", 42)], {"waiting"})
                self.assertEqual([g["title"] for g in fake.gaps.values()], [no_verdict.GAP_TITLE])
                self.assertEqual(fake.needs_human, [])

    @patch("consumer.triage._target_met", return_value=False)
    @patch("consumer.triage.depend_on_target", return_value=True)
    @patch("consumer.triage.run_triage_check")
    @patch("consumer.triage.checkout_pr", return_value=Path("fake-workdir"))
    @patch("consumer.triage.cleanup")
    def test_the_retry_after_a_blocked_on_without_a_target_is_acted_on(
        self, mock_cleanup, mock_checkout, mock_run, mock_depend, mock_met
    ):
        fake = Fake(self)
        mock_run.side_effect = [("BLOCKED_ON", "no target"), ("BLOCKED_ON", "x\n### Blocked on: #7\n")]

        outcome = triage.check_ready_for_triage("owner/repo", 42, "title", "body", "main")

        self.assertEqual(outcome, "BLOCKED_ON: #7 (wait recorded)")
        mock_depend.assert_called_once()
        self.assertEqual(fake.gaps, {})

    @patch("consumer.open_pr_dependency.depend_on_open_pr", return_value=True)
    @patch("consumer.open_pr_dependency.find_prs_introducing_symbols", return_value=[9])
    @patch("consumer.open_pr_dependency.list_open_prs", return_value=[])
    @patch("consumer.triage.run_triage_check",
           return_value=("BLOCKED_ON", "no target\n### Missing symbol: foo\n"))
    @patch("consumer.triage.checkout_pr", return_value=Path("fake-workdir"))
    @patch("consumer.triage.cleanup")
    def test_blocked_on_without_a_target_but_a_missing_symbol_in_a_pr_is_routed_once(
        self, mock_cleanup, mock_checkout, mock_run, mock_prs, mock_find, mock_depend
    ):
        fake = Fake(self)

        outcome = triage.check_ready_for_triage("owner/repo", 42, "title", "body", "main")

        self.assertTrue(outcome.startswith("BLOCKED_ON open PR(s) #9"), outcome)
        mock_run.assert_called_once()
        mock_depend.assert_called_once()
        self.assertEqual(fake.gaps, {})

    @patch("consumer.triage.epic_issue_labels", return_value={"epic"})
    @patch("consumer.triage.dispatch_planner", return_value="PLAN: posted")
    @patch("consumer.triage.run_triage_check", return_value=("BLOCKED_ON", "no target"))
    @patch("consumer.triage.checkout_pr", return_value=Path("fake-workdir"))
    @patch("consumer.triage.cleanup")
    def test_blocked_on_without_a_target_on_an_epic_goes_to_the_planner(
        self, mock_cleanup, mock_checkout, mock_run, mock_planner, mock_labels
    ):
        fake = Fake(self)

        outcome = triage.check_ready_for_triage("owner/repo", 42, "title", "body", "main")

        self.assertTrue(outcome.startswith("EPIC:"), outcome)
        mock_run.assert_called_once()
        mock_planner.assert_called_once()
        self.assertEqual(fake.gaps, {})

    @patch("consumer.triage.dispatch_planner")
    @patch("consumer.triage.mark_as_epic")
    @patch("consumer.triage.post_issue_comment")
    @patch("consumer.triage.run_triage_check")
    @patch("consumer.triage.checkout_pr")
    @patch("consumer.triage.cleanup")
    def test_epic_verdict_comments_marks_as_epic_and_dispatches_planner_inline(
        self, mock_cleanup, mock_checkout, mock_run, mock_comment, mock_mark, mock_planner
    ):
        # EPIC is a distinct outcome from NOT_READY: a tracker isn't a "problem" routed
        # to needs-human, it's a different kind of issue. The planner dispatch is INLINE,
        # not swept -- this call already runs off a real issues.opened webhook, so there's
        # no reason to wait for a periodic sweep to notice what's already known here.
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run.return_value = ("EPIC", "this issue tracks five separate milestones")
        mock_mark.return_value = True
        mock_planner.return_value = "PLAN: posted, labelled epic-plan-proposed"

        outcome = triage.check_ready_for_triage("owner/repo", 42, "title", "body", "main")

        mock_comment.assert_called_once()
        self.assertIn("tracks five separate milestones", mock_comment.call_args[0][2])
        mock_mark.assert_called_once_with("owner/repo", 42)
        mock_planner.assert_called_once_with("owner/repo", 42, "title", "body", "main", target_repos=[])
        self.assertIn("EPIC", outcome)
        self.assertIn("marked as epic", outcome)
        self.assertIn("PLAN: posted", outcome)

    @patch("consumer.triage.dispatch_planner")
    @patch("consumer.triage.mark_as_epic", return_value=False)
    @patch("consumer.triage.post_issue_comment")
    @patch("consumer.triage.run_triage_check", return_value=("EPIC", "tracks five milestones"))
    @patch("consumer.triage.checkout_pr", return_value=Path("fake-workdir"))
    @patch("consumer.triage.cleanup")
    def test_a_failed_epic_label_says_nothing_about_the_planner(
        self, mock_cleanup, mock_checkout, mock_run, mock_comment, mock_mark, mock_planner
    ):
        outcome = triage.check_ready_for_triage("owner/repo", 42, "title", "body", "main")

        mock_comment.assert_not_called()
        mock_planner.assert_not_called()
        self.assertIn("label FAILED", outcome)

    @patch("consumer.triage.epic_issue_labels", return_value={"epic"})
    @patch("consumer.transition._write_issue")
    @patch("consumer.triage.dispatch_planner")
    @patch("consumer.triage.post_issue_comment")
    @patch("consumer.triage.run_triage_check")
    @patch("consumer.triage.checkout_pr")
    @patch("consumer.triage.cleanup")
    def test_epic_labelled_issue_goes_to_planner_even_when_agent_says_ready(
        self, mock_cleanup, mock_checkout, mock_run, mock_comment, mock_planner, mock_label, _labels
    ):
        mock_checkout.return_value = Path("fake-workdir")
        mock_run.return_value = ("READY", "small enough")
        mock_planner.return_value = "PLAN: posted"

        outcome = triage.check_ready_for_triage("owner/repo", 42, "title", "body", "main")

        mock_planner.assert_called_once()
        mock_label.assert_not_called()
        self.assertIn("EPIC", outcome)

    @patch("consumer.triage.dispatch_planner")
    @patch("consumer.triage.mark_as_epic")
    @patch("consumer.triage.post_issue_comment")
    @patch("consumer.triage.run_triage_check")
    @patch("consumer.triage.checkout_pr")
    @patch("consumer.triage.cleanup")
    def test_epic_mark_failure_is_reported_and_planner_never_dispatched(
        self, mock_cleanup, mock_checkout, mock_run, mock_comment, mock_mark, mock_planner
    ):
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run.return_value = ("EPIC", "tracks several milestones")
        mock_mark.return_value = False

        outcome = triage.check_ready_for_triage("owner/repo", 42, "title", "body", "main")

        mock_planner.assert_not_called()
        self.assertIn("FAILED", outcome)
        self.assertNotIn("marked as epic", outcome)

    @patch("consumer.triage.dispatch_cross_repo")
    @patch("consumer.triage.post_issue_comment")
    @patch("consumer.triage.run_triage_check")
    @patch("consumer.triage.checkout_pr")
    @patch("consumer.triage.cleanup")
    def test_cross_repo_verdict_dispatches_filing_and_does_not_comment_or_label_itself(
        self, mock_cleanup, mock_checkout, mock_run, mock_comment, mock_dispatch
    ):
        # CROSS_REPO delegates entirely to consumer.cross_repo.dispatch_cross_repo, which
        # owns its own commenting/closing -- triage.py itself must not also post a comment
        # or set a label, or the source issue would get double-handled.
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run.return_value = ("CROSS_REPO", "### File in: owner/other-repo\ntitle\nbody\n\nVERDICT: CROSS_REPO")
        mock_dispatch.return_value = "filed 1 issue(s) [('owner/other-repo', 183)], closed"

        outcome = triage.check_ready_for_triage("owner/repo", 42, "title", "body", "main")

        mock_dispatch.assert_called_once_with(
            "owner/repo", 42, "### File in: owner/other-repo\ntitle\nbody\n\nVERDICT: CROSS_REPO"
        )
        mock_comment.assert_not_called()
        self.assertIn("CROSS_REPO", outcome)
        self.assertIn("filed 1 issue(s)", outcome)

    @patch("consumer.triage.check_issue_closure")
    @patch("consumer.transition._write_issue")
    @patch("consumer.triage.post_issue_comment")
    @patch("consumer.triage.run_triage_check")
    @patch("consumer.triage.checkout_pr")
    @patch("consumer.triage.cleanup")
    def test_looks_done_confirmed_by_closer_closes_with_zero_further_action(
        self, mock_cleanup, mock_checkout, mock_run, mock_comment, mock_label, mock_secretly_done
    ):
        # The whole point of LOOKS_DONE: the closer independently confirms it, armed with
        # triage's own findings -- no needs-human comment or label from triage.py itself.
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run.return_value = ("LOOKS_DONE", "the checkout already has this, see line 645")
        mock_secretly_done.return_value = "CLOSE: closed, labelled closed-by-fleet"

        outcome = triage.check_ready_for_triage("owner/repo", 42, "title", "body", "main")

        mock_secretly_done.assert_called_once_with(
            "owner/repo", 42, "title", "body", "main", extra_evidence="the checkout already has this, see line 645",
            trigger=run_item.LOOKS_DONE,
        )
        mock_comment.assert_not_called()
        mock_label.assert_not_called()
        self.assertIn("LOOKS_DONE", outcome)
        self.assertIn("closed", outcome)

    @patch("consumer.escalate.fail_on_fault", return_value=True)
    @patch("consumer.triage.check_issue_closure")
    @patch("consumer.transition._write_issue")
    @patch("consumer.triage.post_issue_comment")
    @patch("consumer.triage.run_triage_check")
    @patch("consumer.triage.checkout_pr")
    @patch("consumer.triage.cleanup")
    def test_looks_done_not_confirmed_by_closer_is_left_to_the_full_closer(
        self, mock_cleanup, mock_checkout, mock_run, mock_comment, mock_label, mock_closer, mock_gap
    ):
        # Triage said "looks done" and the closer could not confirm. The
        # full closer routes that itself (wait, verifier, gaps, or its own decision); triage adds nothing.
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run.return_value = ("LOOKS_DONE", "the resync looks done, but deploy status isn't verifiable here")
        mock_closer.return_value = "UNVERIFIED: dispatched verifier -- verified, evidence posted"

        outcome = triage.check_ready_for_triage("owner/repo", 42, "title", "body", "main")

        mock_closer.assert_called_once_with(
            "owner/repo", 42, "title", "body", "main",
            extra_evidence="the resync looks done, but deploy status isn't verifiable here",
            trigger=run_item.LOOKS_DONE)
        mock_gap.assert_not_called()
        mock_label.assert_not_called()
        mock_comment.assert_not_called()
        self.assertEqual(outcome, "LOOKS_DONE: UNVERIFIED: dispatched verifier -- verified, evidence posted")

    @patch("consumer.escalate.fail_on_fault")
    @patch("consumer.triage.check_issue_closure")
    @patch("consumer.transition._write_issue", return_value=True)
    @patch("consumer.triage.post_issue_comment", return_value=True)
    @patch("consumer.triage.run_triage_check")
    @patch("consumer.triage.checkout_pr")
    @patch("consumer.triage.cleanup")
    def test_looks_done_but_closer_finds_gaps_is_left_to_the_full_closer(
        self, mock_cleanup, mock_checkout, mock_run, mock_comment, mock_label, mock_closer, mock_gap
    ):
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run.return_value = ("LOOKS_DONE", "looks done")
        mock_closer.return_value = "NOT_CLOSE: 1 gap(s), re-queued as ready, left open"

        outcome = triage.check_ready_for_triage("owner/repo", 42, "title", "body", "main")

        mock_gap.assert_not_called()
        mock_label.assert_not_called()
        self.assertEqual(outcome, "LOOKS_DONE: NOT_CLOSE: 1 gap(s), re-queued as ready, left open")

    @patch("consumer.transition._write_issue")
    @patch("consumer.triage.post_issue_comment")
    @patch("consumer.triage.run_triage_check")
    @patch("consumer.triage.checkout_pr")
    @patch("consumer.triage.cleanup")
    def test_no_verdict_is_retried_once_then_waits(
        self, mock_cleanup, mock_checkout, mock_run, mock_comment, mock_label
    ):
        # A run without a verdict judged nothing: neither bucket, one retry, then a wait.
        fake = Fake(self)
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run.return_value = (None, "ran out of turns")

        outcome = triage.check_ready_for_triage("owner/repo", 42, "title", "body", "main")

        mock_comment.assert_not_called()
        self.assertEqual(mock_run.call_count, 2)
        self.assertTrue(no_verdict.waited(outcome), outcome)
        self.assertEqual(fake.labels[("owner/repo", 42)], {"waiting"})
        self.assertEqual(fake.needs_human, [])

    @patch("consumer.transition._write_issue")
    @patch("consumer.triage.post_issue_comment")
    @patch("consumer.triage.run_triage_check")
    @patch("consumer.triage.checkout_pr")
    @patch("consumer.triage.cleanup")
    def test_label_failure_is_reported_not_claimed_as_success(
        self, mock_cleanup, mock_checkout, mock_run, mock_comment, mock_label
    ):
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run.return_value = ("READY", "checked both failure classes, found neither")
        mock_label.return_value = False

        outcome = triage.check_ready_for_triage("owner/repo", 42, "title", "body", "main")

        self.assertIn("FAILED", outcome)
        self.assertNotIn("labelled ready", outcome)

    @patch("consumer.transition._write_issue")
    @patch("consumer.triage.post_issue_comment")
    @patch("consumer.triage.run_triage_check")
    @patch("consumer.triage.checkout_pr")
    @patch("consumer.triage.cleanup")
    @patch("consumer.triage.owner_input")
    def test_owner_comment_reaches_the_triage_brief_not_only_the_body(
        self, mock_owner_comments, mock_cleanup, mock_checkout, mock_run, mock_comment, mock_label
    ):
        # The whole point of this fix: a real human correction posted as a COMMENT must
        # reach triage, not just whatever the stale issue body still says.
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run.return_value = ("READY", "checked both failure classes, found neither")
        mock_label.return_value = True
        mock_owner_comments.return_value = OwnerInput([
            {"author": {"login": "example-owner"}, "authorAssociation": "OWNER",
             "body": "Confirmed: this is unblocked now, proceed.", "createdAt": "2031-09-30T10:00:00Z"}
        ], "")

        triage.check_ready_for_triage("owner/repo", 42, "title", "the stale body says blocked", "main")

        mock_owner_comments.assert_called_once()
        self.assertEqual(mock_owner_comments.call_args[0][0][:2], ("owner/repo", 42))
        passed_brief = mock_run.call_args[0][1]
        self.assertIn("Owner decisions / corrections (newest last)", passed_brief)
        self.assertIn("Confirmed: this is unblocked now, proceed.", passed_brief)
        self.assertIn("overrides the body where they conflict", passed_brief)

    @patch("consumer.triage.run_triage_check")
    @patch("consumer.triage.checkout_pr")
    @patch("consumer.triage.cleanup")
    def test_cleanup_runs_even_if_check_raises(self, mock_cleanup, mock_checkout, mock_run):
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run.side_effect = RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            triage.check_ready_for_triage("owner/repo", 42, "title", "body", "main")

        mock_cleanup.assert_called_once_with(Path("/tmp/fake-workdir"))


if __name__ == "__main__":
    unittest.main()


LIVE_ONLY_BODY = "Run it.\n\n## Done when\n- [ ] the live run on dev passes\n"
MIXED_BODY = "Fix X.\n\n## Done when\n- [ ] the code change lands\n- [ ] verified live on dev\n"


@patch("consumer.triage.route_to_open_pr", new=lambda *a, **k: None)
@patch("consumer.discard_pr.resolved_discards", new=lambda *a, **k: [])
@patch("consumer.triage.fetch_referenced_specs_section", new=lambda *a, **k: "")
@patch("consumer.triage.load_enabled_repos", new=lambda: set())
@patch("consumer.triage.write_dispatch_status", new=lambda *a, **k: None)
class DefaultBranchCiTest(unittest.TestCase):
    CI = ("\n\n## CI on the default branch (GitHub Actions on `dev` at `7565ab12`, the commit this checkout is at)\n"
          "- JS (lint, types, test, audit): success")

    @patch("consumer.triage.run_triage_check", return_value=(None, "no verdict"))
    @patch("consumer.triage.checkout_pr", return_value=Path("/tmp/fake-workdir"))
    @patch("consumer.triage.cleanup")
    def test_default_branch_ci_reaches_the_triage_brief(self, mock_cleanup, mock_checkout, mock_run):
        # triage asked the owner to override or ignore a low advisory "failing the
        # audit" while the default branch's CI run passed `JS (lint, types, test, audit)`; triage never saw it.
        Fake(self)
        with patch("consumer.triage.owner_input", return_value=OwnerInput([], "")), \
                patch("consumer.triage.default_branch_ci_evidence", return_value=self.CI) as ci:
            triage.check_ready_for_triage("o/r", 2451, "Audit still flags a low advisory", "body", "dev")
        self.assertEqual(ci.call_args.args[:2], ("o/r", "dev"))
        self.assertIn("JS (lint, types, test, audit): success", mock_run.call_args.args[1])


@patch("consumer.triage.route_to_open_pr", new=lambda *a, **k: None)
@patch("consumer.triage.owner_input", new=lambda *a, **k: OwnerInput([], ""))
@patch("consumer.triage.fetch_referenced_specs_section", new=lambda *a, **k: "")
@patch("consumer.triage.load_enabled_repos", new=lambda: set())
@patch("consumer.triage.write_dispatch_status")
@patch("consumer.triage.cleanup")
@patch("consumer.triage.checkout_pr", return_value=Path("/tmp/fake-workdir"))
class VerifyLaneTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.discard_pr.resolved_discards", return_value=[])  # its read: no resolved decision
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.waiting.open_waits", return_value=[])
        p.start()
        self.addCleanup(p.stop)

    @patch("consumer.verify.verify_live_issue", return_value="VERIFY: verified, evidence posted; closer: CLOSE: closed")
    @patch("consumer.transition._write_issue")
    @patch("consumer.triage.run_triage_check")
    def test_live_only_issue_triages_to_verify_deterministically(self, mock_run, mock_label, mock_verify, *_):
        outcome = triage.check_ready_for_triage("owner/repo", 7, "t", LIVE_ONLY_BODY, "main")
        mock_run.assert_not_called()  # classify_issue_body-based, no agent verdict needed
        mock_verify.assert_called_once()
        self.assertEqual(mock_verify.call_args.args[:5], ("owner/repo", 7, "t", LIVE_ONLY_BODY, "main"))
        mock_label.assert_not_called()
        self.assertIn("VERIFY", outcome)

    @patch("consumer.verify.verify_live_issue", return_value="VERIFY: verified, evidence posted; closer: CLOSE: closed")
    @patch("consumer.transition._write_issue")
    @patch("consumer.triage.run_triage_check", return_value=("VERIFY", "only a live run remains"))
    def test_agent_verify_verdict_dispatches_verifier(self, _run, mock_label, mock_verify, *_):
        body = "Run it, then watch prod."
        outcome = triage.check_ready_for_triage("owner/repo", 7, "t", body, "main")
        mock_verify.assert_called_once_with("owner/repo", 7, "t", body, "main", extra_evidence="only a live run remains", fallback_items=("t",))
        mock_label.assert_not_called()
        self.assertIn("VERIFY", outcome)

    @patch("consumer.verify.verify_live_issue")
    @patch("consumer.transition._write_issue", return_value=True)
    @patch("consumer.triage.run_triage_check", return_value=("READY", "needs code"))
    def test_mixed_issue_still_goes_to_implementer(self, _run, mock_label, mock_verify, *_):
        from consumer.live_done_when import is_live_only
        self.assertFalse(is_live_only(MIXED_BODY))
        self.assertTrue(is_live_only(LIVE_ONLY_BODY))
        outcome = triage.check_ready_for_triage("owner/repo", 7, "t", MIXED_BODY, "main")
        mock_verify.assert_not_called()
        mock_label.assert_called_once_with(Item("owner/repo", 7), "ready")
        self.assertIn("READY", outcome)

    @patch("consumer.verify.verify_live_issue", return_value="VERIFY: verified, evidence posted; closer: CLOSE: closed")
    @patch("consumer.transition._write_issue", return_value=True)
    @patch("consumer.triage.run_triage_check", return_value=("VERIFY", "live acceptance only"))
    def test_prose_only_live_issue_still_routes_to_verifier(self, _run, mock_label, mock_verify, *_):
        body = "Run the lane end to end against dev. It is done when the verdict cites the real run."
        outcome = triage.check_ready_for_triage("owner/repo", 7, "Live acceptance", body, "main")
        mock_verify.assert_called_once_with("owner/repo", 7, "Live acceptance", body, "main",
                                            extra_evidence="live acceptance only", fallback_items=("Live acceptance",))
        mock_label.assert_not_called()
        self.assertIn("VERIFY", outcome)
