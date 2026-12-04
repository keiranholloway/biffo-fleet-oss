import json
import os
import stat
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from consumer import checks, event_state, poll
from consumer.closure import build_closure_brief


def cp(rc=0, out=""):
    return MagicMock(returncode=rc, stdout=out, stderr="")


class ChecksTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = patch.dict(os.environ, {"FLEET_EVENT_STATE_PATH": str(Path(self.tmp.name) / "ev.json")})
        p.start()
        self.addCleanup(p.stop)
        g = patch("consumer.checks.env_for", return_value={})
        g.start()
        self.addCleanup(g.stop)

    def test_file_exists_reports_mode_not_contents(self):
        f = Path(self.tmp.name) / "x-readonly"
        f.write_text("SECRET-TOKEN")
        f.chmod(0o600)
        r = checks.file_exists(str(f))
        self.assertTrue(r["ok"])
        self.assertIn("0o600", r["evidence"])
        self.assertNotIn("SECRET-TOKEN", r["evidence"])
        self.assertFalse(checks.file_exists(str(f) + "nope")["ok"])

    def test_event_received(self):
        self.assertFalse(checks.event_received("push", "o/r")["ok"])
        event_state.record_event("o/r", "push", now=1000.0)
        self.assertTrue(checks.event_received("push", "o/r")["ok"])
        self.assertTrue(checks.event_received("push", "o/r", 500)["ok"])
        self.assertFalse(checks.event_received("push", "o/r", 2000)["ok"])
        self.assertFalse(checks.event_received("issues", "o/r")["ok"])

    def test_edge_lambda_matches(self):
        from consumer import edge_deploy
        sha = edge_deploy.zip_sha256(edge_deploy.build_zip())
        c = MagicMock()
        c.get_function_configuration.return_value = {"CodeSha256": sha}
        self.assertTrue(checks.edge_lambda_matches(c)["ok"])
        c.get_function_configuration.return_value = {"CodeSha256": "other"}
        self.assertFalse(checks.edge_lambda_matches(c)["ok"])

    def test_edge_drops_counts_across_pages(self):
        c = MagicMock()
        c.filter_log_events.side_effect = [
            {"events": [{"message": "edge: dropped push/refs/heads/a"}] * 2, "nextToken": "t"},
            {"events": [{"message": "edge: dropped push/deleted"}]},
        ]
        r = checks.edge_drops("push/", "2031-10-01T00:00:00Z", client=c)
        self.assertTrue(r["ok"])
        self.assertIn("3 dropped", r["evidence"])
        self.assertEqual(c.filter_log_events.call_count, 2)

    def test_edge_drops_error_is_not_ok(self):
        c = MagicMock()
        c.filter_log_events.side_effect = RuntimeError("denied")
        self.assertFalse(checks.edge_drops("push", client=c)["ok"])

    @patch("consumer.checks.subprocess.run")
    def test_workflow_succeeded_resolves_display_name(self, run):
        listing = {"total_count": 2, "workflows": [
            {"id": 1, "name": "CI", "path": ".github/workflows/ci.yml"},
            {"id": 2, "name": "Deploy", "path": ".github/workflows/deploy.yml"}]}
        runs = {"workflow_runs": [{"conclusion": "success", "head_sha": "ae63bf1"}]}

        def fake(cmd, **kw):
            url = cmd[2]
            if url.endswith("/actions/workflows/deploy.yml/runs?head_sha=ae63bf1ae63bf1ae63bf1ae63bf1ae63bf1ae63b&per_page=20"):
                return cp(0, json.dumps(runs))
            if "/actions/workflows?" in url:
                return cp(0, json.dumps(listing))
            return MagicMock(returncode=1, stdout="", stderr="gh: Not Found (HTTP 404)")
        run.side_effect = fake
        self.assertTrue(checks.workflow_succeeded("example-org/example-service", "Deploy", "ae63bf1ae63bf1ae63bf1ae63bf1ae63bf1ae63b")["ok"])
        res = checks.workflow_succeeded("example-org/example-service", "Nope", "ae63bf1ae63bf1ae63bf1ae63bf1ae63bf1ae63b")
        self.assertFalse(res["ok"])
        self.assertTrue(res["unevaluable"])
        self.assertEqual(checks.workflow_lookup("example-org/example-service", "Nope")[0], "missing")
        self.assertEqual(checks.workflow_lookup("example-org/example-service", "gone.yml")[0], "missing")

    FULL = "bd3701755d0a934b79736f7399b497b9b5ef3ae9"
    LATER = "c0704e50e5a16389826f758262d5f4f4f42e2e4d"

    def runs_api(self, at_sha, on_branch, compare="ahead", commit=None):
        """A fake `gh`: the runs at the commit, the branch's runs, the compare status, the short-sha lookup."""
        calls = []

        def fake(cmd, **kw):
            url = cmd[2]
            calls.append(url)
            if "/commits/" in url:
                return cp(0, commit + "\n") if commit else MagicMock(returncode=1, stdout="", stderr="HTTP 404")
            if "/compare/" in url:
                return cp(0, compare + "\n")
            if "head_sha=" in url:
                return cp(0, json.dumps({"workflow_runs": at_sha}))
            if "branch=" in url:
                return cp(0, json.dumps({"workflow_runs": on_branch}))
            if url == "repos/o/r":
                return cp(0, "dev\n")
            return MagicMock(returncode=1, stdout="", stderr="unexpected")
        return fake, calls

    @patch("consumer.checks.subprocess.run")
    def test_a_short_sha_that_succeeded_is_met(self, run):
        # A short sha succeeded, but the runs endpoint matches head_sha only in full.
        run.side_effect, calls = self.runs_api([{"conclusion": "success", "status": "completed"}], [], commit=self.FULL)
        res = checks.workflow_succeeded("o/r", "rls-tests.yml", "6e03a0b9")
        self.assertTrue(res["ok"], res)
        self.assertTrue(any(f"head_sha={self.FULL}" in c for c in calls))

    @patch("consumer.checks.subprocess.run")
    def test_a_later_successful_run_that_contains_the_commit_meets_it(self, run):
        # no deploy ever ran at that commit; the later deploys on dev contain it.
        later = [{"conclusion": "success", "status": "completed", "head_sha": self.LATER}]
        run.side_effect, _ = self.runs_api([], later)
        res = checks.workflow_succeeded("o/r", "deploy-app.yml", self.FULL)
        self.assertTrue(res["ok"], res)
        self.assertIn("later successful run", res["evidence"])
        run.side_effect, _ = self.runs_api([], later, compare="behind")  # the later run does not contain it
        self.assertFalse(checks.workflow_succeeded("o/r", "deploy-app.yml", self.FULL)["ok"])

    @patch("consumer.checks.subprocess.run")
    def test_a_failed_run_with_no_later_success_is_failed_not_pending(self, run):
        # ci.yml failed at that commit, and a failure never becomes a success.
        at_sha = [{"conclusion": "failure", "status": "completed", "head_branch": "dev"}]
        run.side_effect, _ = self.runs_api(at_sha, [])
        res = checks.workflow_succeeded("o/r", "ci.yml", self.FULL)
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("failed"), res)
        # A later run that contains it and is still running: not failed yet.
        run.side_effect, _ = self.runs_api(at_sha, [{"status": "in_progress", "conclusion": None, "head_sha": self.LATER}])
        self.assertFalse(checks.workflow_succeeded("o/r", "ci.yml", self.FULL).get("failed"))
        # A later successful run that contains it meets it, as a concurrency-cancelled deploy is met by the next.
        run.side_effect, _ = self.runs_api(at_sha, [{"status": "completed", "conclusion": "success", "head_sha": self.LATER}])
        self.assertTrue(checks.workflow_succeeded("o/r", "ci.yml", self.FULL)["ok"])

    @patch("consumer.checks.subprocess.run")
    def test_no_run_at_the_commit_and_a_later_failed_run_that_contains_it_is_failed(self, run):
        # a scheduled workflow never runs at the merge commit; its later failing run must end the wait.
        bad = {"status": "completed", "conclusion": "failure", "head_sha": self.LATER}
        run.side_effect, _ = self.runs_api([], [bad])
        res = checks.workflow_succeeded("o/r", "e2e-dev.yml", self.FULL)
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("failed"), res)
        # the failed run does not contain the commit: still pending
        run.side_effect, _ = self.runs_api([], [bad], compare="behind")
        self.assertFalse(checks.workflow_succeeded("o/r", "e2e-dev.yml", self.FULL).get("failed"))
        # a later run still in progress: pending
        run.side_effect, _ = self.runs_api([], [{"status": "in_progress", "conclusion": None, "head_sha": "d" * 40}, bad])
        res = checks.workflow_succeeded("o/r", "e2e-dev.yml", self.FULL)
        self.assertFalse(res["ok"])
        self.assertFalse(res.get("failed"), res)
        # a later run succeeded: met
        run.side_effect, _ = self.runs_api([], [{"status": "completed", "conclusion": "success", "head_sha": "d" * 40}, bad])
        self.assertTrue(checks.workflow_succeeded("o/r", "e2e-dev.yml", self.FULL)["ok"])

    @patch("consumer.checks.subprocess.run")
    def test_a_run_still_queued_or_running_is_pending(self, run):
        for status in ("queued", "in_progress"):
            run.side_effect, _ = self.runs_api([{"status": status, "conclusion": None}], [])
            res = checks.workflow_succeeded("o/r", "ci.yml", self.FULL)
            self.assertFalse(res["ok"])
            self.assertFalse(res.get("failed"))

    @patch("consumer.checks.subprocess.run")
    def test_a_short_sha_that_cannot_be_read_is_unknown(self, run):
        run.side_effect = lambda cmd, **kw: MagicMock(returncode=1, stdout="", stderr="HTTP 502")
        self.assertTrue(checks.workflow_succeeded("o/r", "ci.yml", "6e03a0b9")["evidence"].startswith("error:"))

    @patch("consumer.checks.subprocess.run")
    def test_gh_checks(self, run):
        run.return_value = cp(0, json.dumps({"workflow_runs": [{"conclusion": "success"}]}))
        self.assertTrue(checks.workflow_succeeded("o/r", "ci.yml", "abcdef1234567abcdef1234567abcdef12345678")["ok"])
        run.return_value = cp(0, json.dumps({"workflow_runs": [{"conclusion": "failure"}]}))
        self.assertFalse(checks.workflow_succeeded("o/r", "ci.yml", "abcdef1234567abcdef1234567abcdef12345678")["ok"])
        run.return_value = cp(0, "{}")
        self.assertTrue(checks.tag_exists("o/r", "v1")["ok"])
        run.return_value = cp(1)
        self.assertFalse(checks.tag_exists("o/r", "v1")["ok"])
        run.return_value = cp(0, json.dumps({"draft": False, "published_at": "2031-10-01T00:00:00Z"}))
        self.assertTrue(checks.release_published("o/r", "v1")["ok"])
        run.return_value = cp(0, json.dumps({"draft": True, "published_at": None}))
        self.assertFalse(checks.release_published("o/r", "v1")["ok"])
        run.return_value = cp(0, json.dumps({"state": "closed"}))
        self.assertTrue(checks.issue_closed("o/r#5")["ok"])
        run.return_value = cp(0, json.dumps({"state": "open"}))
        self.assertFalse(checks.issue_closed("o/r#5")["ok"])
        run.return_value = cp(0, json.dumps({"merged": True}))
        self.assertTrue(checks.pr_merged("o/r#5")["ok"])
        run.return_value = cp(0, json.dumps({"merged": False, "merged_at": None}))
        self.assertFalse(checks.pr_merged("o/r#5")["ok"])
        self.assertFalse(checks.pr_merged("garbage")["ok"])

    @patch("consumer.checks.subprocess.run")
    def test_token_expires_within_never_leaks_token(self, run):
        f = Path(self.tmp.name) / "tok"
        f.write_text("ghp_SECRETVALUE\n")
        exp = (datetime.now(timezone.utc) + timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S UTC")
        run.return_value = cp(0, f"HTTP/2.0 200 OK\ngithub-authentication-token-expiration: {exp}\n\n{{}}")
        r = checks.token_expires_within(str(f), 7)
        self.assertTrue(r["ok"])
        self.assertNotIn("ghp_SECRETVALUE", json.dumps(r))
        self.assertEqual(run.call_args.kwargs["env"]["GH_TOKEN"], "ghp_SECRETVALUE")
        self.assertFalse(checks.token_expires_within(str(f), 1)["ok"])
        run.return_value = cp(0, "HTTP/2.0 200 OK\n\n{}")
        self.assertFalse(checks.token_expires_within(str(f), 7)["ok"])
        self.assertFalse(checks.token_expires_within(str(f) + "x", 7)["ok"])

    def test_evidence_section_in_closer_brief(self):
        event_state.record_event("o/r", "push", now=time.time())
        text = "Fleet-Check: event_received(push, o/r)\n- Fleet-Check: bogus(x)"
        ev = checks.evidence_for_text(text)
        self.assertIn("Evidence (verified by the fleet", ev)
        self.assertIn("event_received(push, o/r, ever)", ev)
        self.assertNotIn("bogus", ev)
        brief = build_closure_brief("t", "b", Path("/x"), fleet_evidence=ev)
        self.assertIn("Evidence (verified by the fleet", brief)
        self.assertNotIn("Evidence (verified", build_closure_brief("t", "b", Path("/x")))

    def test_evidence_section_in_verifier_brief(self):
        from consumer.verify import build_verifier_brief
        ev = "\n\nEvidence (verified by the fleet, x):\n- y -- ok"
        self.assertIn("Evidence (verified by the fleet", build_verifier_brief("t", "b", ["i"], Path("/x"), fleet_evidence=ev))
        self.assertNotIn("Evidence (verified", build_verifier_brief("t", "b", ["i"], Path("/x")))

    def test_verifier_brief_says_to_run_a_spec_asked_to_pass_on_dev(self):
        # A missing run link must be [fail]: the spec was never run.
        from consumer.verify import build_verifier_brief
        brief = build_verifier_brief("t", "b", ["the spec runs green against dev"], Path("/x"))
        self.assertIn("run it yourself against dev", brief)
        self.assertIn("A missing link to someone else's run is not a failure", brief)


class PollRecordsEventTest(unittest.TestCase):
    def test_route_message_records_delivery(self):
        with tempfile.TemporaryDirectory() as d:
            with patch.dict(os.environ, {"FLEET_EVENT_STATE_PATH": str(Path(d) / "ev.json")}), \
                 patch("consumer.poll.handle_push_message", return_value=[]):
                body = json.dumps({"repository": {"full_name": "o/r"}})
                poll.route_message("s", body, {"x-github-event": {"StringValue": "push"}})
                self.assertIsNotNone(event_state.last_received("o/r", "push"))
                self.assertIsNone(event_state.last_received("o/r", "issues"))

    def test_bad_body_never_raises(self):
        poll.record_delivery("not json", "push")


if __name__ == "__main__":
    unittest.main()


class DeliveredCompareFailureTest(unittest.TestCase):
    def test_failed_compare_is_error_and_starts_no_resync(self):
        manifest = json.dumps({"name": "p"})
        inst = [("o/inst", "plugins/p.json", json.dumps({"sha": "4724daac8a"}))]
        failed = MagicMock(returncode=1, stdout="")
        with patch.object(checks, "_vendoring_scan", return_value=(inst, [])), \
                patch.object(checks, "_gh", return_value=failed), \
                patch.object(checks, "_start_resync") as resync:
            res = checks._delivered_plugin("o/biffo-plugin-p", "3357890a" + "0" * 32, "delivered(x)", manifest)
        self.assertFalse(res["ok"])
        self.assertTrue(res["evidence"].startswith("error:"))
        resync.assert_not_called()
