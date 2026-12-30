"""A lost Claude login is a fleet-wide pause, not a run with no verdict (consumer/usage_limit.py).

On 2026-12-19 the login expired: every run for eleven days was recorded as NO_VERDICT_LINE, its item left waiting on a
fleet gap, and the owner was never told."""
import json
import subprocess
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from consumer import budget, dispatch, doctor, liveness, loop_breaker, poll, pool, test_usage_limit, usage_limit
from consumer.capability_gap import FLEET_REPO
from consumer.test_usage_limit import MESSAGE, N, R, AgentWorld, FakeGh, StateDir, result_json, utc

# The results the CLI returned with no login, a rejected API key and an expired OAuth session (recorded 2026-12-30).
MISSING = result_json("Not logged in · Please run /login", api_error="no_credential", api_error_status=None,
                      duration_ms=33)
REJECTED = result_json("Invalid API key · Fix external API key", api_error_status=401,
                       api_error_type="authentication_error", duration_ms=284)
EXPIRED = result_json("Failed to authenticate: OAuth session expired and could not be refreshed",
                      api_error_status=None, duration_ms=32)
WORKS = result_json("OK", is_error=False)
NOW = utc(2026, 12, 19, 11, 14)
LATER = NOW + usage_limit.AUTH_PROBE_INTERVAL


def completed(stdout, code=0):
    return subprocess.CompletedProcess([], code, stdout, "")


class DetectTest(unittest.TestCase):
    def test_the_recorded_failures(self):
        for output in (MISSING, REJECTED, EXPIRED):
            self.assertIsNotNone(usage_limit.detect_auth(output), output)
            self.assertIsNone(usage_limit.detect(output), "not a usage limit")

    def test_no_verdict_a_usage_limit_and_a_quote_are_not_a_lost_login(self):
        for output in (result_json("I looked and stopped.", is_error=False), result_json(MESSAGE), "", "garbage",
                       result_json("The log said: Not logged in · Please run /login", is_error=False),
                       result_json("API Error: 500 internal", api_error_status=500)):
            self.assertIsNone(usage_limit.detect_auth(output), output)


class LoginLostAgentTest(AgentWorld):
    cases = test_usage_limit.EveryAgentTest.cases
    pr = test_usage_limit.EveryAgentTest.pr
    prosecutor = test_usage_limit.EveryAgentTest.prosecutor
    builder = test_usage_limit.EveryAgentTest.builder
    rebaser = test_usage_limit.EveryAgentTest.rebaser

    def setUp(self):
        super().setUp()
        self.output = EXPIRED
        self.filed = self.patched("consumer.capability_gap.file_capability_gap", return_value=42)

    def test_no_attempt_no_gap_and_nothing_recorded_for_any_agent(self):
        for agent in self.cases():
            with self.subTest(agent=agent):
                self.record.comments.clear()
                self.ran.clear()
                self.filed.reset_mock()
                loop_breaker.reset()
                pool.clear_deferred()
                usage_limit.record_path().unlink(missing_ok=True)
                labels, kind, run = self.cases()[agent]
                self.gh = FakeGh(labels)
                if agent not in ("implementer", "builder", "rebaser"):
                    self.assertTrue(budget.allow(R, N, agent, "pr" if kind == "pr" else "issue"))
                with self.assertRaises(pool.UsageLimited):
                    run()
                self.assertEqual(self.ran, [agent])
                self.assertTrue(usage_limit.holds())
                self.assertEqual([c.args[0] for c in self.filed.call_args_list], [usage_limit.AUTH_TITLE])
                self.assertEqual(self.gh.labels, set(labels))
                self.assertEqual(self.gh.writes, [])
                record = self.record.record() or {}
                self.assertTrue(all(a.get("fault") for a in record.get("attempts") or []), record)
                self.assertNotIn("no_verdict", record)
                self.assertNotIn("failure", record)


class PauseAndResumeTest(StateDir):
    def setUp(self):
        super().setUp()
        self.clock = self.patched("consumer.usage_limit._now", return_value=NOW)
        self.patched("consumer.tmp_hygiene.guard_dispatch", return_value=True)
        self.filed = self.patched("consumer.capability_gap.file_capability_gap", return_value=42)
        self.publish = self.patched("consumer.usage_limit.publish_status")
        self.gh_calls = []
        self.issue_state = "OPEN"
        self.patched("consumer.usage_limit._gh", side_effect=self.gh)
        self.closed = self.patched("consumer.transition.transition", return_value=True)
        self.probe = self.patched("consumer.usage_limit.probe_login", return_value=(False, "still out"))
        self.dispatcher = pool.Dispatcher(2)
        self.addCleanup(self.dispatcher.drain)
        previous = pool.get_dispatcher()
        pool.set_dispatcher(self.dispatcher)
        self.addCleanup(pool.set_dispatcher, previous)

    def gh(self, args, repo=None):
        self.gh_calls.append(args[1])
        return completed(json.dumps({"state": self.issue_state}))

    def end(self, output):
        path = self.dir / "out.json"
        path.write_text(output)
        usage_limit.end_of_run(path)

    def fail(self, output=EXPIRED):
        with self.assertRaises(pool.UsageLimited):
            self.end(output)

    def test_several_items_and_passes_tell_the_owner_once(self):
        for output in (EXPIRED, MISSING, REJECTED):  # runs already in flight when the first one failed
            self.fail(output)
        for minutes in (6, 20, 40):
            self.clock.return_value = NOW + timedelta(minutes=minutes)
            with self.assertRaises(pool.UsageLimited):
                self.dispatcher.acquire_agent()
            self.assertFalse(poll.resume_after_usage_limit(self.dispatcher))
        self.filed.assert_called_once()
        title, body = self.filed.call_args.args
        self.assertEqual(title, usage_limit.AUTH_TITLE)
        self.assertIn("claude auth login", body)
        self.assertTrue(usage_limit.is_login_issue(FLEET_REPO, title))

    def test_a_failed_notice_is_retried(self):
        self.filed.return_value = None
        self.fail()
        self.filed.return_value = 42
        usage_limit.retry_ask(NOW + usage_limit.ASK_RETRY)
        usage_limit.retry_ask(NOW + 2 * usage_limit.ASK_RETRY)
        self.assertEqual(self.filed.call_count, 2)

    def test_status_and_liveness_show_it(self):
        self.fail()
        facts = usage_limit.summary()
        self.assertEqual((facts["paused"], facts["login_lost"], facts["reset_at"]), (True, True, None))
        lines = liveness.find_stuck([])
        self.assertTrue(any("claude auth login" in line for line in lines), lines)

    def test_it_ends_when_claude_authenticates_and_the_deferred_work_runs(self):
        self.fail()
        usage_limit.remember_pr(R, 9)
        source = MagicMock()
        self.dispatcher.keep_deferred(source, {"MessageId": "m"})
        with patch("consumer.poll._usage_limit_resume_job") as job:
            self.assertFalse(poll.resume_after_usage_limit(self.dispatcher))
            self.probe.assert_not_called()  # not before the interval
            self.clock.return_value = LATER
            self.assertFalse(poll.resume_after_usage_limit(self.dispatcher))
            self.assertFalse(poll.resume_after_usage_limit(self.dispatcher))
            self.probe.assert_called_once()
            self.probe.return_value = (None, "offline")
            self.clock.return_value = LATER + usage_limit.AUTH_PROBE_INTERVAL
            self.assertFalse(poll.resume_after_usage_limit(self.dispatcher))
            self.assertTrue(usage_limit.holds())
            self.probe.return_value = (True, "")
            self.clock.return_value = LATER + 2 * usage_limit.AUTH_PROBE_INTERVAL
            self.assertTrue(poll.resume_after_usage_limit(self.dispatcher))
            self.assertFalse(poll.resume_after_usage_limit(self.dispatcher))
            self.dispatcher.drain()
        job.assert_called_once_with([(R, 9)])
        source.release.assert_called_once_with({"MessageId": "m"})
        self.assertFalse(usage_limit.holds())
        self.assertIsNone(usage_limit.login_lost_line())
        self.closed.assert_called_once()

    def test_a_later_loss_reopens_the_same_issue(self):
        self.fail()
        self.probe.return_value = (True, "")
        self.assertIsNotNone(usage_limit.take_resume(LATER))
        self.issue_state = "CLOSED"
        self.gh_calls.clear()
        self.clock.return_value = LATER + timedelta(days=30)
        self.fail()
        self.assertEqual(self.gh_calls, ["view", "reopen", "comment"])
        self.filed.assert_called_once()

    def test_a_usage_limit_pause_still_holds_after_the_login_is_back(self):
        with patch("consumer.usage_limit.ask_owner_if_due"):
            usage_limit.record_hit(usage_limit.Limit(MESSAGE, NOW + timedelta(hours=1)), NOW)
        usage_limit.record_auth_failure("Not logged in", NOW)
        self.probe.return_value = (True, "")
        self.assertIsNone(usage_limit.take_resume(LATER))
        self.assertTrue(usage_limit.holds(LATER))
        self.assertIsNotNone(usage_limit.take_resume(NOW + timedelta(hours=1, minutes=2)))

    def test_a_run_with_no_verdict_line_pauses_nothing(self):
        self.end(result_json("I looked and stopped.", is_error=False))
        self.assertFalse(usage_limit.holds())
        self.filed.assert_not_called()

    def test_a_run_through_dispatch_is_deferred(self):
        def fake(args, cwd, env, timeout):
            Path(args[5]).write_text(MISSING)
            return completed("")

        args = ["python", "-m", "consumer.runner", "triage", "brief", str(self.dir / "o.json"), str(self.dir)]
        with patch("consumer.dispatch._run_bounded", side_effect=fake), self.assertRaises(pool.UsageLimited):
            dispatch.run_bounded(args, env={})


class ProbeAndDoctorTest(StateDir):
    def probe(self, output):
        with patch("consumer.usage_limit.subprocess.run", return_value=completed(output)):
            return usage_limit.probe_login()[0]

    def test_the_probe(self):
        self.assertIs(self.probe(WORKS), True)
        self.assertIs(self.probe(result_json(MESSAGE)), True)
        self.assertIs(self.probe(EXPIRED), False)
        self.assertIsNone(self.probe(result_json("API Error: 500", api_error_status=500)))

    def test_doctor_fails_with_a_fix_when_the_login_is_missing_or_expired(self):
        for output in (MISSING, EXPIRED, REJECTED):
            with patch("consumer.usage_limit.subprocess.run", return_value=completed(output, 1)):
                result = doctor.check_claude_login(doctor.Probes(which=lambda t: f"/usr/bin/{t}"))
            self.assertEqual(result.status, doctor.FAIL)
            self.assertIn("claude auth login", result.fix)
        with patch("consumer.usage_limit.subprocess.run", return_value=completed(WORKS)):
            result = doctor.check_claude_login(doctor.Probes(which=lambda t: f"/usr/bin/{t}"))
        self.assertEqual(result.status, doctor.OK)


if __name__ == "__main__":
    unittest.main()
