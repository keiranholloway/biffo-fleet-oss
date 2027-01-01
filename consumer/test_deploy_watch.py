import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from consumer import deploy_watch
from consumer.test_no_verdict import Fake
from consumer import no_verdict
from consumer.owner_comments import OwnerInput

SAMPLE = (
    "Looked at the run.\n\n"
    "### Diagnosis: Terraform apply fails on missing var\n"
    "Root cause: var.region unset.\nFix: set it.\n\n"
)


def completed(returncode=0, stdout="", stderr=""):
    return MagicMock(returncode=returncode, stdout=stdout, stderr=stderr)


class ParseTest(unittest.TestCase):
    def test_parses(self):
        title, body = deploy_watch.parse_diagnosis_block(SAMPLE)
        self.assertEqual(title, "Terraform apply fails on missing var")
        self.assertIn("var.region", body)

    def test_none_when_absent(self):
        self.assertIsNone(deploy_watch.parse_diagnosis_block("nothing here"))

    def test_none_when_no_body(self):
        self.assertIsNone(deploy_watch.parse_diagnosis_block("### Diagnosis: title only\n"))

    def test_none_when_no_title(self):
        self.assertIsNone(deploy_watch.parse_diagnosis_block("### Diagnosis:\nbody"))

    def test_strips_verdict_line(self):
        _, body = deploy_watch.parse_diagnosis_block(SAMPLE + "VERDICT: UNVERIFIED")
        self.assertNotIn("VERDICT", body)

    def test_first_block_only(self):
        t, b = deploy_watch.parse_diagnosis_block("### Diagnosis: A\nbody a\n### Diagnosis: B\nbody b")
        self.assertEqual((t, b), ("A", "body a"))


class WorkflowNameTest(unittest.TestCase):
    def test_match(self):
        self.assertTrue(deploy_watch.is_deploy_workflow("Deploy to Prod"))
        self.assertTrue(deploy_watch.is_deploy_workflow("auto-DEPLOY"))

    def test_no_match(self):
        self.assertFalse(deploy_watch.is_deploy_workflow("CI"))


@patch("consumer.deploy_watch.env_for", return_value={})
class DedupTest(unittest.TestCase):
    def test_open_issue_exists(self, _env):
        with patch("consumer.deploy_watch._run", return_value=completed(stdout="12\n")) as run:
            self.assertTrue(deploy_watch.already_has_open_deploy_failure_issue("o/r"))
        args = run.call_args[0][0]
        self.assertIn("deploy-failure", args)
        self.assertIn("open", args)

    def test_none_open(self, _env):
        with patch("consumer.deploy_watch._run", return_value=completed(stdout="")):
            self.assertFalse(deploy_watch.already_has_open_deploy_failure_issue("o/r"))

    def test_lookup_failure_is_redelivered_not_skipped(self, _env):
        # A failed lookup is neither "one is open" (the failure would be acked and lost) nor "none is open" (a
        # duplicate would be filed): the event is left for redelivery (#1165).
        from consumer import pool

        with patch("consumer.deploy_watch._run", return_value=completed(returncode=1)):
            with self.assertRaises(pool.RecordUnread):
                deploy_watch.already_has_open_deploy_failure_issue("o/r")
        pool.clear_deferred()


class BriefTest(unittest.TestCase):
    def test_brief(self):
        b = deploy_watch.build_deploy_failure_brief("o/r", "Deploy", 99, "http://run", "main", Path("/w"))
        for s in ("o/r", "Deploy", "99", "http://run", "main", "/w", "gh run view 99", "--log-failed",
                  "gh api", "### Diagnosis: <short title>"):
            self.assertIn(s, b)


@patch("consumer.deploy_watch.env_for", return_value={})
class FilingTest(unittest.TestCase):
    def test_files(self, _env):
        with patch("consumer.deploy_watch._run", return_value=completed(stdout="https://github.com/o/r/issues/5\n")) as run:
            n = deploy_watch.file_deploy_failure_issue("o/r", "T", "B", "http://run")
        self.assertEqual(n, 5)
        args = run.call_args[0][0]
        self.assertEqual(args[args.index("--label") + 1], "deploy-failure")
        self.assertTrue(args[args.index("--body") + 1].startswith("Deploy failure diagnosed from workflow run http://run"))

    def test_failure_returns_none(self, _env):
        with patch("consumer.deploy_watch._run", return_value=completed(returncode=1)):
            self.assertIsNone(deploy_watch.file_deploy_failure_issue("o/r", "T", "B", "u"))


class RunDiagnosisTest(unittest.TestCase):
    def test_returns_text(self):
        with patch("consumer.deploy_watch.agent_env_for", return_value={}), \
             patch("consumer.deploy_watch._run", return_value=completed()) as run, \
             patch("consumer.deploy_watch.read_result_text", return_value="txt"), \
             patch("consumer.deploy_watch.agent_output_path") as aop, \
             patch("consumer.deploy_watch.cleanup"):
            aop.return_value = MagicMock()
            self.assertEqual(deploy_watch.run_deploy_diagnosis(Path("/w"), "brief", "o/r"), "txt")
        self.assertEqual(run.call_args[0][0][1:5], ["-m", "consumer.runner", "closer", "brief"])

    def test_no_output(self):
        with patch("consumer.deploy_watch.agent_env_for", return_value={}), \
             patch("consumer.deploy_watch._run", return_value=completed(returncode=1)), \
             patch("consumer.deploy_watch.agent_output_path"), \
             patch("consumer.deploy_watch.cleanup"):
            self.assertIsNone(deploy_watch.run_deploy_diagnosis(Path("/w"), "brief", "o/r"))


class WatchPipelineTest(unittest.TestCase):
    def setUp(self):
        self.p = {
            "dedup": patch("consumer.deploy_watch.already_has_open_deploy_failure_issue", return_value=False),
            "checkout": patch("consumer.deploy_watch.checkout_pr", return_value=Path("/w")),
            "cleanup": patch("consumer.deploy_watch.cleanup"),
            "diag": patch("consumer.deploy_watch.run_deploy_diagnosis", return_value=SAMPLE),
            "file": patch("consumer.deploy_watch.file_deploy_failure_issue", return_value=7),
            "rerun": patch("consumer.deploy_watch.rerun_lost_deploy_jobs", return_value=False),
        }
        self.m = {k: v.start() for k, v in self.p.items()}
        self.addCleanup(patch.stopall)

    def call(self, workflow="Deploy", branch="main"):
        return deploy_watch.watch_deploy_failure("o/r", workflow, 1, "http://run", branch, "main")

    def test_happy_path(self):
        out = self.call()
        self.assertIn("#7", out)
        self.m["checkout"].assert_called_once_with("o/r", "main")
        self.m["file"].assert_called_once()
        self.assertEqual(self.m["file"].call_args[0][3], "http://run")
        self.m["cleanup"].assert_called_once()

    def test_non_deploy_workflow(self):
        self.assertIn("not a deploy", self.call(workflow="CI"))
        self.m["dedup"].assert_not_called()
        self.m["checkout"].assert_not_called()

    def test_untracked_branch(self):
        self.assertIn("not tracked", self.call(branch="feature/x"))
        self.m["checkout"].assert_not_called()

    def test_dedup_before_checkout(self):
        self.m["dedup"].return_value = True
        self.assertIn("skipped", self.call())
        self.m["checkout"].assert_not_called()
        self.m["file"].assert_not_called()

    def test_no_output(self):
        self.m["diag"].return_value = None
        fake = Fake(self)
        self.assertTrue(no_verdict.waited(self.call()))
        self.assertEqual(self.m["diag"].call_count, 2)
        self.assertEqual(len(fake.gaps), 1)
        self.m["file"].assert_not_called()
        self.m["cleanup"].assert_called_once()

    def test_unparseable(self):
        self.m["diag"].return_value = "no block"
        fake = Fake(self)
        self.assertTrue(no_verdict.waited(self.call()))
        self.assertEqual(self.m["diag"].call_count, 2)
        self.assertEqual(len(fake.gaps), 1)
        self.m["file"].assert_not_called()

    def test_filing_failure(self):
        self.m["file"].return_value = None
        self.assertIn("failed", self.call())


def never_checked(cls):
    """Every issue reads as not checked before, so each green run reaches the closer (test_later_green.py covers the
    record of the last check)."""
    cls = patch("consumer.later_green.owner_input", new=lambda item: OwnerInput([], ""))(cls)
    return patch("consumer.later_green._fixes", new=lambda item: None)(cls)


@never_checked
class ClearOnSuccessTest(unittest.TestCase):
    ISSUE = {"number": 9, "title": "t", "body": "Deploy failure diagnosed from workflow run u.\n\nWorkflow: Deploy\nBranch: main\n\nTransient 500."}

    def call(self, workflow="Deploy", branch="main"):
        with patch("consumer.deploy_watch.open_deploy_failure_issues", return_value=[self.ISSUE]), \
             patch("consumer.closure.check_issue_closure", return_value="closed") as chk:
            out = deploy_watch.clear_deploy_failures_on_success("o/r", workflow, 5, "http://ok", branch, "main")
        return out, chk

    def test_same_workflow_and_branch_runs_closure_with_evidence(self):
        out, chk = self.call()
        chk.assert_called_once()
        self.assertEqual(chk.call_args[0][1], 9)
        self.assertIn("http://ok", chk.call_args[1]["extra_evidence"])
        self.assertIn("#9: closed", out)

    def test_legacy_issue_without_fields_is_rechecked(self):
        legacy = dict(self.ISSUE, body="Deploy failure diagnosed from workflow run u.\n\nTransient 500.")
        with patch("consumer.deploy_watch.open_deploy_failure_issues", return_value=[legacy]), \
             patch("consumer.closure.check_issue_closure", return_value="closed") as chk:
            deploy_watch.clear_deploy_failures_on_success("o/r", "Deploy", 5, "http://ok", "main", "main")
        chk.assert_called_once()

    def test_different_workflow_left_alone(self):
        _, chk = self.call(workflow="Deploy docs")
        chk.assert_not_called()

    def test_different_branch_left_alone(self):
        _, chk = self.call(branch="dev")
        chk.assert_not_called()


@never_checked
class ClearOnSuccessUnreadTest(unittest.TestCase):
    """The first issue whose closure check cannot read its record defers the delivery and ends the loop (#1202).
    The delivery is redelivered, and every redelivery re-runs the closer on each issue it reached: one that skipped
    the unreadable issue and went on would re-run (and re-comment on) all the healthy ones every time."""

    def issues(self, workflow):
        body = f"Workflow: {workflow}\nBranch: main\n\nx"
        return [{"number": n, "title": "t", "body": body} for n in (3, 4, 5, 6)]

    def run_deliveries(self, finder, clear, workflow, bad, deliveries=3):
        from consumer import pool
        calls = []

        def closer(repo, number, *args, **kwargs):
            calls.append(number)
            if number == bad:
                pool.defer(f"{repo}#{number}: its closer verdict could not be read", pool.RecordUnread)
            return "closed"

        with patch.object(deploy_watch, finder, return_value=self.issues(workflow)), \
             patch("consumer.closure.check_issue_closure", side_effect=closer):
            for _ in range(deliveries):
                with self.assertRaises(pool.RecordUnread):
                    clear("o/r", workflow, 5, "http://ok", "main", "main")
                pool.clear_deferred()
        return calls

    def test_issues_after_the_unreadable_one_are_never_checked(self):
        for finder, clear, workflow in (
                ("open_deploy_failure_issues", deploy_watch.clear_deploy_failures_on_success, "Deploy"),
                ("open_ci_failure_issues", deploy_watch.clear_ci_failures_on_success, "CI")):
            self.assertEqual(self.run_deliveries(finder, clear, workflow, bad=3), [3, 3, 3], finder)

    def test_a_redelivery_repeats_only_the_issues_ahead_of_the_unreadable_one(self):
        for finder, clear, workflow in (
                ("open_deploy_failure_issues", deploy_watch.clear_deploy_failures_on_success, "Deploy"),
                ("open_ci_failure_issues", deploy_watch.clear_ci_failures_on_success, "CI")):
            self.assertEqual(self.run_deliveries(finder, clear, workflow, bad=4), [3, 4, 3, 4, 3, 4], finder)


@never_checked
class CiWatchTest(unittest.TestCase):
    OPEN = {"number": 9, "title": "t", "body": "Deploy failure diagnosed from workflow run u.\n\nWorkflow: CI\nBranch: dev\n\nx"}

    def setUp(self):
        self.issues = []
        self.p = {
            "rerun": patch("consumer.deploy_watch.rerun_infra_ci_failure", return_value=False),
            "open": patch("consumer.deploy_watch.open_deploy_failure_issues", side_effect=lambda r: list(self.issues)),
            "lookup": patch("consumer.deploy_watch.already_has_open_deploy_failure_issue_lookup_failed", return_value=False),
            "checkout": patch("consumer.deploy_watch.checkout_pr", return_value=Path("/w")),
            "cleanup": patch("consumer.deploy_watch.cleanup"),
            "status": patch("consumer.deploy_watch.write_dispatch_status"),
            "diag": patch("consumer.deploy_watch.run_deploy_diagnosis", return_value=SAMPLE),
            "file": patch("consumer.deploy_watch.file_deploy_failure_issue", return_value=7),
        }
        self.m = {k: v.start() for k, v in self.p.items()}
        self.addCleanup(patch.stopall)

    def fail(self, branch="dev"):
        return deploy_watch.watch_ci_failure("o/r", "CI", 1, "http://run", branch, "dev")

    def test_failure_files_then_open_blocks_then_success_closes(self):
        self.assertIn("#7", self.fail())
        self.m["file"].assert_called_once()
        self.assertEqual(self.m["file"].call_args[0][4:], ("CI", "dev"))
        self.issues = [self.OPEN]
        self.assertIn("skipped", self.fail())
        self.m["file"].assert_called_once()
        with patch("consumer.closure.check_issue_closure", return_value="closed") as chk:
            out = deploy_watch.clear_ci_failures_on_success("o/r", "CI", 2, "http://ok", "dev", "dev")
        chk.assert_called_once()
        self.assertEqual(chk.call_args[0][1], 9)
        self.assertIn("#9: closed", out)

    def test_non_default_branch_files_nothing(self):
        self.assertIn("not the default branch", self.fail(branch="feature/x"))
        self.m["checkout"].assert_not_called()
        self.m["file"].assert_not_called()
        with patch("consumer.closure.check_issue_closure") as chk:
            deploy_watch.clear_ci_failures_on_success("o/r", "CI", 2, "u", "feature/x", "dev")
        chk.assert_not_called()

    def test_infra_failure_is_rerun_not_filed(self):
        self.m["rerun"].return_value = True
        self.assertIn("re-ran", self.fail())
        self.m["file"].assert_not_called()
        self.m["checkout"].assert_not_called()

    def test_deploy_issue_does_not_count_for_ci(self):
        self.issues = [dict(self.OPEN, body="Workflow: Deploy\nBranch: dev")]
        self.assertIn("#7", self.fail())


# A reclaimed matrix leg: the running step is `cancelled` and no step is `failure`.
LOST_LEG = {"conclusion": "failure", "run_attempt": 1,
            "steps": [{"name": "Checkout", "conclusion": "success"}, {"name": "Suite", "conclusion": "cancelled"}]}
FAILED_GATE = {"conclusion": "failure", "run_attempt": 1,
               "steps": [{"name": "Every matrix job must have succeeded", "conclusion": "failure"}]}


class CiInfraRerunTest(unittest.TestCase):
    """A reclaimed matrix leg also fails the gate job that needs it, which has a real failed step."""

    def watch(self, jobs, attempt=1):
        def api(repo, path):
            if path == "actions/runs/5":
                return {"run_attempt": attempt}
            if path == "actions/runs/5/jobs":
                return {"jobs": [{"id": i, "conclusion": j["conclusion"]} for i, j in jobs.items()]}
            if path.startswith("actions/jobs/"):
                return jobs[int(path.rsplit("/", 1)[1])]
            return []  # no annotations

        with patch("consumer.decide._api_json", side_effect=api), \
             patch("consumer.decide.rerun_jobs", return_value=True) as rerun, \
             patch("consumer.deploy_watch._workspace_failure", return_value=False), \
             patch("consumer.deploy_watch.open_ci_failure_issues", return_value=[]), \
             patch("consumer.deploy_watch.already_has_open_deploy_failure_issue_lookup_failed", return_value=False), \
             patch("consumer.deploy_watch.checkout_pr", return_value=Path("/w")) as checkout, \
             patch("consumer.deploy_watch.cleanup"), \
             patch("consumer.deploy_watch.write_dispatch_status"), \
             patch("consumer.deploy_watch.run_deploy_diagnosis", return_value=SAMPLE) as diagnose, \
             patch("consumer.deploy_watch.file_deploy_failure_issue", return_value=7):
            out = deploy_watch.watch_ci_failure("o/r", "CI", 5, "http://run", "dev", "dev")
        return out, rerun, checkout, diagnose

    def test_lost_matrix_leg_with_failed_gate_is_rerun_once_not_diagnosed(self):
        out, rerun, checkout, diagnose = self.watch({11: LOST_LEG, 12: FAILED_GATE})
        self.assertIn("re-ran", out)
        rerun.assert_called_once_with("o/r", [(5, 11), (5, 12)])
        checkout.assert_not_called()
        diagnose.assert_not_called()

    def test_second_attempt_is_diagnosed(self):
        out, rerun, _, diagnose = self.watch({11: LOST_LEG, 12: FAILED_GATE}, attempt=2)
        self.assertIn("#7", out)
        rerun.assert_not_called()
        diagnose.assert_called_once()

    def test_real_failures_with_no_lost_runner_are_diagnosed(self):
        _, rerun, _, diagnose = self.watch({12: FAILED_GATE})
        rerun.assert_not_called()
        diagnose.assert_called_once()


class DeployRerunStillNeedsEveryJobLostTest(unittest.TestCase):
    """The deploy path has no attempt limit, so a real failure beside a lost job must not be re-run."""

    def test_mixed_failures_are_not_rerun(self):
        jobs = {"jobs": [{"id": 11, "conclusion": "failure"}, {"id": 12, "conclusion": "failure"}]}
        with patch("consumer.decide._api_json", return_value=jobs), \
             patch("consumer.decide.job_failure_cause", side_effect=lambda r, j, unread: ("runner", 1) if j == 11 else None), \
             patch("consumer.decide.rerun_jobs") as rerun:
            self.assertFalse(deploy_watch.rerun_lost_deploy_jobs("o/r", 5))
        rerun.assert_not_called()


if __name__ == "__main__":
    unittest.main()
