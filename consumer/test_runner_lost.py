import json
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

from consumer import decide as D
from consumer import deploy_watch, poll
from consumer._testing import no_review_open_module

REPO, PR, SHA = "o/r", 7, "abc123"
LOST_MSG = "The self-hosted runner lost communication with the server."
# Seen on GitHub-hosted runners, before the self-hosted switch:
BILLING_MSG = ("The job was not started because recent account payments have failed or your spending limit needs "
               "to be increased. Please check the 'Billing & plans' section in your settings")


# The runner-loss workflow re-ran the previous head's runs, which share the
# PR's concurrency group, and cancelled every heavy check on the current head.
CANCEL_MSG = "Canceling since a higher priority waiting request for CI-refs/pull/1579/merge exists"
TIMEOUT_MSG = "The job running on runner i-0abc has exceeded the maximum execution time of 30 minutes."


def _lost(name="JS", attempt=1, job=11, billing=False, cancelled=False, run=9):
    return {"name": name, "detail": "d", "job_id": job, "run_id": run, "runner_lost": attempt, "billing": billing,
            "cancelled": cancelled}


def _real(name="Python"):
    return {"name": name, "detail": "d", "job_id": 5, "runner_lost": None}


def _status(s):
    return MagicMock(returncode=0, stdout=json.dumps({"mergeStateStatus": s, "reviewDecision": ""}))


def _reason(status, details, required, behind=False):
    with patch("consumer.decide._run", return_value=_status(status)), \
            patch("consumer.decide.behind_base", return_value=behind), \
            patch("consumer.decide.failed_check_details", return_value=details), \
            patch("consumer.decide.base_branch_name", return_value="main"), \
            patch("consumer.decide.required_check_contexts", return_value=set(required)):
        return D.merge_block_reason(REPO, PR)


def setUpModule():
    no_review_open_module()
    for target in ("consumer.decide.env_for", "consumer.poll.env_for"):
        patcher = patch(target, return_value={})
        patcher.start()
        unittest.addModuleCleanup(patcher.stop)
    # No owner approval trailer: its comments (a gh read, which fails here) are not the subject.
    patcher = patch("consumer.decide.collect_trailers", return_value=[])
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


class ClassifierTest(unittest.TestCase):
    def _classify(self, job, annotations):
        def api(repo, path):
            return job if path.startswith("actions/jobs/") else annotations
        with patch("consumer.decide._api_json", side_effect=api):
            return D.runner_lost(REPO, 11)

    def test_failure_annotation_is_a_loss_and_returns_the_attempt(self):
        job = {"conclusion": "failure", "run_attempt": 2, "steps": [{"name": "x"}]}
        self.assertEqual(self._classify(job, [{"annotation_level": "failure", "message": LOST_MSG}]), 2)

    def test_zero_steps_without_annotation_is_a_loss(self):
        self.assertEqual(self._classify({"conclusion": "failure", "run_attempt": 1, "steps": []}, []), 1)

    def test_checkout_workspace_failure_is_infrastructure(self):
        job = {"conclusion": "failure", "run_attempt": 1, "steps": [{"name": "Checkout", "conclusion": "failure"}]}
        for msg in ("EACCES: permission denied, unlink '/home/runner/work/x'",
                    "File was unable to be removed Error: EACCES"):
            with patch("consumer.decide._api_json", side_effect=lambda r, p, m=msg: job if p.startswith("actions/jobs/")
                       else [{"annotation_level": "failure", "message": m}]):
                self.assertEqual(D.job_failure_cause(REPO, 11), ("runner", 1))

    def test_billing_is_its_own_cause_not_a_code_failure(self):
        job = {"conclusion": "failure", "run_attempt": 2, "steps": []}
        annotations = [{"annotation_level": "failure", "message": BILLING_MSG}]
        with patch("consumer.decide._api_json", side_effect=lambda r, p: job if p.startswith("actions/jobs/") else annotations):
            self.assertEqual(D.job_failure_cause(REPO, 11), ("billing", 2))
        self.assertEqual(self._classify(job, annotations), 2)  # not a code failure: never sent to the builder

    def test_shutdown_mid_step_is_a_loss(self):
        steps = [{"conclusion": c} for c in ("success", "cancelled", "skipped")]
        job = {"conclusion": "failure", "run_attempt": 3, "steps": steps}
        self.assertEqual(self._classify(job, []), 3)

    def test_step_failure_with_later_cancelled_is_real(self):
        steps = [{"conclusion": c} for c in ("success", "failure", "cancelled")]
        self.assertIsNone(self._classify({"conclusion": "failure", "run_attempt": 1, "steps": steps}, []))

    def test_time_limit_cancelled_step_is_real(self):
        steps = [{"conclusion": c} for c in ("success", "cancelled", "skipped")]
        job = {"conclusion": "failure", "run_attempt": 1, "steps": steps}
        self.assertIsNone(self._classify(job, [{"annotation_level": "failure", "message": TIMEOUT_MSG}]))

    def test_a_warning_is_not_a_loss(self):
        job = {"conclusion": "failure", "run_attempt": 1, "steps": [{"name": "x"}]}
        self.assertIsNone(self._classify(job, [{"annotation_level": "warning", "message": "Node.js 20 is deprecated"}]))

    def test_job_id_is_the_details_url_tail(self):
        self.assertEqual(D.job_id_of("https://github.com/o/r/actions/runs/9/job/111"), 111)
        self.assertEqual(D.run_id_of("https://github.com/o/r/actions/runs/9/job/111"), 9)

    def test_a_cancelled_job_is_not_a_code_failure(self):
        for annotations in ([{"annotation_level": "failure", "message": CANCEL_MSG}], []):
            with self.subTest(annotations=bool(annotations)):
                job = {"conclusion": "cancelled", "run_attempt": 1, "steps": [{"name": "x"}]}
                with patch("consumer.decide._api_json",
                           side_effect=lambda r, p: job if p.startswith("actions/jobs/") else annotations):
                    self.assertEqual(D.job_failure_cause(REPO, 11), ("cancelled", 1))

    def test_a_job_cancelled_for_exceeding_its_time_limit_is_a_real_failure(self):
        job = {"conclusion": "cancelled", "run_attempt": 1, "steps": [{"name": "x"}]}
        self.assertIsNone(self._classify(job, [{"annotation_level": "failure", "message": TIMEOUT_MSG}]))

    def test_the_rollup_marks_a_cancelled_check(self):
        rollup = [{"name": "Python", "workflowName": "CI", "status": "COMPLETED", "conclusion": "CANCELLED",
                   "completedAt": "2031-10-09T17:07:45Z",
                   "detailsUrl": "https://github.com/o/r/actions/runs/37963856476/job/111"}]
        with patch("consumer.decide._run", return_value=MagicMock(returncode=0, stdout=json.dumps(rollup))), \
                patch("consumer.decide.job_failure_cause", return_value=("cancelled", 1)):
            [d] = D.failed_check_details(REPO, PR)
        self.assertEqual((d["runner_lost"], d["cancelled"], d["run_id"]), (1, True, 37963856476))


class MergeBlockTest(unittest.TestCase):
    def test_only_runner_lost_is_rerun(self):
        self.assertEqual(_reason("BLOCKED", [_lost()], ["JS"])[0], D.ACTION_RERUN)

    def test_infrastructure_failure_on_a_branch_behind_its_base_updates_it(self):
        # GitHub reports BLOCKED, not BEHIND, while a required check is red.
        for details in ([_lost()], [_lost(billing=True)]):
            with self.subTest(billing=details[0]["billing"]):
                self.assertEqual(_reason("BLOCKED", details, ["JS"], behind=True)[0], D.ACTION_BEHIND)

    def test_mixed_is_fix_naming_only_the_real_failure(self):
        action, reason = _reason("BLOCKED", [_lost(), _real()], ["JS", "Python"])
        self.assertEqual(action, D.ACTION_FIX)
        self.assertIn("Python", reason)
        self.assertNotIn("JS", reason)

    def test_behind_with_only_runner_lost_updates_the_branch(self):
        self.assertEqual(_reason("BEHIND", [_lost()], ["JS"])[0], D.ACTION_BEHIND)

    def test_cancelled_required_checks_are_rerun_not_sent_to_the_builder(self):
        # Every required check cancelled on the head.
        details = [_lost(n, job=j, cancelled=True) for j, n in enumerate(("JS", "Python", "RLS"), 1)]
        action, reason = _reason("BLOCKED", details, ["JS", "Python", "RLS"])
        self.assertEqual(action, D.ACTION_RERUN)
        self.assertIn("cancelled", reason)

    def test_unreadable_protection_with_only_infrastructure_failures_is_not_a_fix(self):
        with patch("consumer.decide._run", return_value=_status("BLOCKED")), \
                patch("consumer.decide.failed_check_details", return_value=[_lost(cancelled=True)]), \
                patch("consumer.decide.base_branch_name", return_value="main"), \
                patch("consumer.decide.required_check_contexts", return_value=None):
            self.assertNotEqual(D.merge_block_reason(REPO, PR)[0], D.ACTION_FIX)


class DecideRerunTest(unittest.TestCase):
    def _decide(self, lost):
        out, rerun, work, wait, gap, hold, _ = self._decide_all([lost])
        return out, rerun, work, wait, gap, hold

    def _decide_all(self, lost):
        with patch("consumer.decide.pr_diff", return_value=""), \
                patch("consumer.decide.current_head_sha", return_value=SHA), \
                patch("consumer.decide.open_high_severity_codeql_alerts", return_value=[]), \
                patch("consumer.decide.merge", return_value=False), \
                patch("consumer.decide.merge_block_reason", return_value=(D.ACTION_RERUN, "lost")), \
                patch("consumer.decide.post_comment"), \
                patch("consumer.decide.base_branch_name", return_value="main"), \
                patch("consumer.decide.required_check_contexts", return_value={"JS", "Python"}), \
                patch("consumer.decide.failed_check_details", return_value=lost), \
                patch("consumer.decide.rerun_jobs", return_value=True) as rerun, \
                patch("consumer.decide.work_on") as work, \
                patch("consumer.decide.wait_for_checks", return_value="W") as wait, \
                patch("consumer.escalate.fail_on_fault", return_value=True) as gap, \
                patch("consumer.decide.needs_human", return_value="S") as failed:
            out = D.decide(REPO, PR, "SURVIVES", SHA)
        return out, rerun, work, wait, gap, failed, failed

    def test_every_attempt_reruns_and_waits_never_needs_human(self):
        # Spot runners are reclaimed as a matter of course: a job was evicted on attempt 1
        # (i-022783e6, 11:57:30Z) and again on attempt 2 (i-006d1e38, 12:38:24Z) in one burst of 10 evictions.
        for attempt in (1, 2, 5):
            with self.subTest(attempt=attempt):
                out, rerun, work, wait, gap, hold = self._decide(_lost(attempt=attempt))
                rerun.assert_called_once_with(REPO, [(9, 11)])
                self.assertEqual(wait.call_args[0][:3], (REPO, PR, SHA))
                gap.assert_not_called()
                hold.assert_not_called()
                work.assert_not_called()

    def test_cancelled_checks_are_rerun_and_the_pr_waits(self):
        out, rerun, work, wait, gap, hold, failed = self._decide_all(
            [_lost("JS", job=1, cancelled=True), _lost("Python", job=2, cancelled=True)])
        rerun.assert_called_once_with(REPO, [(9, 1), (9, 2)])
        self.assertEqual(wait.call_args[0][:3], (REPO, PR, SHA))
        self.assertIn("cancelled", wait.call_args[0][3])
        work.assert_not_called()
        failed.assert_not_called()

    def test_a_check_cancelled_again_after_its_rerun_is_needs_human_under_that_cause(self):
        out, rerun, work, wait, gap, hold, failed = self._decide_all([_lost("JS", attempt=2, cancelled=True)])
        rerun.assert_not_called()
        work.assert_not_called()
        self.assertEqual(failed.call_args.args[3:5], ("merge", "CANCELLED_AGAIN"))
        self.assertIn("JS", failed.call_args.args[5])

    def test_billing_on_an_up_to_date_branch_goes_to_the_owner_not_a_rerun(self):
        out, rerun, work, wait, gap, hold = self._decide(_lost(billing=True))
        hold.assert_called_once()
        self.assertEqual(hold.call_args.args[3:5], ("merge", "BILLING"))
        self.assertIn("billing", hold.call_args.args[6])
        rerun.assert_not_called()
        gap.assert_not_called()
        work.assert_not_called()


class GateBesideALostLegTest(unittest.TestCase):
    """Required `unit-suite` (a gate that `needs:` the matrix) and `bounds-guard`; the matrix legs are not required.
    A reclaimed leg fails the gate with a real failed step (run 47152643477)."""

    REQUIRED = frozenset({"unit-suite", "bounds-guard"})
    LEG, GATE, OTHER = 11, 12, 13

    def _job(self, steps, started, completed, attempt=1, conclusion="failure"):
        return {"conclusion": conclusion, "run_attempt": attempt, "started_at": started, "completed_at": completed,
                "steps": [{"conclusion": c} for c in steps]}

    def _jobs(self, attempt=1):
        return {
            self.LEG: ("unit-suite (3.14)", self._job(("success", "cancelled"), "2031-12-03T16:36:50Z",
                                                      "2031-12-03T16:38:22Z", attempt)),
            self.GATE: ("unit-suite", self._job(("failure",), "2031-12-03T16:39:30Z", "2031-12-03T16:39:40Z",
                                                attempt)),
        }

    @contextmanager
    def _github(self, jobs, status="BLOCKED"):
        rollup = [{"name": name, "workflowName": "CI", "status": "COMPLETED", "conclusion": job["conclusion"].upper(),
                   "completedAt": job["completed_at"],
                   "detailsUrl": f"https://github.com/o/r/actions/runs/9/job/{job_id}"}
                  for job_id, (name, job) in jobs.items()]
        posts = []

        def run(cmd, **kwargs):
            if "POST" in cmd:
                posts.append(cmd[-1])
                return MagicMock(returncode=0)
            if "statusCheckRollup" in cmd:
                return MagicMock(returncode=0, stdout=json.dumps(rollup))
            return _status(status)

        def api(repo, path):
            return jobs[int(path.rsplit("/", 1)[1])][1] if path.startswith("actions/jobs/") else []

        with patch("consumer.decide._run", side_effect=run), patch("consumer.decide._api_json", side_effect=api), \
                patch("consumer.decide.behind_base", return_value=False), \
                patch("consumer.decide.base_branch_name", return_value="main"), \
                patch("consumer.decide.required_check_contexts", return_value=self.REQUIRED), \
                patch("consumer.decide.work_on") as work, \
                patch("consumer.decide.wait_for_checks", return_value="W"):
            yield posts, work

    def test_the_lost_leg_is_rerun_with_the_gate_on_every_attempt(self):
        for attempt in (1, 2):
            with self.subTest(attempt=attempt), self._github(self._jobs(attempt)) as (posts, work):
                self.assertEqual(D.merge_block_reason(REPO, PR)[0], D.ACTION_RERUN)
                D.rerun_lost_runners(REPO, PR, SHA, "s", "c")
                self.assertEqual(posts, ["repos/o/r/actions/runs/9/rerun-failed-jobs"])
                work.assert_not_called()

    def test_a_gate_still_failing_once_the_leg_passed_is_the_changes(self):
        jobs = self._jobs(2)
        del jobs[self.LEG]
        with self._github(jobs):
            self.assertEqual(D.merge_block_reason(REPO, PR)[0], D.ACTION_FIX)

    def test_a_required_failure_already_running_when_the_leg_was_lost_is_the_changes(self):
        jobs = self._jobs(2)
        jobs[self.OTHER] = ("bounds-guard", self._job(("failure",), "2031-12-03T16:36:50Z", "2031-12-03T16:41:00Z", 2))
        with self._github(jobs):
            action, reason = D.merge_block_reason(REPO, PR)
        self.assertEqual(action, D.ACTION_FIX)
        self.assertIn("bounds-guard", reason)
        self.assertNotIn("unit-suite", reason)

    def test_a_cancelled_or_unbilled_leg_excuses_nothing(self):
        for conclusion, message in (("cancelled", CANCEL_MSG), ("failure", BILLING_MSG)):
            jobs = self._jobs(2)
            jobs[self.LEG][1]["conclusion"] = conclusion
            with self.subTest(conclusion=conclusion), self._github(jobs), \
                    patch("consumer.decide._api_json", side_effect=lambda r, p, j=jobs, m=message:
                          j[int(p.rsplit("/", 1)[1])][1] if p.startswith("actions/jobs/")
                          else [{"annotation_level": "failure", "message": m}] if f"/{self.LEG}/" in p else []):
                self.assertEqual(D.merge_block_reason(REPO, PR)[0], D.ACTION_FIX)


class RerunJobsTest(unittest.TestCase):
    def test_one_call_per_run_reruns_every_job_in_it(self):
        # Re-running one job starts the run's next attempt, so a second job of the same run cannot be re-run on
        # its own: a run with several jobs to re-run takes one rerun-failed-jobs call.
        with patch("consumer.decide._run", return_value=MagicMock(returncode=0)) as run:
            self.assertTrue(D.rerun_jobs(REPO, [(9, 1), (9, 2), (8, 3), (None, 4)]))
        paths = [c.args[0][-1] for c in run.call_args_list]
        self.assertEqual(paths, ["repos/o/r/actions/runs/9/rerun-failed-jobs", "repos/o/r/actions/jobs/3/rerun",
                                 "repos/o/r/actions/jobs/4/rerun"])

    def test_any_failed_call_is_a_failure(self):
        with patch("consumer.decide._run", side_effect=[MagicMock(returncode=0), MagicMock(returncode=1)]):
            self.assertFalse(D.rerun_jobs(REPO, [(9, 1), (9, 2), (8, 3)]))


class DeployWatchTest(unittest.TestCase):
    def test_all_jobs_lost_are_rerun_with_no_closer(self):
        jobs = {"jobs": [{"id": 1, "conclusion": "failure"}, {"id": 2, "conclusion": "success"}]}
        with patch("consumer.decide._api_json", return_value=jobs), \
                patch("consumer.decide.job_failure_cause", return_value=("runner", 1)), \
                patch("consumer.decide.rerun_jobs", return_value=True) as rerun, \
                patch("consumer.deploy_watch.checkout_pr", return_value=Path("/w")) as checkout, \
                patch("consumer.deploy_watch.file_deploy_failure_issue") as filed, \
                patch("consumer.deploy_watch.already_has_open_deploy_failure_issue", return_value=False):
            out = deploy_watch.watch_deploy_failure(REPO, "Deploy", 9, "http://run", "main", "main")
        rerun.assert_called_once_with(REPO, [(9, 1)])
        checkout.assert_not_called()
        filed.assert_not_called()
        self.assertIn("re-ran", out)

    def test_a_later_attempt_is_rerun_too(self):
        jobs = {"jobs": [{"id": 1, "conclusion": "failure"}]}
        with patch("consumer.decide._api_json", return_value=jobs), \
                patch("consumer.decide.job_failure_cause", return_value=("runner", 3)), \
                patch("consumer.decide.rerun_jobs", return_value=True) as rerun, \
                patch("consumer.deploy_watch.file_deploy_failure_issue") as filed:
            out = deploy_watch.watch_deploy_failure(REPO, "Deploy", 9, "http://run", "main", "main")
        rerun.assert_called_once_with(REPO, [(9, 1)])
        filed.assert_not_called()
        self.assertIn("re-ran", out)

    def test_billing_is_not_rerun(self):
        jobs = {"jobs": [{"id": 1, "conclusion": "failure"}]}
        with patch("consumer.decide._api_json", return_value=jobs), \
                patch("consumer.decide.job_failure_cause", return_value=("billing", 1)), \
                patch("consumer.decide.rerun_jobs") as rerun, \
                patch("consumer.deploy_watch.already_has_open_deploy_failure_issue", return_value=True):
            out = deploy_watch.watch_deploy_failure(REPO, "Deploy", 9, "http://run", "main", "main")
        rerun.assert_not_called()
        self.assertIn("already exists", out)


if __name__ == "__main__":
    unittest.main()
