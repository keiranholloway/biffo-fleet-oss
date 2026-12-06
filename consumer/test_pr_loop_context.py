"""The PR loop acts on CI results it has actually seen: a first-run failure is re-run once before the builder is sent
to the builder, the builder waits for CI on the head it would change and is briefed with the failed logs."""
import json
import unittest
from unittest.mock import MagicMock, patch

from consumer import decide as D

REPO, PR, SHA = "o/r", 7, "abc123"


def _failed(name="Release Guards", attempt=1, job=5, run=9):
    return {"name": name, "detail": "d", "job_id": job, "run_id": run, "runner_lost": None, "billing": False,
            "cancelled": False, "attempt": attempt}


def _status(s):
    return MagicMock(returncode=0, stdout=json.dumps({"mergeStateStatus": s, "reviewDecision": ""}))


def _reason(details, required=("Release Guards",)):
    with patch("consumer.decide._run", return_value=_status("BLOCKED")), \
            patch("consumer.decide.behind_base", return_value=False), \
            patch("consumer.decide.failed_check_details", return_value=details), \
            patch("consumer.decide.base_branch_name", return_value="main"), \
            patch("consumer.decide.required_check_contexts", return_value=set(required)):
        return D.merge_block_reason(REPO, PR)


def setUpModule():
    patcher = patch("consumer.decide.env_for", return_value={})
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


class RerunOnceTest(unittest.TestCase):
    def test_a_first_run_failure_is_rerun_not_sent_to_the_builder(self):
        # Release Guards failed on an npm registry 404, attempt 1.
        action, reason = _reason([_failed(attempt=1)])
        self.assertEqual(action, D.ACTION_RERUN)
        self.assertIn("first run", reason)

    def test_failing_again_on_its_rerun_goes_to_the_builder(self):
        self.assertEqual(_reason([_failed(attempt=2)])[0], D.ACTION_FIX)

    def test_a_non_required_first_run_failure_is_not_rerun(self):
        self.assertNotEqual(_reason([_failed("Lint", attempt=1)], required=("Release Guards",))[0], D.ACTION_RERUN)

    def test_a_check_with_no_job_is_never_rerun(self):
        self.assertEqual(_reason([{**_failed(), "job_id": None, "attempt": None}])[0], D.ACTION_FIX)

    def test_the_rerun_reruns_the_failed_job_and_waits_on_the_head(self):
        with patch("consumer.decide.base_branch_name", return_value="main"), \
                patch("consumer.decide.required_check_contexts", return_value={"Release Guards"}), \
                patch("consumer.decide.failed_check_details", return_value=[_failed()]), \
                patch("consumer.decide.rerun_jobs", return_value=True) as rerun, \
                patch("consumer.decide.wait_for_checks", return_value="W") as wait, \
                patch("consumer.decide.needs_human") as human:
            self.assertEqual(D.rerun_lost_runners(REPO, PR, SHA, "s", "c"), "W")
        rerun.assert_called_once_with(REPO, [(9, 5)])
        self.assertEqual(wait.call_args.args[:3], (REPO, PR, SHA))
        self.assertIn("first run", wait.call_args.args[3])
        human.assert_not_called()


    def test_a_rerun_that_cannot_start_goes_to_the_builder_not_needs_human(self):
        # The re-run of Dependency Audit would not start and the PR went to needs-human.
        with patch("consumer.decide.base_branch_name", return_value="main"), \
                patch("consumer.decide.required_check_contexts", return_value={"Release Guards"}), \
                patch("consumer.decide.failed_check_details", return_value=[_failed()]), \
                patch("consumer.decide.rerun_jobs", return_value=False), \
                patch("consumer.decide.work_on", return_value="B") as work, \
                patch("consumer.decide.needs_human") as human:
            self.assertEqual(D.rerun_lost_runners(REPO, PR, SHA, "s", "c"), "B")
        self.assertEqual(work.call_args.args[:3], (REPO, PR, D.ACTION_FIX))
        human.assert_not_called()


class BuilderWaitsForCiTest(unittest.TestCase):
    def _work_on(self, suites):
        with patch("consumer.decide.current_head_sha", return_value=SHA), \
                patch("consumer.decide._api_json", return_value=suites), \
                patch("consumer.decide.wait_for_checks", return_value="W") as wait, \
                patch("consumer.decide.post_comment") as comment:
            return D.work_on(REPO, PR, D.ACTION_FIX, "BROKEN", comment="brief"), wait, comment

    def test_the_builder_waits_while_ci_on_its_head_is_running(self):
        # Three builder runs in 12 minutes, each push cancelling the CI before it.
        out, wait, comment = self._work_on({"check_suites": [{"status": "in_progress", "latest_check_runs_count": 6}]})
        self.assertEqual(out, "W")
        self.assertEqual(wait.call_args.args[:3], (REPO, PR, SHA))
        comment.assert_not_called()

    def test_the_builder_runs_once_ci_has_finished(self):
        out, wait, comment = self._work_on({"check_suites": [
            {"status": "completed", "latest_check_runs_count": 6},
            {"status": "queued", "latest_check_runs_count": 0}]})  # an empty runner-app suite is not CI
        self.assertEqual(out.action, D.ACTION_FIX)
        wait.assert_not_called()
        comment.assert_called_once()

    def test_unreadable_ci_sends_no_builder_and_is_left_for_redelivery(self):
        # Not "no CI running": the builder's push would cancel a suite that may still be running (#1165).
        from consumer import pool

        with self.assertRaises(pool.RecordUnread):
            self._work_on(None)
        pool.clear_deferred()

    def test_the_rebaser_never_waits(self):
        with patch("consumer.decide._head_with_ci_running") as running, patch("consumer.decide.post_comment"):
            self.assertEqual(D.work_on(REPO, PR, D.ACTION_REBASE, "conflict").action, D.ACTION_REBASE)
        running.assert_not_called()


class CiFailureBriefTest(unittest.TestCase):
    def test_the_brief_names_the_failed_job_its_log_command_and_its_tail(self):
        log = "RLS\tRun tests\t2031-10-10T09:12:22Z FAILED test_lms_remediation_enrolment_pg.py - 403\n"
        with patch("consumer.decide.failed_check_details", return_value=[_failed("RLS (real Postgres)")]), \
                patch("consumer.decide._run", return_value=MagicMock(returncode=0, stdout=log)):
            brief = D.ci_failure_brief(REPO, PR)
        self.assertIn("RLS (real Postgres)", brief)
        self.assertIn(f"gh run view 9 --repo {REPO} --job 5 --log-failed", brief)
        self.assertIn("FAILED test_lms_remediation_enrolment_pg.py - 403", brief)
        self.assertNotIn("Run tests\t", brief)

    def _brief_of(self, lines):
        log = "".join(f"Python\tUNKNOWN STEP\t{line}\n" for line in lines)
        with patch("consumer.decide.failed_check_details", return_value=[_failed("Python")]), \
                patch("consumer.decide._run", return_value=MagicMock(returncode=0, stdout=log)):
            return D.ci_failure_brief(REPO, PR)

    def test_an_error_pushed_out_of_the_tail_by_later_steps_is_still_in_the_brief(self):
        # biffo-platform#437: the audit's error was followed by other steps, so three builder runs saw no error,
        # reported FIXED on the warnings they found themselves, and spent the PR's budget.
        error = "##[error]pip-audit (workspace: .): pypdf@6.20.1 -- upgraded by this diff"
        brief = self._brief_of(["##[warning]pip-audit: dnspython@2.8.0 is pre-existing", error, '"name": "pypdf"']
                               + [f"upload artifact {n}" for n in range(200)] + ["Cleaning up orphan processes"])
        self.assertIn(error, brief)
        self.assertIn('"name": "pypdf"', brief)
        self.assertIn("Cleaning up orphan processes", brief)
        self.assertNotIn("upload artifact 100\n", brief)

    def test_every_error_line_survives_long_output_around_it(self):
        noise = ["x" * 1000] * 60
        brief = self._brief_of(noise + ["##[error]first"] + noise + ["##[error]second"] + noise)
        self.assertIn("##[error]first", brief)
        self.assertIn("##[error]second", brief)
        self.assertIn("\n...\n", brief)
        self.assertLess(len(brief), D.CI_BRIEF_ERROR_CHARS + D.CI_BRIEF_CHARS + 600)

    def test_an_error_the_tail_already_shows_is_not_repeated(self):
        brief = self._brief_of(["setup", "FAILED test_x", "##[error]Process completed with exit code 1."])
        self.assertEqual(brief.count("##[error]Process completed"), 1)
        self.assertNotIn("The end of the log", brief)

    def test_no_failure_is_no_brief(self):
        with patch("consumer.decide.failed_check_details", return_value=[]):
            self.assertEqual(D.ci_failure_brief(REPO, PR), "")

    def test_an_unreadable_rollup_is_no_brief_not_an_error(self):
        with patch("consumer.decide.failed_check_details", side_effect=RuntimeError("boom")):
            self.assertEqual(D.ci_failure_brief(REPO, PR), "")


if __name__ == "__main__":
    unittest.main()
