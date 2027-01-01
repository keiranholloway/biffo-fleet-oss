"""The CodeQL merge gate sees every open alert a PR introduces, or the PR does not merge: a failed or unauthorised
read, a second page of alerts and a head that is not analysed yet are never "clean"."""

import contextlib
import io
import json
import os
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

from consumer import app_spec, gh_app, reads, retry, waiting
from consumer._testing import no_review_open_module
from consumer.decide import (
    ACTION_FIX,
    ACTION_WAIT,
    NOT_ANALYSED,
    decide,
    open_high_severity_codeql_alerts,
)
from consumer.reads import COULD_NOT_READ
from consumer.transition import Item

REPO, PR = "owner/repo", 12
HEAD, MERGE_SHA, BASE = "a" * 40, "b" * 40, "c" * 40
ITEM = Item(REPO, PR, "pr")
WORKFLOW = ".github/workflows/codeql.yml"

NOT_ENABLED = "gh: Code scanning is not enabled for this repository. Please enable code scanning. (HTTP 403)"
NEEDS_GHAS = "gh: Advanced Security must be enabled for this repository to use code scanning. (HTTP 403)"
NEEDS_CODE_SECURITY = "gh: Code Security must be enabled for this repository to use code scanning. (HTTP 403)"
NO_ANALYSIS = "gh: no analysis found (HTTP 404)"
NO_PERMISSION = "gh: Resource not accessible by integration (HTTP 403)"
FAILURES = (
    NO_PERMISSION,  # a rate limit is no failed read: it pauses the fleet (test_github_rate_limit.py)
    "gh: Resource protected by organization SAML enforcement. (HTTP 403)",
    "gh: Not Found (HTTP 404)",
    "gh: Server Error (HTTP 502)",
    "",
)


def _proc(rc=0, out="", err=""):
    return MagicMock(returncode=rc, stdout=out, stderr=err)


def _lines(rows):
    return "".join(json.dumps(r) + "\n" for r in rows)


def _alert(severity, number=1):
    return {"number": number, "rule": {"security_severity_level": severity, "id": f"r{number}"}}


def _analysis(sha=HEAD, ref=f"refs/pull/{PR}/head"):
    return {"commit_sha": sha, "ref": ref, "analysis_key": f"{WORKFLOW}:analyze"}


def _run_row(status="completed", conclusion="success", number=1, path=WORKFLOW):
    return {"path": path, "event": "pull_request", "status": status, "conclusion": conclusion, "run_number": number}


def setUpModule():
    no_review_open_module()


class FakeGitHub:
    """`gh api` as GitHub answers it. An answer is a list of rows, or the stderr of a failed call. Without
    --paginate a listing gives only its first page of `per_page` (default 30), as GitHub does."""

    def __init__(self):
        self.pr_analyses = [_analysis()]
        self.repo_analyses = [_analysis(sha=BASE, ref="refs/heads/dev")]
        self.alerts = []
        self.runs = [_run_row()]
        self.parents = {MERGE_SHA: [BASE, HEAD]}
        self.calls = []

    def __call__(self, args, env=None):
        assert args[:2] == ["gh", "api"], args
        self.calls.append(args)
        path = next(a for a in args if a.startswith("repos/"))
        if "/code-scanning/alerts" in path:
            answer = self.alerts
        elif "/code-scanning/analyses?pr=" in path:
            answer = self.pr_analyses
        elif "/code-scanning/analyses" in path:
            answer = self.repo_analyses
        elif "/actions/runs?head_sha=" in path:
            answer = self.runs
        else:
            answer = self.parents.get(path.rsplit("/", 1)[-1], "gh: No commit found (HTTP 422)")
            if isinstance(answer, list):
                answer = [{"sha": s} for s in answer]
        if isinstance(answer, str):
            return _proc(1, err=answer)
        if "--paginate" not in args:
            size = int(path.split("per_page=")[1].split("&")[0]) if "per_page=" in path else 30
            answer = answer[:size]
        return _proc(0, _lines(answer))


class _Case(unittest.TestCase):
    def setUp(self):
        self.gh = FakeGitHub()
        self.patched("consumer.decide._run", side_effect=self.gh)
        self.patched("consumer.decide.env_for", return_value={})
        self.patched("consumer.reads.sleep")

    def patched(self, target, **kw):
        p = patch(target, **kw)
        mock = p.start()
        self.addCleanup(p.stop)
        return mock

    def gate(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return open_high_severity_codeql_alerts(REPO, PR, HEAD)


class GateReadTest(_Case):
    def test_only_githubs_not_configured_answers_mean_no_alerts(self):
        for err in (NOT_ENABLED, NEEDS_GHAS, NEEDS_CODE_SECURITY):
            with self.subTest(err):
                self.gh.pr_analyses = self.gh.repo_analyses = self.gh.alerts = err
                self.assertEqual(self.gate(), [])
        with self.subTest(NO_ANALYSIS):
            self.gh.pr_analyses = self.gh.repo_analyses = self.gh.alerts = NO_ANALYSIS
            self.assertEqual(self.gate(), [])

    def test_every_other_failed_read_is_could_not_read(self):
        for read in ("pr_analyses", "alerts", "runs", "repo_analyses", "parents"):
            for err in FAILURES:
                with self.subTest(read=read, err=err):
                    self.gh = gh = FakeGitHub()
                    self.patched("consumer.decide._run", side_effect=gh)
                    if read == "repo_analyses":
                        gh.pr_analyses = []
                    if read == "parents":
                        gh.pr_analyses = [_analysis(MERGE_SHA, f"refs/pull/{PR}/merge")]
                        gh.parents = {MERGE_SHA: err}
                    else:
                        setattr(gh, read, err)
                    self.assertIs(self.gate(), COULD_NOT_READ)

    def test_a_failed_read_is_tried_a_bounded_number_of_times(self):
        self.gh.pr_analyses = NO_PERMISSION
        self.assertIs(self.gate(), COULD_NOT_READ)
        self.assertEqual(len(self.gh.calls), reads.TRIES)

    def test_unparseable_output_and_no_token_are_could_not_read(self):
        self.patched("consumer.decide._run", return_value=_proc(0, "not json"))
        self.assertIs(self.gate(), COULD_NOT_READ)
        self.patched("consumer.decide.env_for", side_effect=RuntimeError("no token"))
        self.assertIs(self.gate(), COULD_NOT_READ)

    def test_every_page_of_alerts_is_read(self):
        self.gh.alerts = [_alert("medium", n) for n in range(150)] + [_alert("critical", 999)]
        self.assertEqual([a["number"] for a in self.gate()], [999])

    def test_only_blocking_severities_are_returned(self):
        self.gh.alerts = [_alert("high", 1), _alert("medium", 2), _alert("critical", 3), {"rule": None}]
        self.assertEqual([a["number"] for a in self.gate()], [1, 3])

    def test_a_head_with_no_analysis_on_a_repo_that_runs_codeql_is_not_analysed(self):
        for name, analyses in (("none for the PR", []), ("404 for the PR", NO_ANALYSIS),
                               ("only an earlier head", [_analysis(sha=BASE)])):
            with self.subTest(name):
                self.gh.pr_analyses = analyses
                self.assertIs(self.gate(), NOT_ANALYSED)

    def test_a_repo_that_does_not_run_codeql_still_has_its_alerts_read(self):
        self.gh.pr_analyses, self.gh.repo_analyses, self.gh.alerts = [], [], [_alert("high")]
        self.assertEqual(len(self.gate()), 1)

    def test_an_analysis_of_the_prs_merge_commit_is_the_heads(self):
        self.gh.pr_analyses = [_analysis(MERGE_SHA, f"refs/pull/{PR}/merge")]
        self.assertEqual(self.gate(), [])
        self.gh.parents = {MERGE_SHA: [BASE, "d" * 40]}  # the merge commit of an earlier head
        self.assertIs(self.gate(), NOT_ANALYSED)

    def test_a_workflow_still_running_or_failed_has_not_analysed_the_head(self):
        for run in (_run_row("in_progress", None), _run_row(conclusion="failure"), _run_row(conclusion="cancelled")):
            with self.subTest(run=run):
                self.gh.runs = [run]
                self.assertIs(self.gate(), NOT_ANALYSED)
        self.gh.runs = [_run_row(conclusion="cancelled", number=1), _run_row(number=2),
                        _run_row("in_progress", None, path=".github/workflows/ci.yml")]
        self.assertEqual(self.gate(), [])


class _MergeCase(_Case):
    """A PR run through decide() with its record and state kept here."""

    def setUp(self):
        super().setUp()
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.patched("os.environ", new={**os.environ, "FLEET_STATE_DIR": d.name})
        retry.reset()
        self.addCleanup(retry.reset)
        self.record, self.state = None, None

        def write_record(item, cid, targets, reason, **extras):
            self.record = {"targets": targets, "reason": reason, **extras}
            return True

        def transition(item, state, *a, **kw):
            self.state = state
            return True

        self.merge = self.patched("consumer.decide.merge", return_value=True)
        self.patched("consumer.decide.pr_diff", return_value="")
        self.patched("consumer.decide.current_head_sha", return_value=HEAD)
        self.patched("consumer.decide.current_labels", side_effect=lambda r, n: {self.state} if self.state else set())
        self.patched("consumer.decide.squash_body_with_trailers", return_value=None)
        self.work = self.patched("consumer.decide.post_comment")
        self.patched("consumer.decide._head_with_ci_running", return_value=None)
        self.patched("consumer.waiting.find_record",
                     side_effect=lambda item: (1, self.record) if self.record else (None, None))
        self.patched("consumer.waiting._write_record", side_effect=write_record)
        self.patched("consumer.waiting._ensure_waiting_label")
        self.patched("consumer.waiting.transition", side_effect=transition)
        self.patched("consumer.transition.transition", side_effect=transition)
        self.fail = self.patched("consumer.escalate.fail")
        self.redispatch = self.patched("consumer.poll.redispatch_pr", return_value="SURVIVES")
        self.gap = self.patched("consumer.retry._wait_on_gap")

    def decide(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return decide(REPO, PR, "SURVIVES", HEAD)

    def recheck(self, due=1.0):
        self.record["recheck_at"] = due  # due
        with contextlib.redirect_stdout(io.StringIO()):
            return waiting.recheck_pr(ITEM)

    def assert_held(self):
        decision = self.decide()
        self.assertFalse(decision.merged)
        self.assertEqual(decision.action, ACTION_WAIT)
        self.merge.assert_not_called()
        self.assertEqual(self.state, "waiting")
        self.assertIn(waiting.CODE_SCANNING_RETRY_MARK, self.record["reason"])
        self.assertIn("recheck_at", self.record)


class GateMergeTest(_MergeCase):
    """Through decide() and the timed re-check."""

    def test_an_unauthorised_alerts_read_does_not_merge(self):
        self.gh.alerts = NO_PERMISSION
        self.assert_held()

    def test_a_repo_with_no_code_scanning_merges(self):
        self.gh.pr_analyses = self.gh.repo_analyses = self.gh.alerts = NOT_ENABLED
        self.assertTrue(self.decide().merged)

    def test_an_old_critical_alert_behind_thirty_newer_ones_does_not_merge(self):
        self.gh.alerts = [_alert("low", n) for n in range(31, 0, -1)] + [_alert("critical", 0)]
        decision = self.decide()
        self.assertFalse(decision.merged)
        self.assertEqual(decision.action, ACTION_FIX)
        self.merge.assert_not_called()

    def test_a_head_with_no_analysis_does_not_merge_and_merges_once_it_lands(self):
        self.gh.pr_analyses = []
        self.assert_held()
        self.assertIn("still waiting", self.recheck())
        self.redispatch.assert_not_called()
        self.gh.pr_analyses = [_analysis()]
        self.recheck()
        self.redispatch.assert_called_once()
        self.assertIsNone(self.state)

    def test_a_head_still_being_analysed_is_not_a_failed_read_until_the_bound(self):
        self.gh.pr_analyses = []
        self.assert_held()
        for _ in range(retry.cap() + 2):  # well past the cap, within the bound
            self.assertIn("still waiting", self.recheck(due=time.time() - 60))
        self.assertIsNone(retry.get(ITEM))
        self.gap.assert_not_called()
        self.assertEqual(self.state, "waiting")
        for _ in range(retry.cap() + 1):  # past the bound it is today's route
            self.recheck(due=time.time() - waiting.TIMED_RECHECK_SECONDS - 60)
        self.gap.assert_called_once()
        self.assertTrue(retry.get(ITEM).spent)
        self.redispatch.assert_not_called()
        self.merge.assert_not_called()

    def test_a_persistent_failure_ends_on_the_fleet_gap_never_a_person_or_a_merge(self):
        self.gh.pr_analyses = NO_PERMISSION
        self.assert_held()
        for _ in range(retry.cap()):
            self.recheck()
        self.gap.assert_not_called()
        self.recheck()
        self.gap.assert_called_once()
        self.assertTrue(retry.get(ITEM).spent)
        self.redispatch.assert_not_called()
        self.merge.assert_not_called()
        self.fail.assert_not_called()


class CheckSuiteWakeTest(_MergeCase):
    """A completed check suite on the head re-checks a code-scanning wait before its timer is due."""

    def setUp(self):
        super().setUp()
        self.gh.pr_analyses = []  # CodeQL is still running
        self.assert_held()
        self.due = self.record["recheck_at"]
        self.assertGreater(self.due, time.time())
        self.labels = [waiting.STATE_WAITING]
        self.patched("consumer.waiting._open_prs_at_head",
                     side_effect=lambda repo, sha: [(PR, self.labels, self.record)] if sha == HEAD else [])

    def suite(self, sha=HEAD):
        with contextlib.redirect_stdout(io.StringIO()):
            return waiting.recheck_check_suite(REPO, sha)

    def test_it_is_redispatched_once_the_analysis_is_in(self):
        self.gh.pr_analyses = [_analysis()]
        self.assertEqual(len(self.suite()), 1)
        self.redispatch.assert_called_once()
        self.assertNotIn("recheck_at", self.record)
        self.assertIsNone(self.state)
        self.assertEqual(self.suite(), [])  # released: a later suite finds no wait
        self.redispatch.assert_called_once()

    def test_a_suite_that_completes_before_the_analysis_leaves_it_waiting(self):
        for _ in range(10):
            self.suite()
        self.redispatch.assert_not_called()
        self.assertEqual(self.state, "waiting")
        self.assertEqual(self.record["recheck_at"], self.due)
        self.assertIsNone(retry.get(ITEM))

    def test_a_failed_read_on_the_event_is_not_counted(self):
        self.gh.pr_analyses = NO_PERMISSION
        self.suite()
        self.redispatch.assert_not_called()
        self.assertIsNone(retry.get(ITEM))

    def test_a_suite_at_another_head_reads_nothing(self):
        self.gh.pr_analyses = [_analysis()]
        self.gh.calls.clear()
        self.assertEqual(self.suite("f" * 40), [])
        self.assertEqual(self.gh.calls, [])
        self.redispatch.assert_not_called()

    def test_a_pr_no_longer_waiting_is_left_alone(self):
        self.gh.pr_analyses = [_analysis()]
        self.labels = []
        self.assertEqual(self.suite(), [])
        self.redispatch.assert_not_called()

    def test_the_lease_holder_runs_a_wait_the_event_met(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(waiting.take_met_pr_wait(ITEM))
            self.gh.pr_analyses = [_analysis()]
            self.assertTrue(waiting.take_met_pr_wait(ITEM))


class PermissionDeclaredTest(unittest.TestCase):
    def test_the_app_declares_code_scanning_read_but_does_not_require_it(self):
        self.assertEqual(app_spec.PERMISSIONS["security_events"], "read")
        self.assertNotIn("security_events", gh_app.REQUIRED_PERMISSIONS)


if __name__ == "__main__":
    unittest.main()
