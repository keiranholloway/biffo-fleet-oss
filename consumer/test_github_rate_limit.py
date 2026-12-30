"""A GitHub rate limit is a fleet-wide pause with a known end, like a Claude usage limit (consumer/usage_limit.py).

On 2026-12-06 the App installation spent its hourly quota part-way through each hour and every gh call failed with
"API rate limit exceeded" (2,501 log lines). Each was read as an ordinary failed read: #1279's
diff and fleet record could not be read, its timed wait could not be written, its retries were spent, the fault gap
could not be listed, and it was left with no state (fleet fault #1261)."""
import json
import os
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from consumer import capability_gap, decide, poll, pool, reads, retry, usage_limit
from consumer.reads import COULD_NOT_READ
from consumer.transition import Item

R, N = "o/r", 1279
SHA = "b9e39e0d" + "0" * 32
PR = Item(R, N, "pr")
LIMITED = ("gh: API rate limit exceeded for installation ID 12345678. If you reach out to GitHub Support for help, "
           "please include the request ID 914A:1DD245 and timestamp 2026-12-06 10:52:40 UTC. (HTTP 403)")
SECONDARY = ("gh: You have exceeded a secondary rate limit. Please wait a few minutes before you try again. "
             "(HTTP 403)")
FORBIDDEN = "gh: Resource not accessible by integration (HTTP 403)"


_REAL_GITHUB_RESET = usage_limit._github_reset  # World stands in for it; ResetTest reads through the real one


def _real_github_reset():
    return _REAL_GITHUB_RESET()


def failed(stderr):
    return subprocess.CompletedProcess([], 1, "", stderr)


class StopLoop(BaseException):
    """Ends the poller's endless check-pass loop under test."""


class World(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {"FLEET_STATE_DIR": str(Path(tmp.name) / "state")})
        env.start()
        self.addCleanup(env.stop)
        pool.clear_deferred()
        self.addCleanup(pool.clear_deferred)
        retry.restart()
        self.addCleanup(retry.restart)
        self.reset = (datetime.now(UTC) + timedelta(minutes=40)).replace(microsecond=0)
        self.patched("consumer.usage_limit._github_reset", return_value=self.reset)
        self.patched("consumer.usage_limit.publish_status")
        self.patched("consumer.fleet_metrics.start_publish_if_due")  # no publish thread outlives the test's temp dir
        self.after = self.reset + usage_limit.RESUME_DELAY + timedelta(seconds=1)

    def patched(self, target, **kw):
        p = patch(target, **kw)
        mock = p.start()
        self.addCleanup(p.stop)
        return mock

    def later(self):
        """The real clock, moved past the pause's end."""
        return patch("consumer.usage_limit._now", return_value=self.after)


class DetectTest(World):
    def test_the_primary_and_the_secondary_limit_set_the_pause(self):
        for error in (LIMITED, SECONDARY):
            with self.subTest(error=error[:40]):
                Path(usage_limit.record_path()).unlink(missing_ok=True)
                self.assertTrue(usage_limit.github_limited(error))
                self.assertTrue(usage_limit.github_holds())
                self.assertTrue(usage_limit.holds())  # no agent starts either

    def test_any_other_403_is_no_limit(self):
        self.assertFalse(usage_limit.github_limited(FORBIDDEN))
        self.assertFalse(usage_limit.github_holds())

    def test_it_is_no_claude_hit_and_asks_the_owner_nothing(self):
        asked = self.patched("consumer.usage_limit.ask_owner_if_due")
        usage_limit.github_limited(LIMITED)
        self.assertEqual(usage_limit.summary()["hits_last_7_days"], 0)
        self.assertEqual(usage_limit.summary()["reset_at"], usage_limit._iso(self.reset))
        asked.assert_not_called()


class ResetTest(World):
    def setUp(self):
        super().setUp()
        self.now = datetime(2026, 12, 6, 10, 52, 40, tzinfo=UTC)

    def rate_limit(self, resources, code=0):
        p = patch("consumer.usage_limit.subprocess.run",
                  return_value=subprocess.CompletedProcess([], code, json.dumps(resources), ""))
        self.addCleanup(p.stop)
        return p.start()

    def test_the_reset_is_the_latest_of_the_exhausted_resources(self):
        core, graphql = int(self.now.timestamp()) + 600, int(self.now.timestamp()) + 1200
        run = self.rate_limit({"core": {"remaining": 0, "reset": core}, "graphql": {"remaining": 0, "reset": graphql},
                               "search": {"remaining": 30, "reset": graphql + 999}})
        self.patched("consumer.credentials.env_for", return_value={})
        self.assertEqual(_real_github_reset(), datetime.fromtimestamp(graphql, UTC))
        self.assertEqual(run.call_args.args[0][:3], ["gh", "api", "rate_limit"])

    def test_no_exhausted_resource_or_an_unread_one_is_no_reset(self):
        self.patched("consumer.credentials.env_for", return_value={})
        self.rate_limit({"core": {"remaining": 12, "reset": 1}})
        self.assertIsNone(_real_github_reset())
        self.rate_limit({}, code=1)
        self.assertIsNone(_real_github_reset())

    def test_no_reset_pauses_for_the_default(self):
        self.patched("consumer.usage_limit._github_reset", return_value=None)
        usage_limit.github_limited(SECONDARY, self.now)
        self.assertEqual(usage_limit.load()["github_reset_at"],
                         usage_limit._iso(self.now + usage_limit.GITHUB_DEFAULT_PAUSE))

    def test_a_reset_further_off_than_the_cap_is_capped(self):
        self.patched("consumer.usage_limit._github_reset", return_value=self.now + timedelta(hours=5))
        usage_limit.github_limited(LIMITED, self.now)
        self.assertEqual(usage_limit.load()["github_reset_at"],
                         usage_limit._iso(self.now + usage_limit.GITHUB_MAX_PAUSE))


class ReadTest(World):
    def read(self, *answers):
        calls = []

        def run():
            calls.append(1)
            return answers[min(len(calls), len(answers)) - 1]

        return calls, lambda: reads.read("waiting.find_record", f"{R}#{N}", run,
                                         lambda r: r.stdout if r.returncode == 0 else COULD_NOT_READ)

    def test_a_rate_limited_read_sets_the_pause_and_defers_after_one_try(self):
        calls, read = self.read(failed(LIMITED))
        with self.assertRaises(pool.UsageLimited):
            read()
        self.assertEqual(len(calls), 1)
        self.assertEqual(usage_limit.load()["github_reset_at"], usage_limit._iso(self.reset))
        self.assertTrue(pool.deferred_on_this_thread())

    def test_while_it_holds_no_read_is_tried_and_after_it_they_are(self):
        usage_limit.github_limited(LIMITED)
        calls, read = self.read(subprocess.CompletedProcess([], 0, "answer", ""))
        with self.assertRaises(pool.UsageLimited):
            read()
        self.assertEqual(calls, [])
        with self.later():
            self.assertEqual(read(), "answer")

    def test_any_other_403_is_still_an_ordinary_failed_read(self):
        calls, read = self.read(failed(FORBIDDEN))
        self.assertIs(read(), COULD_NOT_READ)
        self.assertEqual(len(calls), reads.TRIES)
        self.assertFalse(usage_limit.github_holds())
        self.assertFalse(pool.deferred_on_this_thread())


class RetryAndFaultTest(World):
    def setUp(self):
        super().setUp()
        self.gh = self.patched("consumer.capability_gap._run", return_value=failed(LIMITED))
        self.patched("consumer.capability_gap.env_for", return_value={})

    def test_failed_charges_no_attempt_while_it_holds(self):
        usage_limit.github_limited(LIMITED)
        for _ in range(retry.cap() + 2):
            entry = retry.failed(PR, "its fleet record could not be read")
        self.assertEqual((entry.failures, entry.spent, entry.step), (0, False, True))
        self.gh.assert_not_called()
        with self.later():
            self.assertEqual(retry.failed(PR, "its fleet record could not be read").failures, 1)

    def test_a_fault_files_nothing_and_its_pr_runs_again_after_the_reset(self):
        usage_limit.github_limited(LIMITED)
        self.assertFalse(retry.fault(PR, f"the fleet's last step left it with no state at {SHA[:8]}, run again too"))
        self.gh.assert_not_called()
        self.assertTrue(retry.get(PR).step)
        self.assertIsNone(usage_limit.take_resume())
        self.assertEqual(usage_limit.take_resume(self.after), {"prs": [(R, N)]})

    def test_a_fault_on_an_issue_sends_it_into_the_flow_again(self):
        usage_limit.github_limited(LIMITED)
        issue = Item(R, 5)
        self.assertFalse(retry.fault(issue, "its wait could not be recorded"))
        self.assertTrue(retry.get(issue).stateless)
        self.gh.assert_not_called()

    def test_no_fault_issue_is_listed_or_filed_while_it_holds(self):
        usage_limit.github_limited(LIMITED)
        self.assertIsNone(capability_gap.file_capability_gap(retry.FAULT_GAP_TITLE, "body", instance=f"{R}#{N}"))
        self.gh.assert_not_called()

    def test_a_listing_refused_for_the_limit_sets_the_pause(self):
        self.assertIsNone(capability_gap.file_capability_gap(retry.FAULT_GAP_TITLE, "body"))
        self.assertTrue(usage_limit.github_holds())


class PollerTest(World):
    def setUp(self):
        super().setUp()
        self.patched("consumer.tmp_hygiene.guard_dispatch", return_value=True)
        self.dispatcher = pool.Dispatcher(2)
        self.addCleanup(self.dispatcher.drain)
        previous = pool.get_dispatcher()
        pool.set_dispatcher(self.dispatcher)
        self.addCleanup(pool.set_dispatcher, previous)

    def test_a_message_waits_unread_and_is_released_on_resume(self):
        usage_limit.github_limited(LIMITED)
        source, message = MagicMock(), {"MessageId": "m", "Body": "{}", "ReceiptHandle": "1"}
        routed = self.patched("consumer.poll.route_message")
        self.patched("consumer.poll._extend_visibility")
        poll._handle(source, message)
        routed.assert_not_called()
        source.delete.assert_not_called()
        self.assertEqual(self.dispatcher.deferred_messages, [(source, message)])
        job = self.patched("consumer.poll._usage_limit_resume_job")
        self.assertFalse(poll.resume_after_usage_limit(self.dispatcher))
        with self.later():
            self.assertTrue(poll.resume_after_usage_limit(self.dispatcher))
        self.dispatcher.drain()
        source.release.assert_called_once_with(message)
        job.assert_called_once_with([])

    def test_no_agent_starts(self):
        usage_limit.github_limited(LIMITED)
        with self.assertRaises(pool.UsageLimited):
            self.dispatcher.acquire_agent()
        self.assertEqual(self.dispatcher.agents_running, 0)

    def test_the_check_pass_and_liveness_scan_wait_for_the_resume(self):
        usage_limit.github_limited(LIMITED)
        with patch("consumer.poll.time.sleep", side_effect=[None, StopLoop()]), \
                patch("consumer.waiting.check_pass", return_value=[]) as checked, \
                patch("consumer.liveness.scan", return_value="ok") as scanned, \
                self.assertRaises(StopLoop):
            poll._check_pass_loop()
        checked.assert_not_called()
        scanned.assert_not_called()


class LoggedSequenceTest(World):
    """The 2026-12-06 sequence on #1279: the diff read fails, the timed wait's record read fails, the wait is not
    written, the PR is left stateless, run once more, and its fault gap cannot be filed."""

    def setUp(self):
        super().setUp()
        for module in ("decide", "waiting", "capability_gap"):
            self.patched(f"consumer.{module}.env_for", return_value={})
        self.decide_gh = self.patched("consumer.decide._run", return_value=failed(LIMITED))
        self.waiting_gh = self.patched("consumer.waiting._run", return_value=failed(LIMITED))
        self.gap_gh = self.patched("consumer.capability_gap._run", return_value=failed(LIMITED))
        self.patched("consumer.decide.time.sleep")
        self.patched("consumer.poll.fetch_pr", return_value={"state": "OPEN", "labels": [], "headRefOid": SHA})
        self.patched("consumer.poll._take_recheck", return_value=None)
        self.dispatched = self.patched("consumer.poll._dispatch_pr")

    def test_the_lockout_is_a_pause_not_a_failure(self):
        context = "delivery 82f52598"
        self.assertIsNone(decide.pr_diff(R, N))  # step 1: `gh pr diff` does not go through reads.read()
        with self.assertRaises(pool.UsageLimited):  # step 2: the record read pauses the fleet; no "wait FAILED"
            decide.unreadable_diff(R, N, "could not read the PR diff, not prosecuting (fail closed)")
        self.assertTrue(usage_limit.github_holds())
        self.assertEqual(len(self.waiting_gh.call_args_list), 1)  # one try, not three
        # Steps 5-7: the no-dead-end guard sees a deferred message, so it neither runs the PR again nor files a fault.
        poll._no_dead_end(R, N, SHA, context, (R, N, SHA, "head", "t", "b", "main", context, False))
        self.dispatched.assert_not_called()
        self.gap_gh.assert_not_called()
        self.assertIsNone(retry.get(PR))
        # After the reset the PR is run again by the resume, not left without state.
        usage_limit.remember_pr(R, N)  # what poll.dispatch_pr() does for a message deferred while the pause holds
        self.assertEqual(usage_limit.take_resume(self.after), {"prs": [(R, N)]})
        self.assertFalse(usage_limit.github_holds(self.after))


if __name__ == "__main__":
    unittest.main()
