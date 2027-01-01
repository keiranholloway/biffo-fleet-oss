import os
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from consumer import run_item
from consumer._testing import no_decider
from consumer.transition import Item
from unittest.mock import MagicMock, patch
from consumer.owner_comments import OwnerInput

from consumer import dispatch, epic
from consumer.transition import Item


def completed(returncode=0, stdout="", stderr=""):
    return MagicMock(returncode=returncode, stdout=stdout, stderr=stderr)


FAKE_ENV = {**os.environ, "GH_TOKEN": "fake-token-for-tests"}

SAMPLE_PLAN = (
    f"{epic.PLAN_COMMENT_MARKER} -- reply Approved to create these milestones\n\n"
    "reasoning here\n\n"
    "### Milestone: First piece\n"
    "Do the first thing. Done when X passes.\n\n"
    "### Milestone: Second piece\n"
    "Do the second thing, depends on the first. Done when Y passes.\n\n"
    "VERDICT: PLAN"
)


class ParsePlanCommentTest(unittest.TestCase):
    def test_parses_two_milestones_in_order(self):
        milestones = epic.parse_plan_comment(SAMPLE_PLAN)
        self.assertEqual(len(milestones), 2)
        self.assertEqual(milestones[0][0], "First piece")
        self.assertIn("Do the first thing", milestones[0][1])
        self.assertEqual(milestones[1][0], "Second piece")
        self.assertIn("Do the second thing", milestones[1][1])

    def test_strips_trailing_verdict_line_from_last_milestone_body(self):
        milestones = epic.parse_plan_comment(SAMPLE_PLAN)
        self.assertNotIn("VERDICT", milestones[-1][1])

    def test_no_milestone_headers_returns_empty_list(self):
        # Fail-first target: a malformed plan comment must never silently produce a
        # milestone with an invented title.
        self.assertEqual(epic.parse_plan_comment("just some prose, no headers\n\nVERDICT: PLAN"), [])

    def test_a_milestone_with_no_body_is_dropped(self):
        text = "### Milestone: Empty one\n\n### Milestone: Real one\nsomething real here"
        milestones = epic.parse_plan_comment(text)
        titles = [t for t, _ in milestones]
        self.assertNotIn("Empty one", titles)
        self.assertIn("Real one", titles)


class PlanDependenciesTest(unittest.TestCase):
    PLAN = (
        "### Milestone: A\nfirst body\n\n"
        "### Milestone: B\nsecond body\nDepends-on: M1\n\n"
        "### Milestone: C\nthird body\nDepends-on: #1, M2, M3, M9\n\nVERDICT: PLAN"
    )

    def test_dependency_lines_parsed_and_stripped_from_body(self):
        self.assertEqual(epic.parse_plan_dependencies(self.PLAN), {2: [1], 3: [1, 2]})
        for _, body in epic.parse_plan_comment(self.PLAN):
            self.assertNotIn("Depends-on", body)

    def test_no_dependencies_gives_empty_dict(self):
        self.assertEqual(epic.parse_plan_dependencies(SAMPLE_PLAN), {})



class CreateMilestoneIssuesTest(unittest.TestCase):
    @patch("consumer.epic.env_for")
    @patch("consumer.epic._run")
    def test_creates_one_issue_per_milestone_with_part_of_prefix(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.side_effect = [
            completed(0, stdout="https://github.com/owner/repo/issues/101\n"),
            completed(0, stdout="https://github.com/owner/repo/issues/102\n"),
        ]
        created = epic.create_milestone_issues("owner/repo", 42, [("First", "body one"), ("Second", "body two")])
        self.assertEqual(created, [101, 102])
        first_call_args = mock_run.call_args_list[0][0][0]
        body_index = first_call_args.index("--body") + 1
        self.assertTrue(first_call_args[body_index].startswith("Part of #42"))

    @patch("consumer.epic.env_for")
    @patch("consumer.epic._run")
    def test_a_failed_create_is_not_counted(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.side_effect = [
            completed(0, stdout="https://github.com/owner/repo/issues/101\n"),
            completed(1, stderr="gh issue create failed"),
        ]
        created = epic.create_milestone_issues("owner/repo", 42, [("First", "body one"), ("Second", "body two")])
        self.assertEqual(created, [101])


PLAN_LABELS = {"epic", "needs-human"}


@patch("consumer.epic.epic_decision_phase", return_value=epic.PHASE_PLAN)
class ProcessPlanApprovalTest(unittest.TestCase):
    def _run(self, labels=PLAN_LABELS, plan=SAMPLE_PLAN, created=(101, 102), wait=True, epic_text=""):
        with patch("consumer.epic.current_issue_labels", return_value=labels), \
                patch("consumer.epic.find_latest_plan_comment", return_value=plan), \
                patch("consumer.epic.create_milestone_issues", return_value=list(created)) as create, \
                patch("consumer.epic.post_issue_comment") as comment, \
                patch("consumer.epic._issue_text", return_value=epic_text), \
                patch("consumer.waiting.wait_on", return_value=wait) as wait_on:
            outcome = epic.process_plan_approval("owner/repo", 42)
        return outcome, create, comment, wait_on

    def test_two_approvals_at_once_file_the_milestones_once(self, phase):
        # fleet-dashboard#107: two deferred approvals were redelivered together and each filed a full set.
        import os
        import tempfile
        import threading
        import time

        filed = threading.Event()
        phase.side_effect = lambda *a: None if filed.is_set() else epic.PHASE_PLAN

        def create(*a, **k):
            time.sleep(0.2)  # both approvals have passed the state check by now, without the lease
            return [101, 102]

        def wait_on(*a, **k):
            filed.set()
            return True

        outcomes = []
        with tempfile.TemporaryDirectory() as state, patch.dict(os.environ, {"FLEET_STATE_DIR": state}), \
                patch("consumer.epic.current_issue_labels", return_value=PLAN_LABELS), \
                patch("consumer.epic.find_latest_plan_comment", return_value=SAMPLE_PLAN), \
                patch("consumer.epic.create_milestone_issues", side_effect=create) as created, \
                patch("consumer.epic.post_issue_comment"), patch("consumer.epic._issue_text", return_value=""), \
                patch("consumer.waiting.wait_on", side_effect=wait_on):
            threads = [threading.Thread(target=lambda: outcomes.append(epic.process_plan_approval("owner/repo", 42)))
                       for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(created.call_count, 1, outcomes)
        self.assertEqual(sum("not at the plan decision" in o for o in outcomes), 1, outcomes)

    def test_an_epic_that_is_not_at_the_plan_decision_is_ignored(self, phase):
        # A repeated approval on an epic that has moved on (`waiting`) must never re-create milestones.
        outcome, create, _, wait_on = self._run(labels={"epic", "waiting"})
        create.assert_not_called()
        wait_on.assert_not_called()
        self.assertIn("not at the plan decision", outcome)

    def test_an_epic_whose_milestones_exist_is_not_at_the_plan_decision(self, phase):
        # Once milestones are recorded an "Approved" never re-plans: it re-runs the closure check (poll.py).
        phase.return_value = None
        outcome, create, _, _ = self._run()
        create.assert_not_called()
        self.assertIn("not at the plan decision", outcome)

    def test_unreadable_labels_leaves_epic_untouched(self, phase):
        outcome, create, _, _ = self._run(labels=None)
        create.assert_not_called()
        self.assertIn("could not read current labels", outcome)

    def test_no_plan_comment_found_leaves_epic_untouched(self, phase):
        outcome, create, _, wait_on = self._run(plan=None)
        create.assert_not_called()
        wait_on.assert_not_called()
        self.assertIn("no plan comment found", outcome)

    def test_unparseable_plan_never_creates_issues(self, phase):
        outcome, create, _, wait_on = self._run(plan="no milestone headers in here at all")
        create.assert_not_called()
        wait_on.assert_not_called()
        self.assertIn("no parseable milestones", outcome)

    def test_flattened_after_merge_item_is_restored_from_the_epic_body(self, phase):
        from consumer.live_done_when import VERIFIED_AFTER_MERGE, NONE, classify_issue_body
        body_block = ("Ship it.\nDone when (pre-merge): tests pass.\n"
                      "Verified after merge (fleet-owned): the poller restarts and the next event is processed.")
        epic_text = f"Epic\n### Milestone: First piece\n{body_block}\n"
        plan = (f"{epic.PLAN_COMMENT_MARKER}\n### Milestone: First piece\n"
                "Ship it. Done when tests pass. After merge, the poller restarts and processes the next event.\n"
                "### Milestone: Planner only\nDo a thing. Done when Z passes.\nVERDICT: PLAN")
        self.assertEqual(classify_issue_body(plan.split("### Milestone: Planner only")[0]).kind, NONE)
        _, create, _, _ = self._run(plan=plan, epic_text=epic_text)
        filed = create.call_args[0][2]
        self.assertEqual(classify_issue_body(filed[0][1]).kind, VERIFIED_AFTER_MERGE)
        self.assertEqual(filed[0][1], body_block)
        self.assertEqual(filed[1], ("Planner only", "Do a thing. Done when Z passes."))

    def test_real_plan_creates_milestones_and_waits_on_each(self, phase):
        outcome, create, comment, wait_on = self._run(created=[101, "org/other#5"])
        self.assertEqual(len(create.call_args[0][2]), 2)
        wait_on.assert_called_once()
        self.assertEqual(wait_on.call_args.args[0], Item("owner/repo", 42, "epic"))
        self.assertEqual(wait_on.call_args.args[1], [101, "org/other#5"])
        self.assertIn("created 2 milestone", outcome)
        self.assertIn("waiting on them", outcome)

    def test_failed_creation_of_every_milestone_leaves_the_decision_open(self, phase):
        outcome, create, comment, wait_on = self._run(created=[])
        wait_on.assert_not_called()
        self.assertIn("milestone creation failed", outcome)

    def test_approval_passes_repos_to_create(self, phase):
        outcome, create, _, _ = self._run(
            plan="### Milestone: A\nbody a\n\n### Milestone: B\nRepo: org/other\nbody b\n", created=[101, "org/other#5"])
        self.assertEqual(create.call_args[0][4], {2: "org/other"})


ENABLED = frozenset({"owner/repo", "owner/other", "org/other", "org/solo"})


class CrossRepoParsingTest(unittest.TestCase):
    PLAN = (
        "### Milestone: Here\nDo it here.\n\n"
        "### Milestone: There\nRepo: owner/other\nDo it there.\nDepends-on: M1\n\n"
        "### Milestone: Bare\nRepo: other\nDo it bare.\n\nVERDICT: PLAN"
    )

    def test_repo_line_parsed_and_stripped_from_body(self):
        self.assertEqual(epic.parse_plan_repos(self.PLAN), {2: "owner/other", 3: "other"})
        for _, body in epic.parse_plan_comment(self.PLAN):
            self.assertNotIn("Repo:", body)
        self.assertEqual(epic.parse_plan_dependencies(self.PLAN), {2: [1]})

    def test_no_repo_lines_gives_empty_dict(self):
        self.assertEqual(epic.parse_plan_repos(SAMPLE_PLAN), {})

    @patch("consumer.epic.load_enabled_repos", return_value=ENABLED)
    def test_resolve_milestone_repo(self, _):
        self.assertEqual(epic.resolve_milestone_repo("owner/repo", None), "owner/repo")
        self.assertEqual(epic.resolve_milestone_repo("owner/repo", "owner/other"), "owner/other")
        self.assertEqual(epic.resolve_milestone_repo("owner/repo", "other"), "owner/other")
        self.assertEqual(epic.resolve_milestone_repo("owner/repo", "owner/repo"), "owner/repo")
        self.assertIsNone(epic.resolve_milestone_repo("owner/repo", "evil/thing"))
        self.assertIsNone(epic.resolve_milestone_repo("owner/repo", "nope"))


class ResolveTargetReposTest(unittest.TestCase):
    @patch("consumer.epic.load_enabled_repos", return_value=ENABLED)
    def test_full_and_bare_names_resolve_to_enabled_repos(self, _):
        self.assertEqual(epic.resolve_target_repos("owner/repo", "belongs in owner/other"), ["owner/other"])
        self.assertEqual(epic.resolve_target_repos("owner/repo", "part goes to solo"), ["org/solo"])

    @patch("consumer.epic.load_enabled_repos", return_value=ENABLED)
    def test_ambiguous_bare_name_prefers_epic_owner_and_unknown_is_ignored(self, _):
        self.assertEqual(epic.resolve_target_repos("owner/repo", "fix in other"), ["owner/other"])
        self.assertEqual(epic.resolve_target_repos("x/y", "fix in other and nothing-enabled"), [])
        self.assertEqual(epic.resolve_target_repos("owner/repo", "see stranger/thing"), [])

    @patch("consumer.epic.load_enabled_repos", return_value=ENABLED)
    def test_epic_own_repo_never_listed(self, _):
        self.assertEqual(epic.resolve_target_repos("owner/repo", "owner/repo repo"), [])


class PlannerBriefTargetReposTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.epic.owner_input", return_value=OwnerInput([], ""))
        p.start()
        self.addCleanup(p.stop)

    def test_brief_lists_target_repos(self):
        brief = epic.build_planner_brief("t", "b", Path("/w"), "", ["owner/other"], "owner/repo")
        self.assertIn("- owner/other", brief)
        self.assertIn("`Repo: owner/repo`", brief)

    def test_brief_without_target_repos_is_unchanged(self):
        self.assertNotIn("Repo:", epic.build_planner_brief("t", "b", Path("/w")))

    @patch("consumer.epic.find_latest_plan_comment", return_value=None)
    @patch("consumer.epic.env_for", return_value=FAKE_ENV)
    @patch("consumer.epic.transition", return_value=True)
    @patch("consumer.epic.post_issue_comment", return_value=True)
    @patch("consumer.epic.run_planner_check", return_value=("PLAN", SAMPLE_PLAN))
    @patch("consumer.epic.install_dependencies", return_value="")
    @patch("consumer.epic.write_dispatch_status")
    @patch("consumer.epic.checkout_pr", return_value=Path("/tmp/fake-workdir"))
    @patch("consumer.epic.cleanup")
    def test_dispatch_planner_passes_repos_into_brief(self, mc, mco, mw, mi, mrun, *_):
        epic.dispatch_planner("owner/repo", 42, "t", "b", "main", target_repos=["owner/other"])
        self.assertIn("- owner/other", mrun.call_args[0][1])

    @patch("consumer.epic.load_enabled_repos", return_value=ENABLED)
    @patch("consumer.epic.find_latest_plan_comment", return_value=None)
    @patch("consumer.epic.env_for", return_value=FAKE_ENV)
    @patch("consumer.epic.transition", return_value=True)
    @patch("consumer.epic.post_issue_comment", return_value=True)
    @patch("consumer.epic.run_planner_check", return_value=("PLAN", SAMPLE_PLAN))
    @patch("consumer.epic.install_dependencies", return_value="")
    @patch("consumer.epic.write_dispatch_status")
    @patch("consumer.epic.checkout_pr", return_value=Path("/tmp/fake-workdir"))
    @patch("consumer.epic.cleanup")
    def test_amendment_redispatch_resolves_target_repos(self, mc, mco, mw, mi, mrun, *_):
        epic.dispatch_planner("owner/repo", 42, "t", "body names owner/other", "main", amendment="also solo")
        brief = mrun.call_args[0][1]
        self.assertIn("- owner/other", brief)
        self.assertIn("- org/solo", brief)


class CrossRepoCreateTest(unittest.TestCase):
    @patch("consumer.epic.load_enabled_repos", return_value=ENABLED)
    @patch("consumer.epic.env_for")
    @patch("consumer.epic._run")
    def test_milestone_filed_in_target_repo_with_its_credentials_and_qualified_parent(self, mock_run, mock_env, _):
        mock_env.side_effect = lambda repo: {"GH_TOKEN": f"tok-{repo}"}
        mock_run.side_effect = [
            completed(0, stdout="https://github.com/owner/repo/issues/101\n"),
            completed(0, stdout="https://github.com/org/other/issues/5\n"),
        ]
        created = epic.create_milestone_issues(
            "owner/repo", 42, [("A", "a"), ("B", "b")], None, {2: "org/other"}
        )
        self.assertEqual(created, [101, "org/other#5"])
        args1, args2 = mock_run.call_args_list[0][0][0], mock_run.call_args_list[1][0][0]
        self.assertEqual(args1[args1.index("--repo") + 1], "owner/repo")
        self.assertTrue(args1[args1.index("--body") + 1].startswith("Part of #42\n"))
        self.assertEqual(args2[args2.index("--repo") + 1], "org/other")
        self.assertTrue(args2[args2.index("--body") + 1].startswith("Part of owner/repo#42\n"))
        self.assertEqual(mock_run.call_args_list[1][1]["env"], {"GH_TOKEN": "tok-org/other"})

    @patch("consumer.waiting.wait_on", return_value=True)
    @patch("consumer.epic.env_for")
    @patch("consumer.epic._run")
    def test_create_records_a_wait_on_the_resolved_sibling(self, mock_run, mock_env, wait):
        mock_env.return_value = FAKE_ENV
        mock_run.side_effect = [
            completed(0, stdout="https://github.com/o/r/issues/101\n"),
            completed(0, stdout="https://github.com/o/r/issues/102\n"),
        ]
        created = epic.create_milestone_issues("o/r", 42, [("A", "a"), ("B", "b")], {2: [1]})
        self.assertEqual(created, [101, 102])
        for c in mock_run.call_args_list:
            self.assertNotIn("--label", c[0][0])
        wait.assert_called_once()
        self.assertEqual(wait.call_args.args[:2], (Item("o/r", 102), ["o/r#101"]))

    @patch("consumer.waiting.wait_on", return_value=True)
    @patch("consumer.epic.env_for")
    @patch("consumer.epic._run")
    def test_no_wait_when_the_dependency_failed_to_create(self, mock_run, mock_env, wait):
        mock_env.return_value = FAKE_ENV
        mock_run.side_effect = [completed(1), completed(0, stdout="https://github.com/o/r/issues/102\n")]
        created = epic.create_milestone_issues("o/r", 42, [("A", "a"), ("B", "b")], {2: [1]})
        self.assertEqual(created, [102])
        wait.assert_not_called()

    @patch("consumer.waiting.wait_on", return_value=True)
    @patch("consumer.epic.load_enabled_repos", return_value=ENABLED)
    @patch("consumer.epic.env_for", return_value=FAKE_ENV)
    @patch("consumer.epic._run")
    def test_cross_repo_waits_are_recorded_on_the_target_repo_issue(self, mock_run, mock_env, _, wait):
        mock_run.side_effect = [
            completed(0, stdout="https://github.com/org/other/issues/5\n"),
            completed(0, stdout="https://github.com/owner/repo/issues/101\n"),
            completed(0, stdout="https://github.com/org/other/issues/6\n"),
        ]
        created = epic.create_milestone_issues(
            "owner/repo", 42, [("A", "a"), ("B", "b"), ("C", "c")], {2: [1], 3: [1, 2]}, {1: "org/other", 3: "org/other"}
        )
        self.assertEqual(created, ["org/other#5", 101, "org/other#6"])
        waits = [(c.args[0], c.args[1]) for c in wait.call_args_list]
        self.assertEqual(waits, [(Item("owner/repo", 101), ["org/other#5"]),
                                 (Item("org/other", 6), ["org/other#5", "owner/repo#101"])])

    @patch("consumer.epic.preserve_failed_filing")
    @patch("consumer.epic.load_enabled_repos", return_value=ENABLED)
    @patch("consumer.epic.env_for", return_value=FAKE_ENV)
    @patch("consumer.epic._run")
    def test_unknown_target_repo_is_refused_not_filed(self, mock_run, mock_env, _, mock_preserve):
        created = epic.create_milestone_issues("owner/repo", 42, [("A", "a")], None, {1: "evil/repo"})
        self.assertEqual(created, [])
        mock_run.assert_not_called()
        mock_preserve.assert_called_once()

    def test_active_comment_renders_cross_repo_refs(self):
        comment = epic.format_active_comment([101, "org/other#5"])
        self.assertIn("- #101", comment)
        self.assertIn("- org/other#5", comment)


class CheckEpicCompletionTest(unittest.TestCase):
    """check_epic_completion() reads the epic's conditions from its record: no search, no comment parsing. Once every
    milestone is closed the closer checks the epic's own criteria."""

    def _run(self, record, met=(), labels={"epic", "waiting"}, closer="CLOSE: closed, labelled closed-by-fleet"):
        targets = [("owner/repo", n) if isinstance(n, int) else tuple(n.split("#")[:1]) + (int(n.split("#")[1]),)
                   for n in record]
        with patch("consumer.epic.current_issue_labels", return_value=labels), \
                patch("consumer.waiting.find_record", return_value=(1, {"targets": targets, "reason": ""}) if targets else (None, None)), \
                patch("consumer.waiting.is_met", side_effect=lambda t: t in met), \
                patch("consumer.epic.closer_inputs", return_value="inputs"), \
                patch("consumer.epic.post_issue_comment", return_value=True) as comment, \
                patch("consumer.closure.recheck_closure", return_value=closer) as closure, \
                patch("consumer.epic.transition", return_value=True) as tr:
            return epic.check_epic_completion("owner/repo", 42), comment, tr, closure

    def test_any_open_milestone_blocks_completion(self):
        outcome, comment, tr, closure = self._run([101, 102], met=[("owner/repo", 102)])
        closure.assert_not_called()
        tr.assert_not_called()
        self.assertIn("1 milestone(s) still open", outcome)

    def test_an_open_cross_repo_milestone_blocks_completion(self):
        outcome, comment, tr, closure = self._run([101, "o/other#7"], met=[("owner/repo", 101)])
        closure.assert_not_called()
        self.assertIn("still open", outcome)

    def test_no_recorded_milestones_is_never_complete_by_default(self):
        outcome, comment, tr, closure = self._run([])
        closure.assert_not_called()
        self.assertIn("no milestones recorded", outcome)

    def test_an_epic_that_is_not_waiting_is_left_alone(self):
        outcome, comment, tr, closure = self._run([101], met=[("owner/repo", 101)], labels={"epic", "needs-human"})
        closure.assert_not_called()
        self.assertIn("not waiting", outcome)

    def test_all_met_runs_the_closer_on_the_epic_and_asks_nobody(self):
        outcome, comment, tr, closure = self._run([101, "o/other#7"], met=[("owner/repo", 101), ("o/other", 7)])
        closure.assert_called_once_with("owner/repo", 42, trigger=run_item.EPIC_COMPLETION)
        comment.assert_not_called()  # no "Reply Approved" validation request
        tr.assert_not_called()       # no needs-human: the closer's own outcome routes the epic
        self.assertIn("all 2 milestone(s) closed: CLOSE: closed", outcome)

    def test_a_running_closure_check_is_not_started_twice(self):
        from consumer import lease

        with patch.object(lease, "hold") as hold:
            hold.return_value.__enter__.return_value = False
            outcome, comment, tr, closure = self._run([101], met=[("owner/repo", 101)])
        closure.assert_not_called()
        self.assertIn("already running", outcome)

    def test_unreadable_labels_leave_epic_untouched(self):
        outcome, comment, tr, closure = self._run([101], labels=None)
        closure.assert_not_called()
        self.assertIn("could not read", outcome)


class FileGapMilestoneTest(unittest.TestCase):
    def test_a_gap_becomes_a_milestone_the_epic_waits_on(self):
        with patch("consumer.epic.create_milestone_issues", return_value=[205]) as create, \
                patch("consumer.epic.find_latest_plan_comment", return_value=None), \
                patch("consumer.epic.post_issue_comment", return_value=True) as comment, \
                patch("consumer.waiting.wait_on", return_value=True) as wait_on:
            outcome = epic.file_gap_milestone("owner/repo", 42, "Epic #42 gap: X", "body", "The closer")
        create.assert_called_once_with("owner/repo", 42, [("Epic #42 gap: X", "body")])
        wait_on.assert_called_once_with(Item("owner/repo", 42, "epic"), [205], "gap milestone of owner/repo#42")
        self.assertIn("#205", comment.call_args[0][2])
        self.assertIn("waiting on it", outcome)

    def test_a_failed_filing_leaves_the_epic_untouched(self):
        with patch("consumer.epic.create_milestone_issues", return_value=[]), \
                patch("consumer.epic.find_latest_plan_comment", return_value=None), \
                patch("consumer.waiting.wait_on") as wait_on:
            outcome = epic.file_gap_milestone("owner/repo", 42, "t", "b", "The closer")
        wait_on.assert_not_called()
        self.assertIn("FAILED", outcome)


class RunPlannerCheckTest(unittest.TestCase):
    def setUp(self):
        self.workdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.workdir, True)

    def tearDown(self):
        dispatch.cleanup(self.workdir)

    @patch("consumer.epic.env_for")
    @patch("consumer.epic._run")
    def test_happy_path_returns_token_and_full_text(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV

        def fake_run(args, cwd=None, env=None, timeout=None):
            if args[1:3] == ["-m", "consumer.runner"]:
                Path(args[5]).write_text('{"result": "proposed a plan.\\nVERDICT: PLAN"}')
                return completed(0)
            return completed(0, stdout="PLAN\n")

        mock_run.side_effect = fake_run
        token, full_text = epic.run_planner_check(self.workdir, "plan this", "owner/repo")
        self.assertEqual(token, "PLAN")
        self.assertIn("proposed a plan", full_text)

    @patch("consumer.epic.env_for")
    @patch("consumer.epic._run")
    def test_output_path_is_never_inside_the_subject_workdir(self, mock_run, mock_env):
        # This agent never commits, so this specific mistake could not leave a
        # stray file in a commit the way build.py's/implement.py's/rebase.py's could --
        # but it's the same class of bug, guarded for the same reason.
        mock_env.return_value = FAKE_ENV
        seen_paths = []

        def fake_run(args, cwd=None, env=None, timeout=None):
            if args[1:3] == ["-m", "consumer.runner"]:
                path = Path(args[5])
                seen_paths.append(path)
                path.write_text('{"result": "VERDICT: PLAN"}')
                return completed(0)
            return completed(0, stdout="PLAN\n")

        mock_run.side_effect = fake_run
        epic.run_planner_check(self.workdir, "plan this", "owner/repo")

        self.assertEqual(len(seen_paths), 1)
        self.assertFalse(seen_paths[0].parent.is_relative_to(self.workdir))

    @patch("consumer.epic.env_for")
    @patch("consumer.epic._run")
    def test_no_output_returns_none_with_explanation(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(1)
        token, full_text = epic.run_planner_check(self.workdir, "plan this", "owner/repo")
        self.assertIsNone(token)
        self.assertIn("no output at all", full_text)


class DispatchPlannerTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.waiting.unacted_answer", return_value=None)
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.decision.owner_input", return_value=OwnerInput([], ""))
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.epic.owner_input", return_value=OwnerInput([], ""))
        p.start()
        self.addCleanup(p.stop)

    @patch("consumer.epic.find_latest_plan_comment")
    @patch("consumer.epic.env_for")
    @patch("consumer.epic.transition")
    @patch("consumer.transition._write_issue")
    @patch("consumer.epic.post_issue_comment")
    @patch("consumer.epic.run_planner_check")
    @patch("consumer.epic.checkout_pr")
    @patch("consumer.epic.cleanup")
    def test_plan_verdict_comments_and_asks_for_approval(
        self, mock_cleanup, mock_checkout, mock_run, mock_comment, mock_state, mock_phase, mock_env, mock_existing
    ):
        mock_existing.return_value = None
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run.return_value = ("PLAN", SAMPLE_PLAN)
        mock_comment.return_value = True
        mock_phase.return_value = True
        mock_env.return_value = FAKE_ENV

        outcome = epic.dispatch_planner("owner/repo", 42, "title", "body", "main")

        mock_comment.assert_called_once()
        mock_phase.assert_called_once_with(Item("owner/repo", 42, "epic"), "needs-human")
        mock_state.assert_not_called()
        self.assertIn("PLAN", outcome)

    @patch("consumer.decision.run_decider", return_value=None)
    @patch("consumer.epic.find_latest_plan_comment")
    @patch("consumer.epic.env_for")
    @patch("consumer.epic.transition")
    @patch("consumer.transition._write_issue")
    @patch("consumer.epic.post_issue_comment")
    @patch("consumer.epic.run_planner_check")
    @patch("consumer.epic.checkout_pr")
    @patch("consumer.epic.cleanup")
    def test_needs_decision_routes_to_needs_human_not_a_plan(
        self, mock_cleanup, mock_checkout, mock_run, mock_comment, mock_state, mock_phase, mock_env, mock_existing, _decider
    ):
        mock_existing.return_value = None
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run.return_value = ("NEEDS_DECISION", "the epic reserves a choice between A and B")
        mock_state.return_value = True
        mock_env.return_value = FAKE_ENV

        outcome = epic.dispatch_planner("owner/repo", 42, "title", "body", "main")

        mock_state.assert_not_called()
        mock_phase.assert_called_once_with(Item("owner/repo", 42, "issue"), epic.STATE_NEEDS_HUMAN)
        self.assertIn("NEEDS_DECISION", outcome)

    @patch("consumer.epic.find_latest_plan_comment")
    @patch("consumer.epic.checkout_pr")
    @patch("consumer.epic.run_planner_check")
    def test_existing_plan_comment_skips_the_planner_entirely(self, mock_run, mock_checkout, mock_existing):
        # A real decomposition already posted (e.g. interactively via
        # /biffo-feature-plan) must never be at risk of a second, later proposal silently
        # replacing it -- skip before any checkout or agent dispatch, not just before the
        # comment post, so this costs nothing when it fires.
        mock_existing.return_value = f"{epic.PLAN_COMMENT_MARKER}\n\n### Milestone: M1\nbody"

        outcome = epic.dispatch_planner("owner/repo", 42, "title", "body", "main")

        mock_checkout.assert_not_called()
        mock_run.assert_not_called()
        self.assertEqual(outcome, "SKIPPED: plan comment already exists")

    @patch("consumer.epic.find_latest_plan_comment", return_value=None)
    @patch("consumer.epic.env_for")
    @patch("consumer.epic.run_planner_check")
    @patch("consumer.epic.checkout_pr")
    @patch("consumer.epic.cleanup")
    def test_cleanup_runs_even_if_check_raises(self, mock_cleanup, mock_checkout, mock_run, mock_env, _plan):
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run.side_effect = RuntimeError("boom")
        mock_env.return_value = FAKE_ENV

        with self.assertRaises(RuntimeError):
            epic.dispatch_planner("owner/repo", 42, "title", "body", "main")

        mock_cleanup.assert_called_once_with(Path("/tmp/fake-workdir"))


@no_decider
class EpicTransitionRoutingTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.epic.owner_input", return_value=OwnerInput([], ""))
        p.start()
        self.addCleanup(p.stop)

    @patch("consumer.epic.post_issue_comment", return_value=True)
    @patch("consumer.transition.transition", return_value=True)
    @patch("consumer.epic.checkout_pr", return_value=Path("/tmp/fake-workdir"))
    @patch("consumer.epic.cleanup")
    @patch("consumer.epic.run_planner_check", return_value=("BOUNDS_EXTENSION_NEEDED", "### Bounds change\nx"))
    @patch("consumer.epic.find_latest_plan_comment", return_value=None)
    @patch("consumer.epic.env_for", return_value=FAKE_ENV)
    def test_planner_bounds_extension_goes_through_transition(self, *mocks):
        mock_transition = mocks[5]
        outcome = epic.dispatch_planner("owner/repo", 42, "title", "body", "main")
        mock_transition.assert_called_once_with(Item("owner/repo", 42, "issue"), "needs-human")
        self.assertIn("BOUNDS_EXTENSION_NEEDED", outcome)
        self.assertFalse(hasattr(epic, "set_issue_state"))


if __name__ == "__main__":
    unittest.main()


class OpenIssueDuplicationTest(unittest.TestCase):
    PLAN = (
        "### Milestone: Agent signals, founder confirms\nrestated\n\n"
        "### Milestone: Second thing\nExisting: #12\n\n"
        "### Milestone: Wire it\nnew work\nDepends-on: M2\n"
    )

    def test_existing_line_parsed_and_not_dropped(self):
        self.assertEqual(len(epic.parse_plan_comment(self.PLAN)), 3)
        self.assertEqual(epic.parse_plan_existing(self.PLAN, "o/r"), {2: ("o/r", 12)})

    @patch("consumer.waiting.wait_on", return_value=True)
    @patch("consumer.epic.env_for", return_value=FAKE_ENV)
    @patch("consumer.epic._run")
    def test_existing_milestone_is_not_filed_and_dependency_resolves(self, mock_run, _env, wait):
        mock_run.side_effect = lambda args, **k: completed(0, stdout="https://github.com/o/r/issues/300\n")
        ms = epic.parse_plan_comment("### Milestone: A\nx\n### Milestone: B\nExisting: #12\n### Milestone: C\ny\nDepends-on: M2\n")
        created = epic.create_milestone_issues(
            "o/r", 1, ms, epic.parse_plan_dependencies(
                "### Milestone: A\nx\n### Milestone: B\nExisting: #12\n### Milestone: C\ny\nDepends-on: M2\n"),
            None, {2: ("o/r", 12)})
        titles = [c[0][0][c[0][0].index("--title") + 1] for c in mock_run.call_args_list if "create" in c[0][0] and "issue" in c[0][0]]
        self.assertEqual(titles, ["A", "C"])
        self.assertEqual(wait.call_args.args[:2], (Item("o/r", 300), ["o/r#12"]))
        self.assertEqual(len(created), 2)

    @patch("consumer.epic.load_enabled_repos", return_value={"o/r"})
    @patch("consumer.epic.env_for", return_value=FAKE_ENV)
    @patch("consumer.epic._run")
    def test_epic_listing_three_open_issues_files_no_duplicates(self, mock_run, _env, _enabled):
        titles = {1: "Alpha feature", 2: "Beta feature", 3: "Gamma feature"}

        def run(args, **k):
            if args[:3] == ["gh", "issue", "view"]:
                n = int(args[3])
                return completed(0, stdout=json.dumps({"state": "OPEN", "title": titles[n], "url": f"https://github.com/o/r/issues/{n}"}))
            raise AssertionError(f"unexpected call {args}")
        mock_run.side_effect = run
        open_issues = epic.open_referenced_issues("o/r", "Cross-link: #1, #2 and #3")
        self.assertEqual(set(open_issues.values()), set(titles.values()))
        milestones = [("Alpha feature", "p"), ("beta  feature", "p"), ("Gamma Feature", "p")]
        dups = epic.duplicate_milestone_positions(milestones, open_issues)
        self.assertEqual(dups, {1: ("o/r", 1), 2: ("o/r", 2), 3: ("o/r", 3)})
        mock_run.side_effect = lambda args, **k: (_ for _ in ()).throw(AssertionError("gh issue create called"))
        created = epic.create_milestone_issues("o/r", 9, milestones, None, None, dups)
        self.assertEqual(created, [])

    def test_brief_lists_open_issues_and_forbids_restating(self):
        brief = epic.build_planner_brief("t", "b", Path("/x"), open_issues={("o/r", 5): "Five"})
        self.assertIn("o/r#5: Five", brief)
        self.assertIn("Do NOT write a new milestone", brief)
