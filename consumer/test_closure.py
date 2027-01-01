import os
import shutil
import tempfile
import unittest
from pathlib import Path
from consumer import run_item
from consumer._testing import no_decider
from consumer import issue_state
from consumer.transition import Item
from unittest.mock import MagicMock, patch
from consumer.owner_comments import OwnerInput

from consumer import closure, dispatch
from consumer.test_no_verdict import Fake
from consumer import no_verdict, reads


# A write to `ready` reads the labels first (a no-op write dispatches nothing), and the pre-claim
# re-triage reads them and spends the budget: none of that reaches gh or the record in these tests.
_LABEL_PATCHES = [patch("consumer.transition._labels_of", return_value=set()),
                  patch("consumer.poll.current_issue_labels", return_value={"ready"}),
                  patch("consumer.budget.allow", return_value=True),
                  # whether an issue is an epic is read from its labels; unreadable labels now defer, so say "none"
                  patch("consumer.epic_state.current_issue_labels", return_value=set())]


def _start_label_patches():
    for p in _LABEL_PATCHES:
        p.start()
        globals().setdefault("_started", []).append(p)


def _stop_label_patches():
    for p in globals().pop("_started", []):
        p.stop()



def completed(returncode=0, stdout="", stderr=""):
    return MagicMock(returncode=returncode, stdout=stdout, stderr=stderr)


def setUpModule():
    _start_label_patches()


def tearDownModule():
    _stop_label_patches()


class BuildClosureBriefTest(unittest.TestCase):
    def test_includes_title_and_body_in_full(self):
        brief = closure.build_closure_brief("the title", "the full body text", Path("/tmp/x"))
        self.assertIn("the title", brief)
        self.assertIn("the full body text", brief)

    def test_includes_the_subject_repos_absolute_path(self):
        brief = closure.build_closure_brief("t", "b", Path("/tmp/some-workdir"))
        self.assertIn("/tmp/some-workdir", brief)

    def test_names_the_admitted_gap_is_still_a_gap(self):
        # The motivating case: a PR's own body can
        # admit a real check was skipped -- that must not get waved through as done.
        brief = closure.build_closure_brief("t", "b", Path("/tmp/x"))
        self.assertIn("never verified", brief)

    def test_no_extra_evidence_omits_the_evidence_section(self):
        brief = closure.build_closure_brief("t", "b", Path("/tmp/x"))
        self.assertNotIn("A separate check found", brief)

    def test_extra_evidence_is_included_and_flagged_for_independent_verification(self):
        # LOOKS_DONE's own use case: triage's specific findings must reach the closer,
        # but never as something to trust at face value.
        brief = closure.build_closure_brief("t", "b", Path("/tmp/x"), extra_evidence="specific findings here")
        self.assertIn("specific findings here", brief)
        self.assertIn("do not take it on trust", brief)
        self.assertNotIn("Accept each `[pass]` entry", brief)

    def test_the_live_verifiers_passes_are_accepted_as_live_evidence(self):
        # A verifier passed the dev read of /api/v1/data/leads and the closer,
        # told to verify all outside evidence itself, said a minute later it "could not check" that same item.
        from consumer.live_done_when import FAIL, PASS, ItemResult, VerificationRecord, format_record

        record = format_record(VerificationRecord((
            ItemResult("After deploy, GET /api/v1/data/leads shows only the seven codes", PASS, "62 leads, 7 codes"),
            ItemResult("Onboarding dashboard columns line up", FAIL, "the dashboard did not load"),
        )))
        brief = closure.build_closure_brief("t", "b", Path("/tmp/x"), extra_evidence=record)
        self.assertIn("GET /api/v1/data/leads", brief)
        self.assertIn("Accept each `[pass]` entry as that live item's evidence", brief)
        self.assertIn("A `[fail]` entry is a confirmed gap: report NOT_CLOSE", brief)
        self.assertIn("an `[unverifiable]` entry leaves the item UNVERIFIED", brief)
        self.assertIn("Verify every code and repo item yourself", brief)


FAKE_ENV = {**os.environ, "GH_TOKEN": "fake-token-for-tests"}


class RunClosureCheckTest(unittest.TestCase):
    def setUp(self):
        self.workdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.workdir, True)

    def tearDown(self):
        dispatch.cleanup(self.workdir)

    @patch("consumer.closure.agent_env_for")
    @patch("consumer.closure._run")
    def test_happy_path_returns_token_and_full_text(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        real_output_path = {}

        def fake_run(args, cwd=None, env=None, timeout=None):
            if args[1:3] == ["-m", "consumer.runner"]:
                real_output_path["path"] = Path(args[5])
                real_output_path["path"].write_text('{"result": "checked everything.\\nVERDICT: CLOSE"}')
                return completed(0)
            return completed(0, stdout="CLOSE\n")

        mock_run.side_effect = fake_run
        token, full_text = closure.run_closure_check(self.workdir, "verify this issue", "owner/repo")
        self.assertEqual(token, "CLOSE")
        self.assertIn("checked everything", full_text)

    @patch("consumer.closure.agent_env_for")
    @patch("consumer.closure._run")
    def test_invoked_from_orchestrator_home_with_workdir_as_subject_arg(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV

        def fake_run(args, cwd=None, env=None, timeout=None):
            if args[1:3] == ["-m", "consumer.runner"]:
                Path(args[5]).write_text('{"result": "VERDICT: CLOSE"}')
                return completed(0)
            return completed(0, stdout="CLOSE\n")

        mock_run.side_effect = fake_run
        closure.run_closure_check(self.workdir, "verify this issue", "owner/repo")

        run_call = mock_run.call_args_list[0]
        args, kwargs = run_call
        self.assertEqual(kwargs.get("cwd"), dispatch.ORCHESTRATOR_HOME)
        self.assertEqual(kwargs.get("env"), FAKE_ENV)
        script_args = args[0]
        self.assertEqual(script_args[1:4], ["-m", "consumer.runner", "closer"])
        self.assertEqual(script_args[-1], str(self.workdir))

    @patch("consumer.closure.agent_env_for")
    @patch("consumer.closure._run")
    def test_output_path_is_never_inside_the_subject_workdir(self, mock_run, mock_env):
        # Fail-first target: the output file used to be
        # written straight into workdir, so build.py's/implement.py's/rebase.py's own
        # `git add -A` picked it up and committed it for real. The closer never commits,
        # but the same mistake in its own code was just as real, only invisible.
        mock_env.return_value = FAKE_ENV
        seen_paths = []

        def fake_run(args, cwd=None, env=None, timeout=None):
            if args[1:3] == ["-m", "consumer.runner"]:
                path = Path(args[5])
                seen_paths.append(path)
                path.write_text('{"result": "VERDICT: CLOSE"}')
                return completed(0)
            return completed(0, stdout="CLOSE\n")

        mock_run.side_effect = fake_run
        closure.run_closure_check(self.workdir, "verify this issue", "owner/repo")

        self.assertEqual(len(seen_paths), 1)
        self.assertNotEqual(seen_paths[0].parent, self.workdir)
        self.assertFalse(seen_paths[0].parent.is_relative_to(self.workdir))

    @patch("consumer.closure.agent_env_for")
    @patch("consumer.closure._run")
    def test_no_output_returns_none_with_explanation(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(1)
        token, full_text = closure.run_closure_check(self.workdir, "verify this issue", "owner/repo")
        self.assertIsNone(token)
        self.assertIn("no output at all", full_text)

    @patch("consumer.closure.agent_env_for")
    @patch("consumer.closure._run")
    def test_extract_failure_returns_none_but_keeps_full_text(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV

        def fake_run(args, cwd=None, env=None, timeout=None):
            if args[1:3] == ["-m", "consumer.runner"]:
                Path(args[5]).write_text('{"result": "reasoning with no VERDICT line"}')
                return completed(0)
            return completed(1, stderr="no VERDICT line found")

        mock_run.side_effect = fake_run
        token, full_text = closure.run_closure_check(self.workdir, "verify this issue", "owner/repo")
        self.assertIsNone(token)
        self.assertIn("reasoning with no VERDICT line", full_text)


class FormatCommentTest(unittest.TestCase):
    def test_close_says_closing(self):
        body = closure.format_comment("CLOSE", "reasoning")
        self.assertIn("CLOSE", body)
        self.assertIn("closing", body)

    def test_a_verdict_that_is_not_close_says_what_the_fleet_did_and_asks_nothing(self):
        body = closure.format_comment("NOT_CLOSE", "reasoning", "filed as o/other#9; this issue waits on it.")
        self.assertIn("**NOT_CLOSE** -- filed as o/other#9", body)
        self.assertIn("reasoning", body)
        self.assertNotIn("needs-human", body)
        self.assertNotIn("decide", body)

    def test_none_token_says_staying_open(self):
        body = closure.format_comment(None, "ran out of turns")
        self.assertIn("NONE", body)
        self.assertIn("staying open", body)
        self.assertIn("ran out of turns", body)


@no_decider
class PendingClosureTest(unittest.TestCase):
    def setUp(self):
        real = closure.fetch_pending_items  # the parser itself is tested here: only an unreadable list is faked

        def pending_items(repo, number):
            got = real(repo, number)
            return [] if got is reads.COULD_NOT_READ else got

        for target, fake in (("consumer.closure.fetch_pending_items", pending_items),
                             ("consumer.closure._covering_item", lambda *a: None)):
            p = patch(target, side_effect=fake)  # comments readable with no Pending items; nothing covers an input
            p.start()
            self.addCleanup(p.stop)
        p = patch("consumer.closure.owner_blocks_close", return_value=None)  # no owner "Not done" comment
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.closure.unanswered_owner_scope", return_value=[])
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.waiting.find_record", return_value=(None, None))  # a readable item with no record
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.waiting.update_record", return_value=True)  # ... whose record can be written
        p.start()
        self.addCleanup(p.stop)

    PENDING = "### Pending\n- live run -- waits on: biffo-template#31\n- deploy -- waits on: next deploy\n"

    def _run(self, token, text, repo="o/r", number=78, runs=None, wait=None):
        """`runs`: the closer's (token, text) per run, when it runs more than once; `wait`: wait_on's side effect."""
        with patch("consumer.closure.env_for"), patch("consumer.closure.install_dependencies"), \
             patch("consumer.closure.cleanup"), patch("consumer.closure.checkout_pr", return_value=Path("/tmp/w")), \
             patch("consumer.closure.owner_input", return_value=OwnerInput([], "")), \
             patch("consumer.closure.write_dispatch_status"), \
             patch("consumer.closure.run_closure_check", side_effect=runs or [(token, text)]) as self.closer, \
             patch("consumer.transition._write_issue", return_value=True) as state, \
             patch("consumer.waiting.wait_on", return_value=True, side_effect=wait) as dep, \
             patch("consumer.epic.load_enabled_repos", return_value=frozenset({"o/r", "o/biffo-template", "o/biffo-plugin-ideation"})), \
             patch("consumer.transition._close_issue") as close, \
             patch("consumer.closure.post_issue_comment") as comment, \
             patch("consumer.escalate.post_issue_comment", new=comment):
            outcome = closure.check_issue_closure(repo, number, "t", "b", "main")
        return outcome, state, dep, close, comment

    def test_a_workflow_wait_naming_the_wrong_repo_is_recorded_on_the_repo_the_commit_is_in(self):
        # The closer named the repo from the issue body's "Filed from" for
        # another repo's own deploy.yml run at that repo's commit; the wait was refused and the item went to the owner.
        sha = "765045bbd5c3cb91b48ba23959c5104e683a51f7"
        text = ("### Pending\n- Dev click-through as Brand HQ -- waits on: "
                f"workflow_succeeded(example-org/example-platform, deploy.yml, {sha})\nVERDICT: UNVERIFIED")
        with patch("consumer.closure._full_sha", side_effect=lambda r, s: r == "example-org/example-service" and sha), \
                patch("consumer.checks.workflow_lookup", return_value=("ok", "deploy.yml")), \
                patch("consumer.escalate.decide") as decide:
            outcome, state, dep, close, comment = self._run("UNVERIFIED", text, repo="example-org/example-service", number=794)
        decide.assert_not_called()
        self.assertEqual(dep.call_args.kwargs["checks"], [("workflow_succeeded", ("example-org/example-service", "deploy.yml", sha))])
        self.assertIn("waiting on workflow_succeeded(example-org/example-service", outcome)

    def test_a_short_sha_in_a_workflow_wait_is_recorded_in_full(self):
        # A short sha: the runs endpoint matches head_sha only in full, so the wait could never be met.
        sha = "4885bc236e1b6a2f09f655ecb7e43e8e5e0be04f"
        text = "### Pending\n- click-through -- waits on: workflow_succeeded(o/r, deploy.yml, 4885bc23)\nVERDICT: UNVERIFIED"
        with patch("consumer.closure._full_sha", return_value=sha):
            outcome, state, dep, close, comment = self._run("UNVERIFIED", text)
        self.assertEqual(dep.call_args.kwargs["checks"], [("workflow_succeeded", ("o/r", "deploy.yml", sha))])

    def test_a_wait_that_could_not_be_recorded_is_retried_and_never_reported_as_waiting(self):
        text = self.PENDING + "VERDICT: UNVERIFIED"
        with patch("consumer.waiting.is_met", return_value=False), patch("consumer.escalate.decide") as decide, \
                patch("consumer.waiting.wait_until", return_value=True) as later:
            outcome, state, _, _, comment = self._run("UNVERIFIED", text, wait=lambda *a, **k: False)
        later.assert_called_once_with(Item("o/r", 78), "Waiting on what the closer's pending result names")
        decide.assert_not_called()
        state.assert_not_called()
        self.assertIn("not recorded", outcome)
        self.assertIn("could not be recorded", comment.call_args.args[2])

    def test_a_refused_wait_goes_back_to_the_closer_once_not_to_the_owner(self):
        bad = "### Pending\n- deploy -- waits on: workflow_succeeded(o/r, deploy-typo.yml, abc1234)\nVERDICT: UNVERIFIED"
        good = "### Pending\n- deploy -- waits on: workflow_succeeded(o/r, deploy.yml, abc1234)\nVERDICT: UNVERIFIED"

        def wait(item, targets, reason, checks=None, on_refusal=None):
            if checks[0][1][1] == "deploy-typo.yml":
                on_refusal("`deploy-typo.yml` is not a workflow of o/r")
                return False
            return True
        with patch("consumer.escalate.decide") as decide:
            outcome, state, dep, close, comment = self._run(
                None, None, runs=[("UNVERIFIED", bad), ("UNVERIFIED", good)], wait=wait)
        decide.assert_not_called()
        self.assertEqual(self.closer.call_count, 2)
        self.assertIn("`deploy-typo.yml` is not a workflow of o/r", self.closer.call_args_list[1].args[1])
        self.assertEqual(dep.call_args.kwargs["checks"], [("workflow_succeeded", ("o/r", "deploy.yml", "abc1234"))])
        self.assertIsNotNone(dep.call_args.kwargs.get("on_refusal"))  # a second refusal is needs-human (test_verification_outcomes)
        self.assertIn("waiting on", outcome)

    def test_pending_on_an_item_that_waits_on_this_issue_closes_it(self):
        # The closer waited on an item ("a push completes in time", its
        # own done-when) while that item waits on this one: a deadlock.
        text = ("### Verification basis\n- push completes in time -- unobserved: no push seen\n"
                "### Pending\n- push completes in time -- waits on: o/r#448\nVERDICT: UNVERIFIED")
        with patch("consumer.waiting.is_met", return_value=False), \
                patch("consumer.waiting.reaches", return_value=True) as reaches, \
                patch("consumer.closure.live_instance_gate", return_value=None), \
                patch("consumer.closure.owner_blocks_close", return_value=None), \
                patch("consumer.closure.unanswered_owner_scope", return_value=[]), \
                patch("consumer.closure.apply_route", return_value=True) as route, \
                patch("consumer.closure.apply_label", return_value=True):
            outcome, state, dep, close, comment = self._run("UNVERIFIED", text)
        dep.assert_not_called()
        reaches.assert_called_once_with(("o/r", 448), ("o/r", 78))
        route.assert_called_once_with("closer", "CLOSE", "o/r", 78)
        self.assertIn("o/r#448", comment.call_args.args[2])
        self.assertIn("CLOSE: closed", outcome)

    def test_pending_on_an_item_becomes_a_recorded_wait_for_both_tokens(self):
        for token in ("UNVERIFIED", "NOT_CLOSE"):
            with patch("consumer.waiting.is_met", return_value=False):
                outcome, state, dep, close, comment = self._run(token, self.PENDING + f"VERDICT: {token}")
            state.assert_not_called()  # only the wait writes a label
            self.assertEqual((dep.call_args.args[0], dep.call_args.args[1]), (Item("o/r", 78), ["o/biffo-template#31"]))
            dep.assert_called_once()
            close.assert_not_called()
            comment.assert_called_once()
            self.assertIn("next deploy", comment.call_args.args[2])

    def test_pending_on_a_check_primitive_is_a_check_condition(self):
        text = "### Pending\n- release -- waits on: release_published(o/biffo-template, core-v9)\nVERDICT: UNVERIFIED"
        outcome, state, dep, close, comment = self._run("UNVERIFIED", text)
        self.assertEqual(dep.call_args.kwargs["checks"], [("release_published", ("o/biffo-template", "core-v9"))])
        state.assert_not_called()

    def test_pending_on_a_ci_run_waits_on_the_check_and_never_decides(self):
        text = "### Pending\n- CI -- waits on: workflow_succeeded(o/r, ci.yml, abc1234)\nVERDICT: UNVERIFIED"
        with patch("consumer.escalate.decide") as decide:
            outcome, state, dep, close, comment = self._run("UNVERIFIED", text)
        decide.assert_not_called()
        dep.assert_called_once()
        self.assertEqual(dep.call_args.kwargs["checks"], [("workflow_succeeded", ("o/r", "ci.yml", "abc1234"))])
        self.assertIn("waiting on", outcome)

    def test_em_dash_bullet_naming_one_qualified_issue_records_an_item_condition(self):
        text = "### Pending\n- fix \u2014 waits on: the merge of o/biffo-template#31 into core\nVERDICT: UNVERIFIED"
        with patch("consumer.waiting.is_met", return_value=False), patch("consumer.escalate.decide") as decide:
            outcome, state, dep, close, comment = self._run("UNVERIFIED", text)
        decide.assert_not_called()
        self.assertEqual((dep.call_args.args[0], dep.call_args.args[1]), (Item("o/r", 78), ["o/biffo-template#31"]))

    def test_a_met_pending_target_goes_to_the_verifier_not_a_decision(self):
        text = "### Pending\n- live run -- waits on: o/biffo-template#31\nVERDICT: UNVERIFIED"
        with patch("consumer.waiting.is_met", return_value=True), \
             patch("consumer.escalate.decide") as decide, \
             patch("consumer.verify.verify_live_issue", return_value="VERIFY: verified") as verify:
            outcome, state, dep, close, comment = self._run("UNVERIFIED", text)
        decide.assert_not_called()
        dep.assert_not_called()
        self.assertEqual(verify.call_args.kwargs["fallback_items"], ["live run"])
        self.assertIn("dispatched verifier", outcome)

    def test_pending_on_nothing_observable_is_the_fleets_not_a_decision(self):
        text = "### Pending\n- deploy -- waits on: next deploy\nVERDICT: UNVERIFIED"
        with patch("consumer.escalate.decide", return_value=True) as decide:
            outcome, state, dep, close, comment = self._run("UNVERIFIED", text)
        dep.assert_not_called()
        decide.assert_not_called()
        state.assert_called_once_with(Item("o/r", 78), issue_state.STATE_NEEDS_HUMAN)
        self.assertIn("nothing the fleet can observe", outcome)

    def test_closing_the_target_reruns_the_closer(self):
        from consumer import waiting
        rec = {"targets": [("o/r", 9)], "reason": waiting.CLOSER_PENDING_REASON}
        with patch("consumer.waiting.current_issue_view", side_effect=[(False, {"waiting"}), (True, set())]), \
             patch("consumer.waiting.find_record", return_value=(1, rec)), \
             patch("consumer.waiting.is_met", return_value=True), \
             patch("consumer.waiting._clear") as clear, \
             patch("consumer.waiting.transition", return_value=True) as tr, \
             patch("consumer.closure.recheck_closure", return_value="CLOSE: closed") as rerun:
            out = waiting.recheck(Item("o/r", 78))
        tr.assert_not_called()  # the closer re-runs with the issue still `waiting`
        rerun.assert_called_once_with("o/r", 78, trigger=run_item.MET_WAIT)
        clear.assert_called_once_with(Item("o/r", 78), met=True)  # closed: the wait is dropped
        self.assertIn("closure re-run", out)

    def test_cleared_pending_wait_dispatches_verifier_with_pending_items(self):
        with patch("consumer.closure.env_for"), patch("consumer.closure.install_dependencies"), \
             patch("consumer.closure.cleanup"), patch("consumer.closure.checkout_pr", return_value=Path("/tmp/w")), \
             patch("consumer.closure.owner_input", return_value=OwnerInput([], "")), \
             patch("consumer.closure.write_dispatch_status"), \
             patch("consumer.closure.run_closure_check", return_value=("UNVERIFIED", "VERDICT: UNVERIFIED")), \
             patch("consumer.closure.fetch_pending_items", return_value=["live run"]), \
             patch("consumer.transition._write_issue", return_value=True) as state, \
             patch("consumer.closure.post_issue_comment"), \
             patch("consumer.verify.verify_live_issue", return_value="VERIFY: verified") as verify:
            outcome = closure.check_issue_closure("o/r", 78, "t", "prose only", "main")
        verify.assert_called_once()
        self.assertEqual(verify.call_args.kwargs["fallback_items"], ["live run"])
        state.assert_not_called()
        self.assertIn("dispatched verifier", outcome)

    def _unverified_with_no_parsed_items(self, body, closer_text="VERDICT: UNVERIFIED"):
        with patch("consumer.closure.env_for"), patch("consumer.closure.install_dependencies"), \
             patch("consumer.closure.cleanup"), patch("consumer.closure.checkout_pr", return_value=Path("/tmp/w")), \
             patch("consumer.closure.owner_input", return_value=OwnerInput([], "")), \
             patch("consumer.closure.write_dispatch_status"), \
             patch("consumer.closure.run_closure_check", return_value=("UNVERIFIED", closer_text)), \
             patch("consumer.closure.fetch_pending_items", return_value=[]), \
             patch("consumer.transition._write_issue", return_value=True) as state, \
             patch("consumer.closure.post_issue_comment"), \
             patch("consumer.verify.verify_live_issue", return_value="VERIFY: verified") as verify:
            outcome = closure.check_issue_closure("o/r", 78, "t", body, "main")
        return outcome, verify, state

    def test_unparsed_done_when_still_dispatches_the_verifier_with_the_bodys_live_asks(self):
        # With no Done-when item parsed, the closer's UNVERIFIED went to needs-human with
        # no verifier run. The verifier now gets the issue's own live asks.
        outcome, verify, state = self._unverified_with_no_parsed_items(
            "Build the panel.\n\nAfterwards, check it on dev as a founder, end to end.\n")
        verify.assert_called_once()
        self.assertEqual(verify.call_args.kwargs["fallback_items"], ["Afterwards, check it on dev as a founder, end to end."])
        state.assert_not_called()
        self.assertIn("dispatched verifier", outcome)

    def test_with_no_live_ask_in_the_body_the_closers_own_account_is_used(self):
        outcome, verify, state = self._unverified_with_no_parsed_items(
            "Build the panel.\n", "The live end-to-end check on dev has not been run.\nVERDICT: UNVERIFIED")
        verify.assert_called_once()
        self.assertEqual(verify.call_args.kwargs["fallback_items"], ["The live end-to-end check on dev has not been run."])

    def test_fetch_pending_items_parses_latest_pending_comment(self):
        body = closure.format_pending_comment("UNVERIFIED", [("live run", "x#1"), ("deploy", "next deploy")], "r")
        comments = [{"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": "other"},
                    {"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": body}]
        with patch("consumer.closure.fetch_raw_comments", return_value=comments):
            self.assertEqual(closure.fetch_pending_items("o/r", 1), ["live run", "deploy"])

    def test_a_gap_after_the_verifier_is_requeued_to_the_implementer(self):
        # The verifier lane no longer parks a live-only issue's gaps as "not implementer work": a live `[fail]` is
        # usually a defect in this repo. Provisioning-only gaps come back as COULD_NOT_COMPLETE.
        text = "### Gaps\n- persona credentials not provisioned\nVERDICT: NOT_CLOSE"
        with patch("consumer.closure.env_for"), patch("consumer.closure.install_dependencies"), \
             patch("consumer.closure.cleanup"), patch("consumer.closure.checkout_pr", return_value=Path("/tmp/w")), \
             patch("consumer.closure.owner_input", return_value=OwnerInput([], "")), \
             patch("consumer.closure.write_dispatch_status"), \
             patch("consumer.owner_comments.fetch_raw_comments", return_value=[]), \
             patch("consumer.closure.run_closure_check", return_value=("NOT_CLOSE", text)), \
             patch("consumer.transition._write_issue", return_value=True) as state, \
             patch("consumer.closure.post_issue_comment"):
            closure.check_issue_closure("o/r", 126, "t", "## Done when\n- [ ] works live on dev\n", "main",
                                        extra_evidence="### Verification record\n- [fail] login refused")
        state.assert_called_once_with(Item("o/r", 126), issue_state.STATE_READY)

    def _gap_run(self, body, comments, text="### Gaps\n- creds missing\nVERDICT: NOT_CLOSE"):
        with patch("consumer.closure.env_for"), patch("consumer.closure.install_dependencies"), \
             patch("consumer.closure.cleanup"), patch("consumer.closure.checkout_pr", return_value=Path("/tmp/w")), \
             patch("consumer.closure.owner_input", return_value=OwnerInput([], "")), \
             patch("consumer.closure.write_dispatch_status"), \
             patch("consumer.owner_comments.fetch_raw_comments", return_value=comments), \
             patch("consumer.closure.run_closure_check", return_value=("NOT_CLOSE", text)), \
             patch("consumer.transition._write_issue", return_value=True) as state, \
             patch("consumer.closure.post_issue_comment"):
            closure.check_issue_closure("o/r", 126, "t", body, "main")
        return state

    def test_verifier_evidence_on_issue_does_not_block_requeue_of_code_gaps(self):
        # A verifier comment on the issue must not park real code gaps (missing buttons) as live-only.
        marker = "<!-- biffo-verifier: repo=o/r issue=126 -->\n- [fail] x"
        text = "### Gaps\n- Panel buttons missing -- CadencesPanel.tsx has no Pause button\nVERDICT: NOT_CLOSE"
        state = self._gap_run("## Done when\n- [ ] Pause and Resume buttons in the panel\n", [{"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": marker}], text)
        state.assert_called_once_with(Item("o/r", 126), issue_state.STATE_READY)

    def test_a_live_only_bodys_gap_is_requeued_to_the_implementer(self):
        state = self._gap_run("## Done when\n- [ ] works live on dev\n", [])
        state.assert_called_once_with(Item("o/r", 126), issue_state.STATE_READY)

    def test_a_live_fail_found_on_dev_is_implementer_work_in_this_repo(self):
        # A verifier reports a writer timing out on dev; the closer
        # must not park it as "the remaining gaps of a live-only issue are not implementer work". The fix is this repo's code.
        body = ("## Done when\n- [ ] On dev, compiling a candidate's PRD finishes and `GET /candidates/{id}/prd.md` "
                "renders the draft\n")
        text = ("### Gaps\n- PRD writer compile times out on dev -- writer run hit the 120s wall-clock timeout, the PRD "
                "ended status=failed and prd.md returned no draft\nVERDICT: NOT_CLOSE")
        state = self._gap_run(body, [{"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": "<!-- biffo-verifier: repo=o/r issue=126 -->\n- [fail] compile timed out"}],
                              text)
        state.assert_called_once_with(Item("o/r", 126), issue_state.STATE_READY)

    def test_ordinary_issue_gap_still_requeues(self):
        state = self._gap_run("## Done when\n- [ ] code lands\n", [])
        state.assert_called_once_with(Item("o/r", 126), issue_state.STATE_READY)

    def test_only_verification_limit_gap_is_needs_human_not_requeued(self):
        text = "### Gaps\n- Could not run the tests here -- pytest and node unavailable in my sandbox; install test deps\nVERDICT: NOT_CLOSE"
        state = self._gap_run("## Done when\n- [ ] code lands\n", [], text)
        state.assert_called_once_with(Item("o/r", 126), issue_state.STATE_NEEDS_HUMAN)

    def test_real_gap_alongside_limit_gap_still_requeues(self):
        text = "### Gaps\n- Could not run the tests here -- no pytest\n- Self-check not built -- missing\nVERDICT: NOT_CLOSE"
        state = self._gap_run("## Done when\n- [ ] code lands\n", [], text)
        state.assert_called_once_with(Item("o/r", 126), issue_state.STATE_READY)

    def test_partial_repo_name_links_to_unique_enabled_repo(self):
        text = "### Pending\n- x -- waits on: ideation#198\nVERDICT: UNVERIFIED"
        _o, _s, dep, _c, _m = self._run("UNVERIFIED", text)
        self.assertEqual((dep.call_args.args[0], dep.call_args.args[1]), (Item("o/r", 78), ["o/biffo-plugin-ideation#198"]))
        dep.assert_called_once()

    def test_unknown_repo_name_gives_no_link(self):
        text = "### Pending\n- x -- waits on: nonesuch#198\nVERDICT: UNVERIFIED"
        _o, _s, dep, _c, comment = self._run("UNVERIFIED", text)
        dep.assert_not_called()
        self.assertIn("nonesuch#198", comment.call_args.args[2])

    def test_an_epic_the_closer_cannot_verify_goes_to_needs_human_with_the_cause(self):
        # Routed exactly as an issue's UNVERIFIED (no live items here, so no verifier): needs-human, never a milestone.
        with patch("consumer.closure._is_epic", return_value=True), \
                patch("consumer.epic.file_gap_milestone") as gap:
            outcome, state, dep, close, comment = self._run("UNVERIFIED", "could not tell\nVERDICT: UNVERIFIED")
        state.assert_called_once_with(Item("o/r", 78), issue_state.STATE_NEEDS_HUMAN)
        gap.assert_not_called()
        close.assert_not_called()
        self.assertIn("could not verify", outcome)

    def test_not_close_with_no_gap_list_is_the_fleets_not_the_owners(self):
        outcome, state, dep, close, comment = self._run("NOT_CLOSE", "real gap\nVERDICT: NOT_CLOSE")
        state.assert_called_once_with(Item("o/r", 78), issue_state.STATE_NEEDS_HUMAN)
        dep.assert_not_called()
        self.assertIn("Needs a person", comment.call_args.args[2])

    GAPS = "### Gaps\n- Self-check not built -- missing\n- Vacuous test -- asserts nothing\nVERDICT: NOT_CLOSE"

    def _run_gaps(self, comment_ok=True, events=None):
        def post(*args):
            if events is not None:
                events.append("comment")
            return comment_ok

        def write(*args, **kwargs):
            if events is not None:
                events.append(("state", args[1] if len(args) > 1 else kwargs))
            return True

        with patch("consumer.closure.checkout_pr", return_value=Path("/tmp/w")), \
             patch("consumer.closure.cleanup"), \
             patch("consumer.closure.install_dependencies", return_value=""), \
             patch("consumer.closure.env_for", return_value={}), \
             patch("consumer.closure.owner_input", return_value=OwnerInput([], "")), \
             patch("consumer.closure.write_dispatch_status"), \
             patch("consumer.closure.run_closure_check", return_value=("NOT_CLOSE", self.GAPS)), \
             patch("consumer.owner_comments.fetch_raw_comments", return_value=[]), \
             patch("consumer.transition._write_issue", side_effect=write) as state, \
             patch("consumer.escalate.post_issue_comment", return_value=True), \
             patch("consumer.closure.post_issue_comment", side_effect=post) as comment:
            self.outcome = closure.check_issue_closure("o/r", 91, "t", "b", "main")
        return state, comment

    def test_the_gap_list_is_posted_before_ready_is_written(self):
        # `ready` is claimed at once; a claim that finds no gap list re-triages, the closer finds the same gaps and
        # re-queues again, and the implementer never runs.
        events = []
        self._run_gaps(events=events)
        self.assertEqual(events[0], "comment")
        self.assertEqual(events[1][0], "state")
        self.assertIn("re-queued as ready", self.outcome)

    def test_a_gap_list_that_could_not_be_posted_is_never_re_queued(self):
        state, comment = self._run_gaps(comment_ok=False)
        written = [c.args[1] for c in state.call_args_list]
        self.assertNotIn(issue_state.STATE_READY, written)
        self.assertIn(issue_state.STATE_NEEDS_HUMAN, written)

    def test_an_epics_gaps_become_a_milestone_never_ready(self):
        # An epic whose milestones closed is checked against its own criteria; what is missing is a new milestone the
        # epic waits on, never `ready` (the implementer works milestones, not epics).
        with patch("consumer.closure._is_epic", return_value=True), \
                patch("consumer.epic_state.current_issue_labels", return_value={"epic"}), \
                patch("consumer.epic.file_gap_milestone", return_value="gap milestone [120] filed, waiting on it") as gap:
            state, comment = self._run_gaps()
        state.assert_not_called()
        repo, number, title, body, source = gap.call_args.args
        self.assertEqual((repo, number), ("o/r", 91))
        self.assertTrue(title.startswith("Epic #91 gap: Self-check not built"))
        self.assertIn("- Vacuous test -- asserts nothing", body)

    def test_gap_list_requeues_as_ready_with_marker(self):
        from consumer import closure_gaps
        state, comment = self._run_gaps()
        state.assert_called_once_with(Item("o/r", 91), issue_state.STATE_READY)
        body = comment.call_args.args[2]
        marker = closure_gaps.last_marker([{"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": body}])
        self.assertEqual(marker[1], ["Self-check not built -- missing", "Vacuous test -- asserts nothing"])

    def test_in_repo_pending_work_requeues_as_ready(self):
        text = "### Pending\n- resync ideation -- needs work in this repo: new resync PR of services/ideation\nVERDICT: NOT_CLOSE"
        for token in ("UNVERIFIED", "NOT_CLOSE"):
            if True:
                outcome, state, dep, close, comment = self._run(token, text)
            state.assert_called_once_with(Item("o/r", 78), issue_state.STATE_READY)
            dep.assert_not_called()
            close.assert_not_called()
            self.assertIn("new resync PR", comment.call_args.args[2])
            self.assertIn("re-queued as ready", outcome)

    ISSUE_225 = (
        "### Pending\n"
        "- Delivery of 4724daa (PR #233) to dev \u2014 waits on: delivered(example-owner/biffo-plugin-idea-scout, "
        "4724daac8a67629006f337fbd9c948a78af02ed1)\n"
        "- Live founder scout \u2026 \u2014 needs the owner's explicit approval on this issue, and the delivery above first.\n"
        "VERDICT: UNVERIFIED")

    def test_225_block_waits_on_delivered_and_reports_the_owner_bullet_as_not_parsed(self):
        outcome, state, dep, close, comment = self._run(
            "UNVERIFIED", self.ISSUE_225, repo="example-owner/biffo-plugin-idea-scout", number=225)
        self.assertEqual(dep.call_args.kwargs["checks"], [(
            "delivered", ("example-owner/biffo-plugin-idea-scout", "4724daac8a67629006f337fbd9c948a78af02ed1"))])
        self.assertIn("Not parsed", comment.call_args.args[2])

    def test_225_owner_choice_is_a_decision_once_the_wait_is_met(self):
        # The delivery bullet is gone (met): only the owner's approval is left.
        text = ("### Pending\n- Live founder scout \u2014 needs the owner's explicit approval on this issue.\n"
                "VERDICT: UNVERIFIED")
        from consumer.escalate import DecideResult
        with patch("consumer.escalate.decide", return_value=DecideResult(True, "proposed")) as decide, \
             patch("consumer.verify.verify_live_issue") as verify:
            outcome, state, dep, close, comment = self._run("UNVERIFIED", text)
        decide.assert_called_once()
        self.assertIn("approval", decide.call_args.kwargs["reserved"])
        verify.assert_not_called()
        dep.assert_not_called()
        self.assertIn("owner's decision", outcome)

    def test_malformed_pending_is_routed_as_an_unverified(self):
        outcome, state, dep, close, comment = self._run("UNVERIFIED", "### Pending\n- no target\nVERDICT: UNVERIFIED")
        state.assert_called_once_with(Item("o/r", 78), issue_state.STATE_NEEDS_HUMAN)


@no_decider
class CheckIssueClosureTest(unittest.TestCase):
    def setUp(self):
        for target, value in (("consumer.closure.fetch_pending_items", []), ("consumer.closure._covering_item", None)):
            p = patch(target, return_value=value)  # no closer Pending items; no open item covers a missing input
            p.start()
            self.addCleanup(p.stop)
        p = patch("consumer.closure.owner_blocks_close", return_value=None)  # no owner "Not done" comment
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.closure.unanswered_owner_scope", return_value=[])
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.waiting.find_record", return_value=(None, None))  # a readable item with no record
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.waiting.update_record", return_value=True)  # ... whose record can be written
        p.start()
        self.addCleanup(p.stop)
        patcher = patch("consumer.closure.owner_input", return_value=OwnerInput([], ""))
        patcher.start()
        self.addCleanup(patcher.stop)

    @patch("consumer.closure.env_for")
    @patch("consumer.closure.install_dependencies")
    @patch("consumer.closure.apply_label")
    @patch("consumer.transition._close_issue")
    @patch("consumer.closure.post_issue_comment")
    @patch("consumer.closure.run_closure_check")
    @patch("consumer.closure.checkout_pr")
    @patch("consumer.closure.cleanup")
    def test_install_dependencies_runs_and_its_status_reaches_the_brief(
        self, mock_cleanup, mock_checkout, mock_run, mock_comment, mock_close, mock_label, mock_install, mock_env
    ):
        # Without this the closer reported UNVERIFIED because
        # `cli/node_modules is missing` -- install_dependencies() existed and was already
        # wired into build.py/implement.py/rebase.py, but never into closure.py, so every
        # closure check ran against an un-installed checkout.
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run.return_value = ("CLOSE", "all verified")
        mock_close.return_value = True
        mock_label.return_value = True
        mock_install.return_value = "npm ci succeeded"

        closure.check_issue_closure("owner/repo", 2110, "title", "body", "main")

        mock_install.assert_called_once()
        self.assertEqual(mock_install.call_args[0][0], Path("/tmp/fake-workdir"))
        passed_brief = mock_run.call_args[0][1]
        self.assertIn("npm ci succeeded", passed_brief)

    @patch("consumer.closure.env_for")
    @patch("consumer.closure.install_dependencies")
    @patch("consumer.closure.apply_label")
    @patch("consumer.transition._close_issue")
    @patch("consumer.closure.post_issue_comment")
    @patch("consumer.closure.run_closure_check")
    @patch("consumer.closure.checkout_pr")
    @patch("consumer.closure.cleanup")
    def test_close_verdict_closes_and_labels(self, mock_cleanup, mock_checkout, mock_run, mock_comment, mock_close, mock_label, mock_install, mock_env):
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run.return_value = ("CLOSE", "all verified")
        mock_close.return_value = True
        mock_label.return_value = True

        outcome = closure.check_issue_closure("owner/repo", 2110, "title", "body", "main")

        mock_close.assert_called_once_with(Item("owner/repo", 2110), "closed")
        mock_label.assert_called_once_with("owner/repo", 2110, "closed-by-fleet")
        self.assertIn("closed", outcome)
        mock_cleanup.assert_called_once_with(Path("/tmp/fake-workdir"))

    @patch("consumer.closure.env_for")
    @patch("consumer.closure.install_dependencies")
    @patch("consumer.transition._write_issue")
    @patch("consumer.transition._close_issue")
    @patch("consumer.closure.post_issue_comment")
    @patch("consumer.closure.run_closure_check")
    @patch("consumer.closure.checkout_pr")
    @patch("consumer.closure.cleanup")
    def test_not_close_verdict_leaves_issue_open(self, mock_cleanup, mock_checkout, mock_run, mock_comment, mock_close, mock_state, mock_install, mock_env):
        # A real NOT_CLOSE must not sit silently unlabeled the way it used to: it goes to needs-human.
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run.return_value = ("NOT_CLOSE", "found a real gap: X was never verified")
        mock_state.return_value = True

        outcome = closure.check_issue_closure("owner/repo", 2110, "title", "body", "main")

        mock_close.assert_not_called()
        mock_state.assert_called_once_with(Item("owner/repo", 2110), issue_state.STATE_NEEDS_HUMAN)
        self.assertIn("NOT_CLOSE", outcome)
        self.assertIn("left open", outcome)

    @patch("consumer.closure.env_for")
    @patch("consumer.closure.install_dependencies")
    @patch("consumer.transition._write_issue")
    @patch("consumer.transition._close_issue")
    @patch("consumer.closure.post_issue_comment")
    @patch("consumer.closure.run_closure_check")
    @patch("consumer.closure.checkout_pr")
    @patch("consumer.closure.cleanup")
    def test_unverified_is_not_a_confirmed_gap(
        self, mock_cleanup, mock_checkout, mock_run, mock_comment, mock_close, mock_state, mock_install, mock_env
    ):
        # UNVERIFIED ("couldn't determine") must not read the same as NOT_CLOSE ("confirmed this is broken"): never
        # re-queued to the implementer; it goes to needs-human.
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run.return_value = ("UNVERIFIED", "the checkout wouldn't build, could not confirm either way")
        mock_state.return_value = True

        outcome = closure.check_issue_closure("owner/repo", 2110, "title", "body", "main")

        mock_close.assert_not_called()
        mock_state.assert_called_once_with(Item("owner/repo", 2110), issue_state.STATE_NEEDS_HUMAN)
        self.assertIn("UNVERIFIED", outcome)
        self.assertIn("left open", outcome)

    @patch("consumer.closure.env_for")
    @patch("consumer.closure.install_dependencies")
    @patch("consumer.transition._write_issue")
    @patch("consumer.transition._close_issue")
    @patch("consumer.closure.post_issue_comment")
    @patch("consumer.closure.run_closure_check")
    @patch("consumer.closure.checkout_pr")
    @patch("consumer.closure.cleanup")
    def test_unverified_label_failure_is_reported_not_claimed_as_success(
        self, mock_cleanup, mock_checkout, mock_run, mock_comment, mock_close, mock_state, mock_install, mock_env
    ):
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run.return_value = ("UNVERIFIED", "could not confirm")
        mock_state.return_value = False

        outcome = closure.check_issue_closure("owner/repo", 2110, "title", "body", "main")

        self.assertIn("FAILED", outcome)
        self.assertNotIn("labelled needs-human", outcome)

    @patch("consumer.closure.env_for")
    @patch("consumer.closure.install_dependencies")
    @patch("consumer.transition._write_issue")
    @patch("consumer.transition._close_issue")
    @patch("consumer.closure.post_issue_comment")
    @patch("consumer.closure.run_closure_check")
    @patch("consumer.closure.checkout_pr")
    @patch("consumer.closure.cleanup")
    def test_no_verdict_leaves_issue_open(self, mock_cleanup, mock_checkout, mock_run, mock_comment, mock_close, mock_state, mock_install, mock_env):
        fake = Fake(self)
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run.return_value = (None, "ran out of turns")

        outcome = closure.check_issue_closure("owner/repo", 2110, "title", "body", "main")

        mock_close.assert_not_called()
        self.assertEqual(mock_run.call_count, 2)
        self.assertTrue(no_verdict.waited(outcome), outcome)
        self.assertEqual(fake.labels[("owner/repo", 2110)], {"waiting"})
        self.assertEqual(fake.needs_human, [])

    @patch("consumer.closure.env_for")
    @patch("consumer.closure.install_dependencies")
    @patch("consumer.transition._write_issue")
    @patch("consumer.transition._close_issue")
    @patch("consumer.closure.post_issue_comment")
    @patch("consumer.closure.run_closure_check")
    @patch("consumer.closure.checkout_pr")
    @patch("consumer.closure.cleanup")
    def test_always_comments_even_when_not_closing(self, mock_cleanup, mock_checkout, mock_run, mock_comment, mock_close, mock_state, mock_install, mock_env):
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run.return_value = ("NOT_CLOSE", "gap found")

        with patch("consumer.escalate._post", return_value=True) as fail_comment:
            closure.check_issue_closure("owner/repo", 2110, "title", "body", "main")

        self.assertEqual(mock_comment.call_count + fail_comment.call_count, 1)

    @patch("consumer.closure.env_for")
    @patch("consumer.closure.install_dependencies")
    @patch("consumer.closure.apply_label")
    @patch("consumer.transition._close_issue")
    @patch("consumer.closure.post_issue_comment")
    @patch("consumer.closure.run_closure_check")
    @patch("consumer.closure.checkout_pr")
    @patch("consumer.closure.cleanup")
    def test_close_call_failure_does_not_claim_closed(self, mock_cleanup, mock_checkout, mock_run, mock_comment, mock_close, mock_label, mock_install, mock_env):
        # Same silent-failure class fixed in decide.py: the outcome string must reflect
        # what actually happened, not what was attempted.
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run.return_value = ("CLOSE", "all verified")
        mock_close.return_value = False

        outcome = closure.check_issue_closure("owner/repo", 2110, "title", "body", "main")

        mock_label.assert_not_called()
        self.assertIn("FAILED", outcome)
        self.assertNotIn(", closed", outcome)

    @patch("consumer.closure.env_for")
    @patch("consumer.closure.install_dependencies")
    @patch("consumer.closure.apply_label")
    @patch("consumer.transition._close_issue")
    @patch("consumer.closure.post_issue_comment")
    @patch("consumer.closure.run_closure_check")
    @patch("consumer.closure.checkout_pr")
    @patch("consumer.closure.cleanup")
    def test_cleanup_runs_even_if_check_raises(self, mock_cleanup, mock_checkout, mock_run, mock_comment, mock_close, mock_label, mock_install, mock_env):
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run.side_effect = RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            closure.check_issue_closure("owner/repo", 2110, "title", "body", "main")

        mock_cleanup.assert_called_once_with(Path("/tmp/fake-workdir"))

    @patch("consumer.closure.env_for")
    @patch("consumer.closure.install_dependencies")
    @patch("consumer.closure.apply_label")
    @patch("consumer.transition._close_issue")
    @patch("consumer.closure.post_issue_comment")
    @patch("consumer.closure.run_closure_check")
    @patch("consumer.closure.checkout_pr")
    @patch("consumer.closure.cleanup")
    @patch("consumer.closure.owner_input")
    def test_owner_comment_reaches_the_closure_brief_not_only_the_body(
        self, mock_owner_comments, mock_cleanup, mock_checkout, mock_run, mock_comment, mock_close, mock_label, mock_install, mock_env
    ):
        # The whole point of this fix: a real human correction posted as a COMMENT must
        # reach the closer, not just whatever the stale issue body still says.
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run.return_value = ("CLOSE", "all verified, including the owner's correction")
        mock_close.return_value = True
        mock_label.return_value = True
        mock_owner_comments.return_value = OwnerInput([
            {"author": {"login": "example-owner"}, "authorAssociation": "OWNER",
             "body": "Confirmed: the v2 release already shipped this.", "createdAt": "2031-09-30T10:00:00Z"}
        ], "")

        closure.check_issue_closure("owner/repo", 2110, "title", "the stale body still says pending", "main")

        mock_owner_comments.assert_called_once()
        self.assertEqual(mock_owner_comments.call_args[0][0][:2], ("owner/repo", 2110))
        passed_brief = mock_run.call_args[0][1]
        self.assertIn("Owner decisions / corrections (newest last)", passed_brief)
        self.assertIn("Confirmed: the v2 release already shipped this.", passed_brief)
        self.assertIn("overrides the body where they conflict", passed_brief)


class OwnerNotDoneBlocksCloseTest(unittest.TestCase):
    """An owner 'Not done' comment must block a CLOSE the closer would otherwise issue."""

    COMMENTS = [
        {"author": {"login": "biffo-bot"}, "authorAssociation": "NONE", "body": "Implemented.", "createdAt": "2031-10-03T17:00:00Z"},
        {"author": {"login": "example-owner"}, "authorAssociation": "OWNER", "body": "Not done: the invite can land in another tenant.", "createdAt": "2031-10-03T18:40:00Z"},
    ]

    def _run(self, comments):
        with patch("consumer.closure.owner_input", return_value=OwnerInput([], "")), \
             patch("consumer.owner_comments.fetch_raw_comments", return_value=comments), \
             patch("consumer.owner_comments.fleet_bot_login", return_value="biffo-bot"), \
             patch("consumer.closure.env_for"), patch("consumer.closure.install_dependencies"), \
             patch("consumer.closure.apply_label"), patch("consumer.closure.post_issue_comment"), \
             patch("consumer.closure._not_close", return_value="NOT_CLOSE: needs-human") as decision, \
             patch("consumer.transition._close_issue", return_value=True) as close, \
             patch("consumer.closure.run_closure_check", return_value=("CLOSE", "all verified")), \
             patch("consumer.closure.checkout_pr", return_value=Path("/tmp/fake-workdir")), \
             patch("consumer.closure.cleanup"):
            outcome = closure.check_issue_closure("owner/repo", 581, "t", "b", "main")
        return outcome, close, decision

    def test_owner_not_done_one_minute_before_closer_blocks_close(self):
        outcome, close, decision = self._run(self.COMMENTS)
        close.assert_not_called()
        decision.assert_called_once()
        self.assertIn("NOT_CLOSE", outcome)
        self.assertIn("Not done", decision.call_args[0][5])

    def test_owner_comment_older_than_last_fleet_action_does_not_block(self):
        later = self.COMMENTS + [{"author": {"login": "biffo-bot"}, "authorAssociation": "NONE", "body": "fixed", "createdAt": "2031-10-03T19:00:00Z"}]
        outcome, close, _ = self._run(later)
        close.assert_called_once()

    def test_owner_comment_without_not_done_does_not_block(self):
        c = [dict(self.COMMENTS[1], body="Looks good to me.")]
        _, close, _ = self._run(c)
        close.assert_called_once()


class QuietCloserTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.closure.owner_blocks_close", return_value=None)  # no owner "Not done" comment
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.closure.unanswered_owner_scope", return_value=[])
        p.start()
        self.addCleanup(p.stop)
        patcher = patch("consumer.closure.owner_input", return_value=OwnerInput([], ""))
        patcher.start()
        self.addCleanup(patcher.stop)

    @patch("consumer.closure.env_for")
    @patch("consumer.closure.install_dependencies")
    @patch("consumer.closure.apply_label")
    @patch("consumer.transition._close_issue")
    @patch("consumer.closure.post_issue_comment")
    @patch("consumer.closure.run_closure_check")
    @patch("consumer.closure.checkout_pr")
    @patch("consumer.closure.cleanup")
    def test_close_verdict_closes_and_comments(self, mock_cleanup, mock_checkout, mock_run, mock_comment, mock_close, mock_label, mock_install, mock_env):
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run.return_value = ("CLOSE", "already implemented, 7/7 tests pass")
        mock_close.return_value = True
        mock_label.return_value = True

        outcome = closure.check_issue_closure("owner/repo", 2110, "title", "body", "main", quiet=True)

        mock_comment.assert_called_once()
        mock_close.assert_called_once_with(Item("owner/repo", 2110), "closed")
        mock_label.assert_called_once_with("owner/repo", 2110, "closed-by-fleet")
        self.assertIn("closed", outcome)
        mock_cleanup.assert_called_once_with(Path("/tmp/fake-workdir"))

    @patch("consumer.closure.env_for")
    @patch("consumer.closure.install_dependencies")
    @patch("consumer.closure.apply_label")
    @patch("consumer.transition._close_issue")
    @patch("consumer.closure.post_issue_comment")
    @patch("consumer.closure.run_closure_check")
    @patch("consumer.closure.checkout_pr")
    @patch("consumer.closure.cleanup")
    def test_not_close_is_the_ordinary_case_and_stays_completely_silent(
        self, mock_cleanup, mock_checkout, mock_run, mock_comment, mock_close, mock_label, mock_install, mock_env
    ):
        # The whole point of this function existing separately from check_issue_closure():
        # for a cold backlog issue, "still open" is the expected default, not a gap to
        # flag -- no comment, no needs-human label, nothing posted to the issue at all.
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run.return_value = ("NOT_CLOSE", "genuinely not implemented yet")

        outcome = closure.check_issue_closure("owner/repo", 2110, "title", "body", "main", quiet=True)

        mock_comment.assert_not_called()
        mock_close.assert_not_called()
        mock_label.assert_not_called()
        self.assertIn("NOT_CLOSE", outcome)
        self.assertIn("left untouched", outcome)

    @patch("consumer.closure.env_for")
    @patch("consumer.closure.install_dependencies")
    @patch("consumer.closure.run_closure_check")
    @patch("consumer.closure.checkout_pr")
    @patch("consumer.closure.cleanup")
    def test_extra_evidence_reaches_the_closure_brief(self, mock_cleanup, mock_checkout, mock_run, mock_install, mock_env):
        # LOOKS_DONE's own use case: triage.py passes its own findings through so the
        # closer's re-check is armed with them, not starting cold.
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run.return_value = ("NOT_CLOSE", "still not confirmed even with that evidence")

        closure.check_issue_closure("owner/repo", 2110, "title", "body", "main", extra_evidence="triage's own specific findings", quiet=True)

        brief_passed = mock_run.call_args[0][1]
        self.assertIn("triage's own specific findings", brief_passed)

    @patch("consumer.closure.env_for")
    @patch("consumer.closure.install_dependencies")
    @patch("consumer.closure.apply_label")
    @patch("consumer.transition._close_issue")
    @patch("consumer.closure.post_issue_comment")
    @patch("consumer.closure.run_closure_check")
    @patch("consumer.closure.checkout_pr")
    @patch("consumer.closure.cleanup")
    def test_unverified_also_stays_silent(self, mock_cleanup, mock_checkout, mock_run, mock_comment, mock_close, mock_label, mock_install, mock_env):
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run.return_value = ("UNVERIFIED", "checkout wouldn't build")

        outcome = closure.check_issue_closure("owner/repo", 2110, "title", "body", "main", quiet=True)

        mock_comment.assert_not_called()
        mock_close.assert_not_called()
        self.assertIn("UNVERIFIED", outcome)
        self.assertIn("left untouched", outcome)

    @patch("consumer.closure.env_for")
    @patch("consumer.closure.install_dependencies")
    @patch("consumer.closure.apply_label")
    @patch("consumer.transition._close_issue")
    @patch("consumer.closure.post_issue_comment")
    @patch("consumer.closure.run_closure_check")
    @patch("consumer.closure.checkout_pr")
    @patch("consumer.closure.cleanup")
    def test_no_verdict_also_stays_silent(self, mock_cleanup, mock_checkout, mock_run, mock_comment, mock_close, mock_label, mock_install, mock_env):
        fake = Fake(self)
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run.return_value = (None, "ran out of turns")

        outcome = closure.check_issue_closure("owner/repo", 2110, "title", "body", "main", quiet=True)

        mock_comment.assert_not_called()
        self.assertEqual(mock_run.call_count, 2)
        self.assertTrue(no_verdict.waited(outcome), outcome)
        self.assertEqual(fake.labels[("owner/repo", 2110)], {"waiting"})
        self.assertEqual(fake.needs_human, [])

    @patch("consumer.closure.env_for")
    @patch("consumer.closure.install_dependencies")
    @patch("consumer.closure.apply_label")
    @patch("consumer.transition._close_issue")
    @patch("consumer.closure.post_issue_comment")
    @patch("consumer.closure.run_closure_check")
    @patch("consumer.closure.checkout_pr")
    @patch("consumer.closure.cleanup")
    def test_close_call_failure_does_not_claim_closed(self, mock_cleanup, mock_checkout, mock_run, mock_comment, mock_close, mock_label, mock_install, mock_env):
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run.return_value = ("CLOSE", "all verified")
        mock_close.return_value = False

        outcome = closure.check_issue_closure("owner/repo", 2110, "title", "body", "main", quiet=True)

        mock_label.assert_not_called()
        self.assertIn("FAILED", outcome)
        self.assertNotIn(", closed", outcome)

    @patch("consumer.closure.env_for")
    @patch("consumer.closure.install_dependencies")
    @patch("consumer.closure.apply_label")
    @patch("consumer.transition._close_issue")
    @patch("consumer.closure.post_issue_comment")
    @patch("consumer.closure.run_closure_check")
    @patch("consumer.closure.checkout_pr")
    @patch("consumer.closure.cleanup")
    def test_cleanup_runs_even_if_check_raises(self, mock_cleanup, mock_checkout, mock_run, mock_comment, mock_close, mock_label, mock_install, mock_env):
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run.side_effect = RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            closure.check_issue_closure("owner/repo", 2110, "title", "body", "main", quiet=True)

        mock_cleanup.assert_called_once_with(Path("/tmp/fake-workdir"))


class FetchIssueTest(unittest.TestCase):
    @patch("consumer.closure.env_for")
    @patch("consumer.closure._run")
    def test_success_parses_json(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(0, stdout='{"title": "t", "body": "b"}')
        self.assertEqual(closure.fetch_issue("owner/repo", 5), {"title": "t", "body": "b"})

    @patch("consumer.closure.env_for")
    @patch("consumer.closure._run")
    def test_gh_failure_returns_none(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(1, stderr="not found")
        self.assertIsNone(closure.fetch_issue("owner/repo", 5))

    @patch("consumer.closure.env_for")
    @patch("consumer.closure._run")
    def test_malformed_json_returns_none(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(0, stdout="not json")
        self.assertIsNone(closure.fetch_issue("owner/repo", 5))


class CheckClosureFromMergedPrTest(unittest.TestCase):
    @patch("consumer.closure.check_issue_closure")
    @patch("consumer.closure.fetch_issue")
    def test_no_referenced_issue_skips_the_check_entirely(self, mock_fetch, mock_check):
        outcome = closure.check_closure_from_merged_pr("owner/repo", "no refs keyword here", "main")
        mock_fetch.assert_not_called()
        mock_check.assert_not_called()
        self.assertIn("not run", outcome)

    @patch("consumer.closure.post_issue_comment")
    @patch("consumer.closure.check_issue_closure")
    def test_unidentifiable_issue_runs_nothing_and_promises_nothing(self, mock_check, mock_post):
        # The comment it used to leave promised a closure sweep that no longer exists.
        outcome = closure.check_closure_from_merged_pr("o/r", "x\nRefs #1\nRefs #2", "main", "feature/x")
        mock_check.assert_not_called()
        mock_post.assert_not_called()
        self.assertIn("not run", outcome)

    @patch("consumer.closure.check_issue_closure", return_value="ok")
    @patch("consumer.closure.fetch_issue", return_value={"title": "t", "body": "b"})
    def test_branch_resolves_quoted_refs(self, mock_fetch, mock_check):
        closure.check_closure_from_merged_pr("o/r", "text\nRefs #213\nRefs #182", "main", "fleet/issue-213")
        self.assertEqual(mock_fetch.call_args[0][1], 213)

    @patch("consumer.closure.check_issue_closure")
    @patch("consumer.closure.fetch_issue")
    def test_unfetchable_issue_skips_the_check(self, mock_fetch, mock_check):
        mock_fetch.return_value = None
        outcome = closure.check_closure_from_merged_pr("owner/repo", "Refs #169", "main")
        mock_check.assert_not_called()
        self.assertIn("169", outcome)
        self.assertIn("not run", outcome)

    @patch("consumer.closure.check_issue_closure")
    @patch("consumer.closure.fetch_issue")
    def test_real_referenced_issue_runs_the_full_closure_check(self, mock_fetch, mock_check):
        mock_fetch.return_value = {"title": "the title", "body": "the body"}
        mock_check.return_value = "CLOSE: closed, labelled closed-by-fleet"

        outcome = closure.check_closure_from_merged_pr("owner/repo", "Refs #169", "main")

        mock_check.assert_called_once_with("owner/repo", 169, "the title", "the body", "main", extra_evidence="",
                                           trigger=run_item.MERGE)
        self.assertIn("169", outcome)
        self.assertIn("closed", outcome)


class UnverifiedAtMergeTest(unittest.TestCase):
    """A PR merged on an UNVERIFIED verdict at HIGH confidence hands what the prosecutor could not check to the
    issue's post-merge step (replacing the separate post-merge validation run)."""

    def comments(self, *bodies):
        data = [{"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": b} for b in bodies]
        return patch("consumer.closure.fetch_raw_comments", return_value=data)

    def setUp(self):
        for p in (patch("consumer.closure.env_for", return_value={}),
                  patch("consumer.owner_comments.fleet_bot_login", return_value="biffo-fleet[bot]")):
            p.start()
            self.addCleanup(p.stop)

    def test_the_last_verdict_unverified_names_what_was_not_checked(self):
        verdict = "Prosecutor verdict: **UNVERIFIED**\n\n### Confidence\nHIGH\ncould not run the e2e suite\n"
        with self.comments("Prosecutor verdict: **BROKEN**", verdict):
            text = closure.unverified_at_merge("o/r", 9)
        self.assertIn("UNVERIFIED", text)
        self.assertIn("could not run the e2e suite", text)

    def test_a_later_verdict_that_survives_needs_nothing(self):
        with self.comments("Prosecutor verdict: **UNVERIFIED**", "Prosecutor verdict: **SURVIVES**"):
            self.assertEqual(closure.unverified_at_merge("o/r", 9), "")

    def test_it_goes_to_the_closer_with_the_merged_pr(self):
        with patch("consumer.closure.fetch_issue", return_value={"title": "t", "body": "b"}), \
             patch("consumer.closure.check_issue_closure", return_value="CLOSE: closed") as closer:
            closure.check_closure_from_merged_pr("o/r", "Refs #5", "main", None, "what was not checked")
        self.assertEqual(closer.call_args.kwargs["extra_evidence"], "what was not checked")


if __name__ == "__main__":
    unittest.main()


class ResolvePendingRepoTest(unittest.TestCase):
    def _resolve(self, enabled, name, carrier="o/r"):
        from consumer.epic import resolve_pending_repo
        with patch("consumer.epic.load_enabled_repos", return_value=frozenset(enabled)):
            return resolve_pending_repo(carrier, name)

    def test_partial_name_unique_match(self):
        self.assertEqual(self._resolve({"o/r", "o/biffo-plugin-ideation", "o/other"}, "ideation"), "o/biffo-plugin-ideation")

    def test_ambiguous_partial_gives_none(self):
        self.assertIsNone(self._resolve({"o/r", "o/biffo-plugin-ideation", "o/biffo-ideation-x"}, "ideation"))

    def test_unknown_gives_none(self):
        self.assertIsNone(self._resolve({"o/r", "o/other"}, "ideation"))

    def test_exact_name_and_full_name(self):
        enabled = {"o/r", "o/biffo-plugin-ideation", "o/ideation-tools"}
        self.assertEqual(self._resolve(enabled, "biffo-plugin-ideation"), "o/biffo-plugin-ideation")
        self.assertEqual(self._resolve(enabled, "o/ideation-tools"), "o/ideation-tools")


class LiveInstanceGateTest(unittest.TestCase):
    BODY = "intro\n\n### Live instances\n- other/repo#5: closes\n"

    def _run(self, body, results, token="CLOSE"):
        from consumer.live_instances import InstanceResult

        def fake(b, repo):
            from consumer.live_instances import parse_live_instances
            res = []
            for i in parse_live_instances(b, repo):
                res.append(InstanceResult(i, results.get(i.ref, True), "detail"))
            return res

        with patch("consumer.closure.env_for"), patch("consumer.closure.install_dependencies"), \
             patch("consumer.closure.cleanup"), patch("consumer.closure.checkout_pr", return_value=Path("/tmp/w")), \
             patch("consumer.closure.owner_input", return_value=OwnerInput([], "")), \
             patch("consumer.closure.write_dispatch_status"), \
             patch("consumer.closure.run_closure_check", return_value=(token, "reasoning")), \
             patch("consumer.live_instances.check_live_instances", side_effect=fake), \
             patch("consumer.owner_comments.fetch_raw_comments", return_value=[]), \
             patch("consumer.epic.load_enabled_repos", return_value=frozenset({"o/r", "other/repo"})), \
             patch("consumer.transition._write_issue", return_value=True) as state, \
             patch("consumer.waiting.wait_on", return_value=True) as dep, \
             patch("consumer.closure.apply_label", return_value=True), \
             patch("consumer.transition._close_issue", return_value=True) as close, \
             patch("consumer.closure.post_issue_comment") as comment:
            outcome = closure.check_issue_closure("o/r", 78, "t", body, "main")
        return outcome, state, dep, close, comment

    def test_all_moved_closes(self):
        outcome, _s, dep, close, _c = self._run(self.BODY, {"other/repo#5": True})
        close.assert_called_once_with(Item("o/r", 78), "closed")
        dep.assert_not_called()

    def test_unmoved_closes_prediction_in_other_repo_uses_pending_path(self):
        with patch("consumer.waiting.is_met", return_value=False):
            outcome, state, dep, close, comment = self._run(self.BODY, {"other/repo#5": False})
        close.assert_not_called()
        state.assert_not_called()
        self.assertEqual((dep.call_args.args[0], dep.call_args.args[1]), (Item("o/r", 78), ["other/repo#5"]))
        dep.assert_called_once()
        self.assertIn("pending", outcome)
        self.assertIn(closure.PENDING_COMMENT_MARKER, comment.call_args.args[2])

    def test_other_prediction_unmoved_is_not_close_naming_instance(self):
        body = "### Live instances\n- o/other#9: leaves needs-human\n"
        outcome, state, dep, close, comment = self._run(body, {"o/other#9": False})
        close.assert_not_called()
        dep.assert_not_called()
        self.assertIn("NOT_CLOSE", outcome)
        self.assertIn("o/other#9", comment.call_args.args[2])

    def test_mixed_unmoved_is_not_close(self):
        body = "### Live instances\n- o/a#1: closes\n- o/b#2: deploy passes\n"
        outcome, _s, dep, close, _c = self._run(body, {"o/a#1": False, "o/b#2": False})
        close.assert_not_called()
        dep.assert_not_called()
        self.assertIn("NOT_CLOSE", outcome)

    def test_no_section_behaves_as_before(self):
        outcome, _s, dep, close, _c = self._run("plain body", {})
        close.assert_called_once_with(Item("o/r", 78), "closed")
        dep.assert_not_called()
