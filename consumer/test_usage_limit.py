"""A Claude usage limit is a fleet-wide pause, not a result (consumer/usage_limit.py, ADR-0020 Amendment 2 B7).

On 2026-12-03 the limit ended every agent run at once and the fleet read each as failed work: CAPABILITY issues,
`needs-human` parks and spent budgets that only the passing of time could clear."""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from consumer import (
    budget,
    build,
    closure,
    config,
    decision,
    deploy_gate,
    dispatch,
    epic,
    escalate,
    implement,
    loop_breaker,
    poll,
    pool,
    precondition,
    rebase,
    triage,
    usage_limit,
    verify,
    waiting,
)
from consumer.decide import ACTION_FIX
from consumer.decision_options import parse_decision_options
from consumer.routes import CLOSED
from consumer.test_budget import FakeComments
from consumer.test_poll import SECRET, attrs, sign
from consumer.test_poll_owner_comment import comment_body
from consumer.transition import Item

R, N = "o/r", 7
MESSAGE = "You've hit your 5-hour limit · resets 8:50pm (Europe/London)"
SHA = "a" * 40


def utc(*parts):
    return datetime(*parts, tzinfo=UTC)


def result_json(result, is_error=True, **extra):
    return json.dumps({"type": "result", "subtype": "success", "is_error": is_error, "result": result, **extra})


class StopLoop(BaseException):
    """Ends an endless poller loop under test."""


class StateDir(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        env = patch.dict(os.environ, {"FLEET_STATE_DIR": str(self.dir / "state")})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(pool.clear_deferred)
        self.addCleanup(loop_breaker.reset)
        pool.clear_deferred()

    def patched(self, target, **kw):
        p = patch(target, **kw)
        mock = p.start()
        self.addCleanup(p.stop)
        return mock

    def pause(self, reset_in=timedelta(hours=1), now=None):
        now = now or datetime.now(UTC)
        with patch("consumer.usage_limit.ask_owner_if_due"):
            usage_limit.record_hit(usage_limit.Limit(MESSAGE, now + reset_in), now)


# ------------------------------------------------------------------ recognising it

class DetectTest(unittest.TestCase):
    NOW = utc(2026, 12, 3, 18, 30)

    def test_the_cli_limit_message_in_the_result_or_the_output(self):
        for output in (result_json(MESSAGE), result_json(MESSAGE, is_error=False), MESSAGE + "\n",
                       "a warning\n" + result_json(MESSAGE), "You've hit your weekly limit · resets Dec 8, 9am (UTC)"):
            with self.subTest(output=output):
                self.assertIsNotNone(usage_limit.detect(output, self.NOW))
        self.assertEqual(usage_limit.detect(result_json(MESSAGE), self.NOW).reset_at, utc(2026, 12, 3, 20, 50))

    def test_the_apis_rate_limit_and_overloaded_errors(self):
        for output in (
                result_json('API Error: 529 {"type":"error","error":{"type":"overloaded_error"}}'),
                result_json('API Error: 429 {"type":"error","error":{"type":"rate_limit_error"}}'),
                result_json("API Error: Overloaded", is_error=False),
                result_json("something went wrong", api_error_status=429),
                "API Error: 529 Overloaded"):
            with self.subTest(output=output):
                found = usage_limit.detect(output, self.NOW)
                self.assertIsNotNone(found)
                self.assertIsNone(found.reset_at)

    def test_an_agent_quoting_the_message_is_not_a_limit(self):
        quoted = f"I implemented the pause. The CLI says:\n\n{MESSAGE}\n\nand rate_limit_error.\n\nVERDICT: DONE"
        for output in (result_json(quoted, is_error=False), result_json(f"{MESSAGE}\nVERDICT: DONE", is_error=False),
                       result_json("API Error: 500 internal"), result_json("", subtype="error_max_turns"), "",
                       "Traceback: boom"):
            with self.subTest(output=output):
                self.assertIsNone(usage_limit.detect(output, self.NOW))


class ResetTimeTest(unittest.TestCase):
    def test_before_and_after_midnight(self):
        self.assertEqual(usage_limit.reset_time(MESSAGE, utc(2026, 12, 3, 18, 30)), utc(2026, 12, 3, 20, 50))
        # 23:00: tonight's 8:50pm has gone, so it is tomorrow's
        self.assertEqual(usage_limit.reset_time(MESSAGE, utc(2026, 12, 3, 23, 0)), utc(2026, 12, 4, 20, 50))
        self.assertEqual(usage_limit.reset_time("resets 1am (Europe/London)", utc(2026, 12, 3, 23, 0)),
                         utc(2026, 12, 4, 1, 0))
        # past midnight in London, still the day before in UTC
        self.assertEqual(usage_limit.reset_time(MESSAGE, utc(2026, 6, 3, 23, 30)), utc(2026, 6, 4, 19, 50))

    def test_across_a_clock_change(self):
        # 2026-10-25 02:00 BST goes back to 01:00 GMT: 8:50pm the next evening is GMT
        self.assertEqual(usage_limit.reset_time(MESSAGE, utc(2026, 10, 24, 22, 0)), utc(2026, 10, 25, 20, 50))
        # 2026-03-29 01:00 GMT goes forward to BST
        self.assertEqual(usage_limit.reset_time(MESSAGE, utc(2026, 3, 28, 22, 0)), utc(2026, 3, 29, 19, 50))
        # 1:30am happens twice on the night the clocks go back: after the first, the second is next
        self.assertEqual(usage_limit.reset_time("resets 1:30am (Europe/London)", utc(2026, 10, 25, 0, 50)),
                         utc(2026, 10, 25, 1, 30))

    def test_a_time_just_passed_is_not_tomorrows(self):
        now = utc(2026, 12, 3, 20, 50, 30)
        self.assertEqual(usage_limit.reset_time(MESSAGE, now), now)

    def test_a_dated_reset(self):
        self.assertEqual(usage_limit.reset_time("resets Dec 8 at 9am (Europe/London)", utc(2026, 12, 3, 18, 0)),
                         utc(2026, 12, 8, 9, 0))

    def test_thirty_minutes_when_no_time_is_given(self):
        for text in ("You've hit your usage limit", "resets soon", "resets 8:50pm (Mars/Olympus)"):
            self.assertIsNone(usage_limit.reset_time(text, utc(2026, 12, 3, 18, 0)))


class FallbackTest(StateDir):
    def test_no_time_pauses_for_thirty_minutes(self):
        now = utc(2026, 12, 3, 18, 30)
        usage_limit.record_hit(usage_limit.detect("You've hit your usage limit", now), now)
        self.assertEqual(usage_limit.resumes_at(), now + timedelta(minutes=32))


# ------------------------------------------------------------------ the pause

class PauseTest(StateDir):
    def setUp(self):
        super().setUp()
        self.patched("consumer.usage_limit.ask_owner_if_due")  # these run on the real clock: a long pause would ask
        self.patched("consumer.tmp_hygiene.guard_dispatch", return_value=True)
        self.dispatcher = pool.Dispatcher(2)
        self.addCleanup(self.dispatcher.drain)
        previous = pool.get_dispatcher()
        pool.set_dispatcher(self.dispatcher)
        self.addCleanup(pool.set_dispatcher, previous)

    def run_agent(self, output):
        started = []

        def fake(args, cwd, env, timeout):
            started.append(args[3])
            Path(args[5]).write_text(output)
            return subprocess.CompletedProcess(args, 0, "", "")

        args = ["python", "-m", "consumer.runner", "triage", "brief", str(self.dir / "out.json"), str(self.dir)]
        with patch("consumer.dispatch._run_bounded", side_effect=fake):
            try:
                dispatch.run_bounded(args, env={})
            except pool.AgentDeferred as e:
                return started, e
        return started, None

    def test_acquire_agent_defers_without_starting_one_and_starts_it_after_the_reset(self):
        self.pause(timedelta(hours=1))
        started, deferred = self.run_agent(result_json("fine", is_error=False))
        self.assertEqual(started, [])
        self.assertIsInstance(deferred, pool.UsageLimited)
        self.assertEqual(self.dispatcher.agents_running, 0)
        later = datetime.now(UTC) + timedelta(hours=1, minutes=3)
        with patch("consumer.usage_limit._now", return_value=later):
            started, deferred = self.run_agent(result_json("fine\nVERDICT: READY", is_error=False))
        self.assertEqual((started, deferred), (["triage"], None))

    def test_the_run_that_hits_it_sets_one_pause_and_the_next_does_not_start(self):
        started, deferred = self.run_agent(result_json(MESSAGE))
        self.assertEqual(started, ["triage"])
        self.assertIsInstance(deferred, pool.UsageLimited)
        self.assertTrue(usage_limit.holds())
        self.assertEqual(self.run_agent(result_json("fine", is_error=False))[0], [])
        self.assertEqual(usage_limit.summary()["hits_last_7_days"], 1)

    def test_a_poller_started_during_a_pause_honours_it(self):
        self.pause()
        restarted = pool.Dispatcher(2)  # knows nothing but the record in the state directory
        self.addCleanup(restarted.drain)
        with self.assertRaises(pool.UsageLimited):
            restarted.acquire_agent()
        self.assertEqual(restarted.agents_running, 0)
        self.assertFalse(poll.resume_after_usage_limit(restarted))

    def test_the_poller_resumes_two_minutes_after_the_reset_and_runs_what_was_deferred(self):
        now = utc(2026, 12, 3, 18, 30)
        self.pause(timedelta(hours=1), now)
        usage_limit.remember_pr(R, 9)
        source = MagicMock()
        self.dispatcher.keep_deferred(source, {"MessageId": "m", "ReceiptHandle": "1"})
        self.dispatcher.keep_deferred(source, {"MessageId": "m", "ReceiptHandle": "2"})  # its redelivery
        with patch("consumer.poll._usage_limit_resume_job") as job:
            with patch("consumer.usage_limit._now", return_value=now + timedelta(hours=1, minutes=1)):
                self.assertFalse(poll.resume_after_usage_limit(self.dispatcher))
            with patch("consumer.usage_limit._now", return_value=now + timedelta(hours=1, minutes=2)):
                self.assertTrue(poll.resume_after_usage_limit(self.dispatcher))
                self.assertFalse(poll.resume_after_usage_limit(self.dispatcher))
            self.dispatcher.drain()
        job.assert_called_once_with([(R, 9)])
        source.release.assert_called_once_with({"MessageId": "m", "ReceiptHandle": "2"})

    def test_the_resume_job_runs_the_startup_re_checks_and_the_prs_cut_short(self):
        pr = {"state": "OPEN", "labels": [], "headRefOid": SHA, "title": "t"}
        waiting_pr = {**pr, "labels": [{"name": "waiting"}]}
        with patch("consumer.poll.fetch_pr", side_effect=lambda r, n: pr if n == 9 else waiting_pr), \
                patch("consumer.poll.redispatch_pr") as again, patch("consumer.poll._startup_waiting_job") as w, \
                patch("consumer.poll._startup_backstop_job") as b, \
                patch("consumer.precondition.reroute_needs_human") as reroute:
            poll._usage_limit_resume_job([(R, 9), (R, 10)])
        again.assert_called_once_with(R, 9, "usage-limit resume")
        for step in (w, b, reroute):
            step.assert_called_once()

    def test_a_first_run_after_the_resume_that_hits_it_again_extends_the_pause(self):
        now = utc(2026, 12, 3, 18, 30)
        self.pause(timedelta(hours=1), now)
        usage_limit.take_resume(now + timedelta(hours=1, minutes=2))
        self.pause(timedelta(hours=1), now + timedelta(hours=1, minutes=3))
        record = usage_limit.load()
        self.assertEqual(record["since"], "2026-12-03T18:30:00+00:00")
        self.assertEqual(len(record["hits"]), 2)

    def test_concurrent_runs_are_one_hit(self):
        now = utc(2026, 12, 3, 18, 30)
        for seconds in range(3):
            self.pause(timedelta(hours=1), now + timedelta(seconds=seconds))
        self.assertEqual(len(usage_limit.load()["hits"]), 1)

    def test_a_run_that_ends_normally_after_the_resume_closes_the_pause(self):
        now = utc(2026, 12, 3, 18, 30)
        self.pause(timedelta(hours=1), now)
        usage_limit.take_resume(now + timedelta(hours=2))
        out = self.dir / "out.json"
        out.write_text(result_json("ok", is_error=False))
        usage_limit.end_of_run(out)
        self.assertNotIn("since", usage_limit.load())
        self.assertNotIn("resumed_at", usage_limit.load())


# ------------------------------------------------------------------ the published status

class PublishStatusTest(StateDir):
    """The one object written to the (public) dashboard bucket: at start, pause, extension, resume and check pass."""

    def setUp(self):
        super().setUp()
        self.patched("consumer.usage_limit.ask_owner_if_due")
        self.configured = replace(config.get(), dashboard_bucket="zz-dashboard")
        self.config = self.patched("consumer.config.get", return_value=self.configured)
        self.s3 = MagicMock()
        self.patched("consumer.usage_limit._s3_client", return_value=self.s3)
        # The real check pass starts fleet-metrics' publish on a daemon thread that writes under FLEET_STATE_DIR; one
        # that outlives the test races the temp dir's removal (ENOTEMPTY). These tests are about the status object.
        self.start_publish = self.patched("consumer.fleet_metrics.start_publish_if_due")
        self.addCleanup(self.assert_no_publish_thread)

    def assert_no_publish_thread(self):
        alive = [t.name for t in threading.enumerate() if t.name == "fleet-metrics" and t.is_alive()]
        self.assertEqual(alive, [], "a fleet-metrics publish thread outlived the test")

    def written(self):
        return [json.loads(c.kwargs["Body"]) for c in self.s3.put_object.call_args_list]

    def check_pass_once(self):
        """One turn of the 15-minute loop."""
        with patch("consumer.poll.time.sleep", side_effect=[None, StopLoop()]), \
                patch("consumer.waiting.check_pass", return_value=[]) as checked, \
                patch("consumer.liveness.scan", return_value="ok") as scanned, \
                self.assertRaises(StopLoop):
            poll._check_pass_loop()
        return checked, scanned

    def start_poller(self):
        """poll.run() up to its second read of the queue."""
        sqs = MagicMock()
        sqs.receive_message.side_effect = [{}, StopLoop()]
        self.addCleanup(pool.set_dispatcher, pool.get_dispatcher())
        for target in (
                "poll._startup_backstop_job", "poll._startup_waiting_job", "poll._check_pass_loop",
                "poll._usage_limit_resume_job", "poll.recover_leaked_claims", "poll.touch_heartbeat",
                "poll.load_enabled_repos", "poll._install_drain_signal_handlers", "tmp_hygiene.reap_stale",
                "tmp_hygiene.trim_caches_daily", "tmp_hygiene.reap_literal_tmp_hourly", "self_deploy.listening",
                "precondition.reroute_needs_human", "startup_migration.migrate_default_paths",
                "startup_migration.migrate_in_progress_label", "edge_deploy.reconcile",
                "gh_app.check_installation_permissions"):
            self.patched(f"consumer.{target}")
        self.patched("consumer.self_deploy.current_sha", return_value="sha")
        self.patched("consumer.self_deploy.RUNNING_SHA", new=None)
        self.patched("consumer.poll.DEPLOYED_SHA", new=None)
        with patch.dict(sys.modules, {"boto3": MagicMock(client=MagicMock(return_value=sqs))}), \
                self.assertRaises(StopLoop):
            poll.run("q", "s")
        return sqs

    def test_the_object_has_exactly_three_fields_during_a_pause_and_after_the_resume(self):
        now = utc(2026, 12, 3, 18, 30)
        usage_limit.record_hit(usage_limit.Limit(MESSAGE, now + timedelta(hours=1)), now)
        usage_limit.take_resume(now + timedelta(hours=1, minutes=2))
        self.assertEqual(self.written(), [
            {"paused": True, "reset_at": "2026-12-03T19:30:00+00:00", "hits_last_7_days": 1, "login_lost": False},
            {"paused": False, "reset_at": None, "hits_last_7_days": 1, "login_lost": False}])
        for call in self.s3.put_object.call_args_list:
            self.assertEqual((call.kwargs["Bucket"], call.kwargs["Key"]), ("zz-dashboard", "fleet-status.json"))
            self.assertEqual(call.kwargs["ContentType"], "application/json")

    def test_a_pause_is_written_when_set_and_each_time_it_is_extended(self):
        now = utc(2026, 12, 3, 18, 30)
        self.pause_at(now, now + timedelta(hours=1))
        self.pause_at(now + timedelta(seconds=1), now + timedelta(hours=1))  # another run of the moment: no change
        self.assertEqual(len(self.written()), 1)
        self.pause_at(now + timedelta(seconds=2), now + timedelta(hours=2))  # a later reset while it holds
        self.assertEqual(self.written()[-1]["reset_at"], "2026-12-03T20:30:00+00:00")
        usage_limit.take_resume(now + timedelta(hours=2, minutes=2))
        again = now + timedelta(hours=2, minutes=3)
        self.pause_at(again, again + timedelta(hours=1))  # the first run after the resume hits it again
        self.assertEqual(len(self.written()), 4)
        self.assertEqual(self.written()[-1],
                         {"paused": True, "reset_at": "2026-12-03T21:33:00+00:00", "hits_last_7_days": 2, "login_lost": False})

    def pause_at(self, now, reset):
        usage_limit.record_hit(usage_limit.Limit(MESSAGE, reset), now)

    def test_the_poller_writes_it_at_start(self):
        self.start_poller()
        self.assertEqual(self.written(), [{"paused": False, "reset_at": None, "hits_last_7_days": 0, "login_lost": False}])

    def test_the_check_pass_writes_it_so_the_seven_day_count_stays_current(self):
        old = datetime.now(UTC) - timedelta(days=8)
        usage_limit.record_hit(usage_limit.Limit(MESSAGE, old + timedelta(hours=1)), old)
        self.s3.reset_mock()
        self.check_pass_once()
        self.assertEqual(self.written(), [{"paused": False, "reset_at": None, "hits_last_7_days": 0, "login_lost": False}])

    def test_nothing_is_written_when_no_bucket_is_configured(self):
        self.config.return_value = replace(self.configured, dashboard_bucket="")
        now = utc(2026, 12, 3, 18, 30)
        self.pause_at(now, now + timedelta(hours=1))
        self.pause_at(now + timedelta(seconds=1), now + timedelta(hours=2))
        self.assertIsNotNone(usage_limit.take_resume(now + timedelta(hours=3)))
        self.check_pass_once()
        self.start_poller()
        self.s3.put_object.assert_not_called()
        usage_limit._s3_client.assert_not_called()

    def test_a_failed_write_is_logged_and_does_not_stop_the_pause(self):
        self.s3.put_object.side_effect = RuntimeError("AccessDenied")
        out = self.dir / "out.json"
        out.write_text(result_json(MESSAGE))
        with patch("consumer.usage_limit.log") as logged, self.assertRaises(pool.UsageLimited):
            usage_limit.end_of_run(out)
        self.assertTrue(usage_limit.holds())
        self.assert_logged(logged)
        usage_limit.ask_owner_if_due.assert_called_once()

    def test_a_failed_write_does_not_stop_the_resume(self):
        self.s3.put_object.side_effect = RuntimeError("AccessDenied")
        past = datetime.now(UTC) - timedelta(hours=2)
        self.pause_at(past, past + timedelta(hours=1))
        dispatcher = MagicMock()
        dispatcher.take_deferred.return_value = []
        with patch("consumer.usage_limit.log") as logged:
            self.assertTrue(poll.resume_after_usage_limit(dispatcher))
        dispatcher.submit.assert_called_once_with(poll._usage_limit_resume_job, [])
        self.assert_logged(logged)

    def test_a_failed_write_does_not_stop_the_check_pass(self):
        self.patched("consumer.usage_limit._s3_client", side_effect=RuntimeError("no credentials"))
        with patch("consumer.usage_limit.log") as logged:
            checked, scanned = self.check_pass_once()
        checked.assert_called_once()
        scanned.assert_called_once()
        self.assert_logged(logged)

    def test_a_failed_write_does_not_stop_the_receive_loop(self):
        self.s3.put_object.side_effect = RuntimeError("AccessDenied")
        past = datetime.now(UTC) - timedelta(hours=2)
        self.pause_at(past, past + timedelta(hours=1))  # due: the loop's first turn resumes, and publishes
        self.s3.reset_mock()
        with patch("consumer.usage_limit.log") as logged:
            sqs = self.start_poller()
        self.assertEqual(sqs.receive_message.call_count, 2)
        self.assertEqual(self.s3.put_object.call_count, 2)  # at start and on that resume
        self.assert_logged(logged)

    def assert_logged(self, logged):
        lines = [c.args[0] for c in logged.call_args_list]
        self.assertTrue(any("could not publish fleet-status.json" in line for line in lines), lines)


class TerraformPublishGrantTest(unittest.TestCase):
    """CI validates the module; this holds the grant to the one key the poller writes."""

    def test_the_consumer_policy_may_put_only_the_two_published_objects_and_only_with_a_bucket(self):
        module = Path(__file__).resolve().parent.parent / "deploy" / "terraform"
        main = (module / "main.tf").read_text()
        policy = main[main.index('data "aws_iam_policy_document" "consumer"'):
                      main.index('resource "aws_iam_policy" "consumer"')]
        self.assertEqual(main.count('"s3:'), 1)
        grant = policy[policy.index('dynamic "statement"'):]
        self.assertIn('for_each = var.dashboard_bucket == "" ? [] : [var.dashboard_bucket]', grant)
        self.assertIn('actions = ["s3:PutObject"]', grant)
        self.assertIn(f'"arn:aws:s3:::${{statement.value}}/{usage_limit.STATUS_KEY}",', grant)
        self.assertIn('"arn:aws:s3:::${statement.value}/fleet-metrics.json",', grant)
        self.assertEqual(grant.count("arn:aws:s3:::"), 2)
        variables = (module / "variables.tf").read_text()
        declared = variables[variables.index('variable "dashboard_bucket"'):]
        self.assertIn('default     = ""', declared[:declared.index("\n}")])


# ------------------------------------------------------------------ not an attempt, for every agent

class FakeGh:
    """Every `gh` and `git` call: labels are kept, every other write is noted."""

    def __init__(self, labels):
        self.labels = set(labels)
        self.writes = []
        self.label_adds = []

    def __call__(self, args, *a, **k):
        args = [str(x) for x in args]
        out = ""
        if args[:1] == ["gh"] and args[1] in ("issue", "pr"):
            verb = args[2]
            if verb == "view":
                names = [{"name": n} for n in sorted(self.labels)]
                jq = args[args.index("--jq") + 1] if "--jq" in args else ""
                data = {"labels": names, "state": "OPEN", "title": "A thing", "body": "Do it.", "comments": []}
                if jq.startswith("{"):
                    data["labels"] = sorted(self.labels)
                out = json.dumps(sorted(self.labels) if jq and not jq.startswith("{") else data)
            elif verb == "edit":
                added = [args[i + 1] for i, x in enumerate(args) if x == "--add-label"]
                removed = {args[i + 1] for i, x in enumerate(args) if x == "--remove-label"}
                self.labels = (self.labels - removed) | set(added)
                self.label_adds += added
            elif verb == "list":
                out = "[]"
            else:
                self.writes.append(args[1:])
        elif args[:3] == ["gh", "repo", "view"]:
            out = "main"
        return subprocess.CompletedProcess(args, 0, out, "")


class AgentWorld(StateDir):
    """The real dispatch paths over a fake GitHub (`self.gh`) and checkouts: each agent run that starts is noted in
    `self.ran` and ends with `self.output`, by default the usage-limit message."""

    def setUp(self):
        super().setUp()
        self.ran = []
        self.output = result_json(MESSAGE)
        self.record = FakeComments()
        self.patched("consumer.waiting._gh", side_effect=self.record)
        self.patched("consumer.budget.latest_progress", return_value=None)
        self.patched("consumer.credentials.gh_token_for", return_value="t")
        self.patched("consumer.gh_app.readonly_installation_token", return_value="ro")
        for module in (triage, closure, verify, dispatch):
            self.patched(f"{module.__name__}.agent_env_for", return_value={})
        # the evening of the incident: the reset is two hours away
        self.clock = self.patched("consumer.usage_limit._now", return_value=utc(2026, 12, 3, 18, 30))
        self.patched("consumer.dispatch._run_bounded", side_effect=self.bounded)
        self.patched("subprocess.run", side_effect=lambda *a, **k: self.gh(*a, **k))
        work = self.dir / "work"
        work.mkdir()
        for module in (triage, closure, verify, epic, decision, dispatch):
            self.patched(f"{module.__name__}.checkout_pr", return_value=work)
            self.patched(f"{module.__name__}.cleanup", create=True)
        self.patched("consumer.implement.checkout_new_branch", return_value=(work, "fleet/issue-7"))
        self.patched("consumer.build.checkout_pr_branch", return_value=work)
        self.patched("consumer.build.update_from_base")
        self.patched("consumer.rebase.checkout_and_start_merge", return_value=(work, True))
        self.patched("consumer.rebase.list_conflicted_files", return_value=["a.py"])
        for module in (implement, build, rebase):
            self.patched(f"{module.__name__}.cleanup")
        for module in (dispatch, implement, build, rebase, closure, verify, epic):
            self.patched(f"{module.__name__}.install_dependencies", create=True, return_value="")

    def bounded(self, args, cwd, env, timeout):
        if dispatch._is_agent_run(args):
            self.ran.append(args[3])
            Path(args[5]).write_text(self.output)
            return subprocess.CompletedProcess(args, 0, "", "")
        return self.gh(args)


class EveryAgentTest(AgentWorld):
    """A run ending with the usage-limit message charges no attempt, files no issue, sets no `needs-human` and
    leaves the item in the state it was claimed from."""

    def pr(self, **extra):
        return {"state": "OPEN", "labels": [], "headRefOid": SHA, "headRefName": "fleet/issue-7",
                "baseRefName": "main", "title": "t", "body": "Refs #7", **extra}

    def prosecutor(self):
        with patch("consumer.poll.fetch_pr", return_value=self.pr()), \
                patch("consumer.poll._live_head", return_value=SHA), \
                patch("consumer.poll.pr_diff_fingerprint", return_value="f"):
            poll.dispatch_pr(R, N, SHA, "fleet/issue-7", "t", "Refs #7", "main")

    def builder(self):
        verdict = {"token": "BROKEN", "head": SHA, "full_text": "broken"}
        with patch("consumer.poll.fetch_pr", return_value=self.pr()), \
                patch("consumer.poll._live_head", return_value=SHA), \
                patch("consumer.poll.pr_diff_fingerprint", return_value="f"), \
                patch("consumer.poll.cached_verdict", return_value=verdict), \
                patch("consumer.poll.decide", return_value=MagicMock(action=ACTION_FIX, text="x", reason="r")), \
                patch("consumer.decide.ci_failure_brief", return_value=""):
            poll.dispatch_pr(R, N, SHA, "fleet/issue-7", "t", "Refs #7", "main")

    def rebaser(self):
        with patch("consumer.poll.fetch_pr", return_value=self.pr(mergeable="CONFLICTING")):
            poll.rebase_if_conflicting(R, N, None, None, None)
        self.assertTrue(pool.deferred_on_this_thread())  # swallowed there: the message is still redelivered
        raise pool.UsageLimited("swallowed by the conflict re-check")

    def cases(self):
        item = Item(R, N)
        return {
            "triage": ([], "issue", lambda: triage.check_ready_for_triage(R, N, "A thing", "Do it.", "main")),
            "implementer": (["ready"], "issue", lambda: poll.dispatch_issue(
                R, N, "A thing", "### Done-when\n- [ ] Add the function and its unit test", "main")),
            "prosecutor": ([], "pr", self.prosecutor),
            "builder": (["needs-human"], "pr", self.builder),
            "closer": (["waiting"], "issue", lambda: closure.check_issue_closure(R, N, "A thing", "Do it.", "main")),
            "verifier": (["waiting"], "issue", lambda: verify.verify_live_issue(
                R, N, "A thing", "### Done-when\n- [ ] The live run passes on dev", "main")),
            "decider": (["ready"], "issue", lambda: escalate.fail(item, "implementer", "X", "it failed")),
            "planner": (["epic"], "epic", lambda: epic.dispatch_planner(R, N, "A thing", "Do it.", "main")),
            "rebaser": (["needs-human"], "pr", self.rebaser),
        }

    def test_every_dispatchable_agent_is_covered(self):
        from consumer.runner import AGENTS

        self.assertEqual(set(self.cases()), set(AGENTS))

    def test_a_usage_limit_end_records_nothing_about_the_work(self):
        for agent in self.cases():
            with self.subTest(agent=agent):
                self.record.comments.clear()
                self.ran.clear()
                loop_breaker.reset()
                pool.clear_deferred()
                usage_limit.record_path().unlink(missing_ok=True)
                labels, kind, run = self.cases()[agent]
                self.gh = FakeGh(labels)
                if agent not in ("implementer", "builder", "rebaser"):  # those charge their own attempt
                    self.assertTrue(budget.allow(R, N, agent, "pr" if kind == "pr" else "issue"))
                with self.assertRaises(pool.UsageLimited):
                    run()
                self.assertEqual(self.ran, [agent])
                self.assertTrue(usage_limit.holds())
                self.assertEqual(self.gh.labels, set(labels))
                self.assertNotIn("needs-human", set(self.gh.label_adds) - set(labels))
                self.assertEqual(self.gh.writes, [], "no issue filed, nothing posted, nothing closed")
                record = self.record.record() or {}
                self.assertTrue(all(a.get("fault") for a in record.get("attempts") or []), record)
                self.assertTrue(record.get("attempts"), "the started run was charged, then un-charged")
                self.assertNotIn("failure", record)
                self.assertNotIn("evidence", record)

    def test_a_decision_whose_decider_hits_it_is_not_posted(self):
        self.gh = FakeGh([])
        with self.assertRaises(pool.UsageLimited):
            escalate.decide(Item(R, N), context="c", reserved="r", fallback_comment="d")
        self.assertEqual((self.gh.writes, self.gh.label_adds), ([], []))


class PausedDispatcherWorld(AgentWorld):
    """AgentWorld in the poller: a dispatcher is set, so a held pause starts no agent."""

    def setUp(self):
        super().setUp()
        self.patched("consumer.tmp_hygiene.guard_dispatch", return_value=True)
        self.dispatcher = pool.Dispatcher(1)
        self.addCleanup(self.dispatcher.drain)
        previous = pool.get_dispatcher()
        pool.set_dispatcher(self.dispatcher)
        self.addCleanup(pool.set_dispatcher, previous)

    def resume(self):
        self.clock.return_value = utc(2026, 12, 3, 20, 53)
        self.assertIsNotNone(usage_limit.take_resume())
        pool.clear_deferred()


class FailedDeployTest(PausedDispatcherWorld):
    """A failed deploy routed during a usage limit keeps its wait: with the checks gone and no failure recorded,
    the re-check after the resume found nothing left to wait for and released it as a successful deploy."""

    CHECK = ("workflow_succeeded", (R, "deploy.yml", SHA))

    def setUp(self):
        super().setUp()
        self.patched("consumer.waiting._validate_checks")  # it probes GitHub for the repo and workflow
        self.patched("consumer.waiting.check_met", return_value=waiting.FAILED)
        self.released = self.patched("consumer.deploy_gate.release_after_deploy", return_value="verified")
        self.gh = FakeGh(["waiting"])
        self.item = Item(R, N)
        self.assertTrue(waiting._write_record(self.item, None, [], deploy_gate.wait_reason(9, "main"),
                                              checks=[self.CHECK]))

    def assert_wait_kept(self):
        record = self.record.record()
        self.assertEqual((record["checks"], record["reason"]), ([self.CHECK], deploy_gate.wait_reason(9, "main")))
        self.assertNotIn("failure", record)
        self.assertEqual((self.gh.labels, self.gh.writes, self.gh.label_adds), ({"waiting"}, [], []))

    def fails_after_the_resume(self):
        self.resume()
        # a verdict with no usable proposal: a run with no verdict line waits on a fleet gap instead (no_verdict)
        self.output = result_json("no proposal\nVERDICT: OPTIONS", is_error=False)
        self.assertIn("deploy failed, needs-human", waiting._revalidate(self.item))
        record = self.record.record()
        self.assertEqual(record["failure"]["agent"], "deploy")
        self.assertNotIn("checks", record)
        self.assertEqual(self.gh.labels, {"needs-human"})
        self.released.assert_not_called()

    def test_during_a_held_pause(self):
        self.pause(timedelta(hours=2, minutes=20), utc(2026, 12, 3, 18, 30))
        self.assertIn("deferred (usage limit)", waiting._revalidate(self.item))
        self.assertEqual(self.ran, [])
        self.assert_wait_kept()
        self.fails_after_the_resume()

    def test_when_the_decider_hits_the_limit(self):
        with self.assertRaises(pool.UsageLimited):
            waiting.recheck(self.item)
        self.assertEqual(self.ran, ["decider"])
        pool.clear_deferred()
        self.assert_wait_kept()
        self.fails_after_the_resume()


class RetryCutByTheLimitTest(PausedDispatcherWorld):
    """The decider's recommended option is a retry the fleet runs itself: a limit that cuts that run short is no
    owner decision. The PR keeps the state it had and nothing marks the work as tried."""

    PROPOSAL = "proposal"

    def setUp(self):
        super().setUp()
        self.gh = FakeGh(["needs-human"])
        self.item = Item(R, N, "pr")
        self.patched("consumer.escalate._decider_proposal", return_value=self.PROPOSAL)
        self.patched("consumer.precondition.recommended_fleet_action", return_value="retry")
        pr = {"state": "OPEN", "labels": [], "headRefOid": SHA, "headRefName": "fleet/issue-7",
              "baseRefName": "main", "title": "t", "body": "Refs #7"}
        self.patched("consumer.poll.fetch_pr", return_value=pr)
        self.patched("consumer.poll._live_head", return_value=SHA)
        self.patched("consumer.poll.pr_diff_fingerprint", return_value="f")
        self.patched("consumer.waiting._pr_head_sha", return_value=None)
        self.posted = self.patched("consumer.escalate._post", return_value=True)

    def assert_nothing_asked(self):
        self.assertEqual(self.ran, ["prosecutor"])
        self.assertEqual(self.gh.labels, {"needs-human"})
        self.assertFalse([c for c in self.posted.call_args_list if "Needs a person" in c.args[1]])

    def test_fail_records_its_failure_unsettled_so_it_is_asked_again(self):
        with self.assertRaises(pool.UsageLimited):
            escalate.fail(self.item, "implementer", "ERROR", "it raised")
        self.assert_nothing_asked()
        self.assertIs((self.record.record() or {})["failure"]["settled"], False)

    def test_a_reroute_is_not_marked(self):
        failure = {"agent": "merge", "outcome": "X", "cause": "c"}
        waiting.update_record(self.item, failure=failure)
        with self.assertRaises(pool.UsageLimited):
            precondition.reroute_item(self.item, [])
        self.assert_nothing_asked()
        self.assertNotIn("rerouted", self.record.record())
        self.assertNotIn("rerouted_at_sha", self.record.record())

    def test_a_closed_blocker_is_not_used_up(self):
        self.patched("consumer.waiting.read_target", return_value={"state": "closed"})
        self.patched("consumer.waiting.is_met", return_value=True)
        with self.assertRaises(pool.UsageLimited):
            precondition.resolve(self.item, "merge", "X", detail="### Blocked by\nCondition: item(o/r#9)")
        self.assert_nothing_asked()
        self.assertFalse((self.record.record().get("stall") or {}).get("released_blockers"))


class CutOffPlannerWorld(PausedDispatcherWorld):
    """Triage answers EPIC and the planner it dispatches hits the limit."""

    def setUp(self):
        super().setUp()
        self.target = (R, N)
        self.gh = FakeGh([])
        self.outputs = {"triage": result_json("an epic\nVERDICT: EPIC", is_error=False)}
        self.patched("consumer.waiting.load_enabled_repos", return_value=[R])
        self.patched("consumer.waiting.read_target", side_effect=lambda t: {
            "state": "open", "labels": sorted(self.gh.labels), "is_pr": False})
        self.patched("consumer.waiting._gh_json", return_value={"title": "A thing", "body": "Do it.",
                                                               "default_branch": "main"})
        self.patched("consumer.poll.issue_author_trusted", return_value=(True, ""))
        self.patched("consumer.poll.check_issue_closure", return_value="NONE")
        self.patched("consumer.poll.waiting.migrate_issue", return_value=False)
        self.patched("consumer.liveness.is_liveness_issue", return_value=False)
        self.addCleanup(waiting.forget_entries)
        self.addCleanup(waiting._to_triage.clear)
        waiting.forget_entries()

    def bounded(self, args, cwd, env, timeout):
        if dispatch._is_agent_run(args):
            self.output = self.outputs.get(args[3], result_json(MESSAGE))
        elif str(args[1]).endswith("extract_verdict.py"):
            token = json.loads(Path(args[3]).read_text())["result"].rsplit("VERDICT: ", 1)[1]
            return subprocess.CompletedProcess(args, 0, token, "")
        return super().bounded(args, cwd, env, timeout)

    def idle(self):
        self.assertTrue(poll._wait_idle(self.dispatcher, 10))

    def run_resume(self):
        self.clock.return_value = utc(2026, 12, 3, 20, 53)
        with patch("consumer.waiting.recheck_all_waiting", return_value=[]), \
                patch("consumer.waiting.retry_depth_refusals", return_value=[]), \
                patch("consumer.verify.reevaluate_unjudged_items", return_value=[]), \
                patch("consumer.poll._startup_backstop_job"), \
                patch("consumer.precondition.reroute_needs_human"):
            self.assertTrue(poll.resume_after_usage_limit(self.dispatcher))
            self.idle()


class TargetReposOfACutOffPlannerTest(CutOffPlannerWorld):
    """Only triage's findings name the other repo: the planner run again after the resume is given it too."""

    OTHER = "o/elsewhere"

    def setUp(self):
        super().setUp()
        self.briefs = []
        self.outputs["triage"] = result_json(f"an epic, partly in {self.OTHER}\nVERDICT: EPIC", is_error=False)
        self.patched("consumer.epic.load_enabled_repos", return_value={R, self.OTHER})

    def bounded(self, args, cwd, env, timeout):
        if dispatch._is_agent_run(args) and args[3] == "planner":
            self.briefs.append(args[4])
        return super().bounded(args, cwd, env, timeout)

    def test_every_run_again_is_given_the_same_target_repos(self):
        self.assertEqual(waiting.enter_stateless([self.target]), [self.target])
        self.idle()
        self.run_resume()  # hits the limit again
        self.outputs["planner"] = result_json("### Milestone: one\nbody\nVERDICT: PLAN", is_error=False)
        self.clock.return_value = utc(2026, 12, 3, 21, 0)  # past the extended pause
        self.assertIsNotNone(usage_limit.take_resume())
        pool.clear_deferred()
        waiting.resume_unplanned_epics()
        self.assertEqual(self.ran, ["triage", "planner", "planner", "planner"])
        for brief in self.briefs:
            self.assertIn(f"- {self.OTHER}\n", brief)
        self.assertEqual(usage_limit.remembered_epics(), [])
        self.assertEqual(usage_limit.remembered_targets(R, N), [])


class StatelessEpicPlannerTest(CutOffPlannerWorld):
    """A stateless issue others wait on, triaged EPIC, whose planner hits the limit: it carries `epic`, so
    enter_stateless() never sends it again and no message exists for it. Its planner runs after the resume."""

    def cut_off(self):
        self.assertEqual(waiting.enter_stateless([self.target]), [self.target])
        self.idle()
        self.assertEqual(self.ran, ["triage", "planner"])
        self.assertTrue(usage_limit.holds())
        self.assertEqual(self.gh.labels, {"epic"})
        self.assertEqual(usage_limit.remembered_epics(), [self.target])
        self.ran.clear()

    def test_the_planner_runs_after_the_resume(self):
        self.cut_off()
        self.outputs["planner"] = result_json("### Milestone: one\nbody\nVERDICT: PLAN", is_error=False)
        self.run_resume()
        self.assertEqual(self.ran, ["planner"])
        self.assertEqual(self.gh.labels, {"epic", "needs-human"})
        self.assertEqual(usage_limit.remembered_epics(), [])

    def test_a_planner_that_hits_it_again_stays_remembered(self):
        self.cut_off()
        self.run_resume()
        self.assertEqual(self.ran, ["planner"])
        self.assertTrue(usage_limit.holds())
        self.assertEqual(usage_limit.remembered_epics(), [self.target])

    def test_a_poller_started_during_the_pause_keeps_it_until_the_pause_ends(self):
        self.cut_off()
        waiting.forget_entries()  # a restart: only the record in the state directory is left
        waiting.resume_unplanned_epics()
        self.assertEqual((self.ran, usage_limit.remembered_epics()), ([], [self.target]))

    def test_an_epic_that_has_a_state_by_then_is_forgotten(self):
        self.cut_off()
        self.gh.labels = {"epic", "needs-human"}
        self.run_resume()
        self.assertEqual((self.ran, usage_limit.remembered_epics()), ([], []))


class ReadyEpicPlannerTest(CutOffPlannerWorld):
    """A `ready` issue whose pre-claim re-triage answers EPIC and whose planner hits the limit: the hand-off has no
    message and claim_next_ready() skips an epic. It stays `ready` and its planner runs after the resume."""

    def setUp(self):
        super().setUp()
        self.gh = FakeGh(["ready"])
        self.patched("consumer.poll._default_branch", return_value="main")
        self.patched("consumer.closure_gaps.fetch_requeued_gaps", return_value=[])

    def cut_off(self):
        self.assertIsNone(poll.claim_next_ready(R, "transition", only=N))
        self.assertEqual(self.ran, ["triage", "planner"])
        self.assertTrue(usage_limit.holds())
        self.assertEqual(self.gh.labels, {"epic", "ready"})
        self.assertEqual(usage_limit.remembered_epics(), [self.target])
        self.ran.clear()
        pool.clear_deferred()

    def redeliver(self):
        return poll.dispatch_issue(R, N, "A thing", "Do it.", "main")

    def planned(self):
        self.outputs["planner"] = result_json("### Milestone: one\nbody\nVERDICT: PLAN", is_error=False)

    def test_the_planner_runs_after_the_resume(self):
        self.cut_off()
        self.planned()
        self.run_resume()
        self.assertEqual(self.ran, ["planner"])
        self.assertEqual(self.gh.labels, {"epic", "needs-human"})
        self.assertEqual(usage_limit.remembered_epics(), [])

    def test_a_poller_started_after_the_pause_runs_it(self):
        self.cut_off()
        self.planned()
        self.clock.return_value = utc(2026, 12, 3, 20, 53)
        waiting.resume_unplanned_epics()
        self.assertEqual(self.ran, ["planner"])
        self.assertEqual(self.gh.labels, {"epic", "needs-human"})

    def test_a_planner_that_hits_it_again_stays_remembered(self):
        self.cut_off()
        self.run_resume()
        self.assertEqual(self.ran, ["planner"])
        self.assertEqual(self.gh.labels, {"epic", "ready"})
        self.assertEqual(usage_limit.remembered_epics(), [self.target])

    def test_a_redelivered_message_leaves_the_planner_to_the_record(self):
        self.cut_off()
        self.clock.return_value = utc(2026, 12, 3, 20, 53)
        self.assertIn("usage limit", self.redeliver())
        self.assertEqual(self.ran, [])

    def test_a_triage_that_hits_it_remembers_no_planner(self):
        self.outputs["triage"] = result_json(MESSAGE)
        self.assertIsNone(poll.claim_next_ready(R, "transition", only=N))
        self.assertEqual((self.ran, self.gh.labels), (["triage"], {"ready"}))
        self.assertEqual(usage_limit.remembered_epics(), [])


class AnsweredEpicPlannerTest(CutOffPlannerWorld):
    """A `needs-human` issue holding an unacted owner answer, released at startup: triage answers EPIC and the planner
    hits the limit. Later release passes skip an epic and no message exists, so the planner runs from the record."""

    WAIT = (R, 99)

    def setUp(self):
        super().setUp()
        self.gh = FakeGh(["needs-human"])
        self.item = Item(R, N)
        info = {"title": "A thing", "body": "Do it.", "default_branch": "main"}
        self.patched("consumer.waiting._gh_json", side_effect=lambda repo, args: (
            [{"number": N, "labels": [{"name": n} for n in sorted(self.gh.labels)]}]
            if args[:2] == ["issue", "list"] else info))
        self.patched("consumer.poll.load_enabled_repos", return_value=[R])
        self.patched("consumer.poll._issue_row", return_value=info)
        self.patched("consumer.owner_comments.item_answers", return_value=[
            {"body": "Split it up.", "at": "2026-12-03T17:00:00+00:00", "option": None}])

    def release_entry(self):
        return [a for a in (self.record.record() or {}).get("attempts") or []
                if a.get("release") == poll.ANSWER_RELEASE_KEY]

    def cut_off(self):
        self.assertEqual(poll._release_answered_items(), [])
        self.assertEqual(self.ran, ["triage", "planner"])
        self.assertTrue(usage_limit.holds())
        self.assertEqual(self.gh.labels, {"epic", "needs-human"})
        self.assertEqual(usage_limit.remembered_epics(), [self.target])
        self.assertNotIn("done", self.release_entry()[0])
        self.ran.clear()
        pool.clear_deferred()

    def planned(self):
        self.outputs["planner"] = result_json("### Milestone: one\nbody\nVERDICT: PLAN", is_error=False)

    def assert_planned_once(self):
        self.assertEqual(self.ran, ["planner"])
        self.assertEqual(self.gh.labels, {"epic", "needs-human"})
        self.assertEqual(usage_limit.remembered_epics(), [])
        self.assertTrue(self.release_entry()[0].get("done"))
        self.assertEqual(poll._release_answered_items(), [])
        self.assertEqual(self.ran, ["planner"])

    def test_the_planner_runs_after_the_resume(self):
        self.cut_off()
        self.planned()
        self.run_resume()
        self.assert_planned_once()

    def test_a_poller_restarted_during_the_pause_still_runs_it(self):
        self.cut_off()
        waiting.forget_entries()  # a restart: only the records on disk and on GitHub are left
        restarted = pool.Dispatcher(1)
        self.addCleanup(restarted.drain)
        pool.set_dispatcher(restarted)
        self.dispatcher = restarted
        waiting.resume_unplanned_epics()  # the new poller's startup passes, while the pause holds
        self.assertEqual(poll._release_answered_items(), [])
        self.assertEqual((self.ran, usage_limit.remembered_epics()), ([], [self.target]))
        self.planned()
        self.run_resume()
        self.assert_planned_once()

    def test_a_poller_started_after_the_pause_runs_it(self):
        self.cut_off()
        self.planned()
        self.clock.return_value = utc(2026, 12, 3, 20, 53)
        waiting.resume_unplanned_epics()
        self.assert_planned_once()

    def test_a_planner_that_hits_it_again_stays_remembered(self):
        self.cut_off()
        self.run_resume()
        self.assertEqual(self.ran, ["planner"])
        self.assertTrue(usage_limit.holds())
        self.assertEqual(usage_limit.remembered_epics(), [self.target])
        self.ran.clear()
        self.planned()
        self.clock.return_value = utc(2026, 12, 3, 21, 0)  # past the extended pause
        self.assertIsNotNone(usage_limit.take_resume())
        pool.clear_deferred()
        waiting.resume_unplanned_epics()
        self.assert_planned_once()

    def test_the_waits_the_answer_superseded_do_not_come_back(self):
        self.assertTrue(waiting._write_record(self.item, None, [self.WAIT], "old wait"))
        with patch("consumer.waiting.open_waits", return_value=[]):
            self.cut_off()
        self.assertEqual(self.record.record()["targets"], [self.WAIT])
        self.planned()
        self.run_resume()
        self.assertEqual(self.record.record().get("targets", []), [])

    def test_an_epic_that_moved_on_is_forgotten(self):
        self.cut_off()
        self.gh.labels = {"epic", "waiting"}
        self.run_resume()
        self.assertEqual((self.ran, usage_limit.remembered_epics()), ([], []))
        self.assertEqual(usage_limit.load().get("answered", []), [])


class LoopBreakerDeciderTest(PausedDispatcherWorld):
    """The loop breaker's decider hits the limit: the item is not parked, keeps the state it was claimed from and is
    handled after the resume."""

    BODY = "### Done-when\n- [ ] Add the function and its unit test"

    def setUp(self):
        super().setUp()
        self.patched("consumer.escalate.item_context", return_value="c")

    def fill(self, kind, head):
        for _ in range(loop_breaker.MAX_DISPATCHES):
            loop_breaker.count(R, N, kind, head)

    def dispatch(self):
        with patch("consumer.liveness.is_liveness_issue", return_value=False), \
                patch("consumer.closure_gaps.fetch_requeued_gaps", return_value=["gap"]), \
                patch("consumer.live_done_when.needs_live_retriage", return_value=False):
            try:
                return poll.dispatch_issue(R, N, "A thing", self.BODY, "main", handoff=False)
            finally:  # the write back to `ready` hands the issue off in the pool: let that finish first
                self.assertTrue(poll._wait_idle(self.dispatcher, 10))

    def test_a_looped_issue_goes_back_to_ready_and_is_parked_after_the_resume(self):
        self.gh = FakeGh(["ready"])
        self.fill("issue", hashlib.sha256(self.BODY.encode()).hexdigest()[:12])
        with self.assertRaises(pool.UsageLimited):
            self.dispatch()
        self.assertEqual(self.ran, ["decider"])
        self.assertTrue(usage_limit.holds())
        self.assertEqual(self.gh.labels, {"ready"})
        self.assertEqual(self.gh.writes, [])
        self.assertNotIn("failure", self.record.record() or {})
        self.resume()
        self.ran.clear()
        # a verdict with no usable proposal: a run with no verdict line waits on a fleet gap instead (no_verdict)
        self.output = result_json("no proposal\nVERDICT: OPTIONS", is_error=False)
        self.assertTrue(self.dispatch().startswith("LOOP:"))
        self.assertEqual(self.ran, ["decider"])
        self.assertEqual(self.gh.labels, {"needs-human"})
        self.assertEqual(self.record.record()["failure"]["agent"], "loop-breaker")

    def dispatch_pr(self):
        pr = {"state": "OPEN", "labels": [], "headRefOid": SHA, "headRefName": "b", "title": "t", "body": ""}
        with patch("consumer.poll.fetch_pr", return_value=pr):
            return poll.dispatch_pr(R, N, SHA, "b", "t", "", "main")

    def test_a_looped_pr_is_remembered(self):
        self.gh = FakeGh([])
        self.fill("pr", SHA)
        with self.assertRaises(pool.UsageLimited):
            self.dispatch_pr()
        self.assertEqual((self.gh.labels, self.gh.label_adds), (set(), []))
        self.assertEqual(usage_limit.load()["prs"], [[R, N]])

    def test_a_loop_found_on_a_recorded_recheck_is_remembered(self):
        self.gh = FakeGh([])
        for _ in range(loop_breaker.MAX_DISPATCHES - 1):
            loop_breaker.count(R, N, "pr", SHA)
        pending = (R, N, SHA, "b", "t", "", "main", "webhook", False)
        with patch("consumer.poll._dispatch_pr", return_value=None), \
                patch("consumer.poll._take_recheck", side_effect=[None, pending]), \
                patch("consumer.poll._stateless_open", return_value=True):
            self.dispatch_pr()
        self.assertEqual(self.ran, ["decider"])
        self.assertTrue(pool.deferred_on_this_thread())
        self.assertEqual((self.gh.labels, self.gh.label_adds), (set(), []))
        self.assertEqual(usage_limit.load()["prs"], [[R, N]])


class RefusedWaitDuringAPauseTest(PausedDispatcherWorld):
    """A refused wait needs no decider (it waits on the fleet's fault gap), so a pause holds up neither it nor the
    rest of the startup re-check."""

    def test_the_later_items_are_still_rechecked(self):
        self.pause(timedelta(hours=1), utc(2026, 12, 3, 18, 30))
        self.gh = FakeGh(["waiting"])
        self.patched("consumer.waiting.load_enabled_repos", return_value=[R])
        self.patched("consumer.waiting._open_waiting", return_value=[(N, []), (N + 1, [])])
        find = waiting.find_record
        self.patched("consumer.waiting.find_record", side_effect=lambda item: (
            find(item) if item.number == N else (1, {"targets": [(R, 2)]})))
        recheck = self.patched("consumer.waiting.recheck", return_value="released to ready")
        fault = self.patched("consumer.retry.fault", return_value=True)
        out = waiting.recheck_all_waiting()
        self.assertTrue(out[0].startswith(f"{R}#{N}: refused"), out)
        self.assertEqual(out[1:], [f"{R}#{N + 1}: released to ready"])
        fault.assert_called_once()
        recheck.assert_called_once_with(Item(R, N + 1))
        self.assertEqual((self.ran, self.gh.label_adds), ([], []))
        self.assertIsNone(self.record.record())
        self.assertFalse(pool.deferred_on_this_thread())


class EpicOwnerCommentTest(AgentWorld):
    """An owner comment on a `needs-human` epic whose milestones are all met runs the closer on it. No re-check runs
    such an epic, so a usage limit must leave the comment queued: it is redelivered on resume."""

    def setUp(self):
        super().setUp()
        self.patched("consumer.tmp_hygiene.guard_dispatch", return_value=True)
        self.patched("consumer.poll.load_enabled_repos", return_value=["owner/repo"])
        self.patched("consumer.poll.fleet_bot_login", return_value="fleet-bot")
        self.patched("consumer.poll.has_milestones", return_value=True)
        self.patched("consumer.waiting.find_record", return_value=(1, {"targets": [("owner/repo", 7)]}))
        self.patched("consumer.waiting.is_met", return_value=True)
        self.patched("consumer.epic.closer_inputs", return_value="inputs")
        self.logged = self.patched("consumer.poll.log")
        self.gh = FakeGh(["epic", "needs-human"])
        self.dispatcher = pool.Dispatcher(1)
        self.addCleanup(self.dispatcher.drain)
        previous = pool.get_dispatcher()
        pool.set_dispatcher(self.dispatcher)
        self.addCleanup(pool.set_dispatcher, previous)
        body = comment_body(labels=("epic", "needs-human"), text="Approved")
        self.message = {"MessageId": "m", "ReceiptHandle": "r", "Body": body,
                        "MessageAttributes": attrs("issue_comment", sign(body))}
        self.source = MagicMock(secret=SECRET)

    def assert_left_queued(self):
        self.source.delete.assert_not_called()
        self.assertEqual(self.dispatcher.deferred_messages, [(self.source, self.message)])
        self.assertEqual(self.gh.labels, {"epic", "needs-human"})
        self.assertEqual((self.gh.writes, self.gh.label_adds), ([], []))
        outcomes = [c.args[0] for c in self.logged.call_args_list if "closure check:" in c.args[0]]
        self.assertEqual(len(outcomes), 1, outcomes)
        self.assertIn("usage limit", outcomes[0])
        self.assertNotIn("draining", outcomes[0])

    def resume_and_redeliver(self):
        """The poller resumes after the reset and the source redelivers what it released."""
        self.clock.return_value = utc(2026, 12, 3, 20, 53)
        self.output = result_json("not yet\nVERDICT: UNVERIFIED", is_error=False)
        self.ran.clear()
        with patch("consumer.poll._usage_limit_resume_job"):
            self.assertTrue(poll.resume_after_usage_limit(self.dispatcher))
        self.source.release.assert_called_once_with(self.message)
        with patch("consumer.closure._cannot_verify", return_value="parked"):
            poll._handle(self.source, self.message)
        self.assertEqual(self.ran, ["closer"])
        self.source.delete.assert_called_once_with(self.message)

    def test_a_comment_during_a_pause_runs_the_closer_after_the_resume(self):
        self.pause(timedelta(hours=2, minutes=20), utc(2026, 12, 3, 18, 30))
        poll._handle(self.source, self.message)
        self.assertEqual(self.ran, [])
        self.assert_left_queued()
        self.resume_and_redeliver()

    def test_a_closer_that_hits_the_limit_on_the_comment_runs_again_after_the_resume(self):
        poll._handle(self.source, self.message)
        self.assertEqual(self.ran, ["closer"])
        self.assertTrue(usage_limit.holds())
        self.assert_left_queued()
        self.resume_and_redeliver()

    def test_the_other_callers_see_a_closer_that_did_not_run_and_defer_nothing(self):
        self.pause(timedelta(hours=1), utc(2026, 12, 3, 18, 30))
        outcome = epic.run_epic_closure("owner/repo", 5)
        self.assertEqual(outcome, epic.CLOSURE_USAGE_LIMITED)
        self.assertFalse(epic.closure_ran(outcome))
        self.assertFalse(pool.deferred_on_this_thread())


class RestoredStateTest(StateDir):
    def test_a_released_pr_wait_is_put_back(self):
        from consumer.test_waiting import FakeGitHub

        item = Item(R, 3, "pr")
        with FakeGitHub({(R, 3): {"labels": ["waiting"], "targets": [(R, 2)], "reason": "why"}}) as gh, \
                patch("consumer.poll.redispatch_pr", side_effect=pool.UsageLimited("paused")):
            self.assertIn("usage limit", waiting._release_pr(item, "wait re-check"))
        self.assertEqual(gh.issues[(R, 3)]["labels"], ["waiting"])
        self.assertEqual(gh.issues[(R, 3)]["targets"], [(R, 2)])

    def test_waits_an_owner_answer_superseded_stand_until_triage_runs(self):
        written = []
        before = {"targets": [(R, 2)], "reason": "why"}
        with patch("consumer.waiting.find_record", return_value=(1, {"choice": {"option": "a"}})), \
                patch("consumer.waiting._write_record",
                      side_effect=lambda i, c, t, r, **e: written.append((t, r, e)) or True):
            waiting.restore_waits(Item(R, 3), before)
        self.assertEqual(written, [([(R, 2)], "why", {"choice": {"option": "a"}})])

    def test_a_dispatch_during_the_pause_claims_nothing(self):
        self.pause()
        with patch("consumer.poll.claim_ready_issue") as claim, \
                patch("consumer.liveness.is_liveness_issue", return_value=False), \
                patch("consumer.closure_gaps.fetch_requeued_gaps", return_value=["gap"]), \
                patch("consumer.live_done_when.needs_live_retriage", return_value=False):
            with self.assertRaises(pool.UsageLimited):
                poll.dispatch_issue(R, N, "A thing", "Do it.", "main")
        claim.assert_not_called()


# ------------------------------------------------------------------ the owner's decision

class OwnerDecisionTest(StateDir):
    def setUp(self):
        super().setUp()
        self.calls = []
        self.state = {"state": "OPEN", "closedAt": None}
        self.filed = self.patched("consumer.capability_gap.file_capability_gap", return_value=42)
        self.moved = self.patched("consumer.escalate.transition", return_value=True)
        self.closed = self.patched("consumer.transition.transition", return_value=True)
        self.posted = self.patched("consumer.escalate.post_issue_comment", return_value=True)
        self.decider = self.patched("consumer.decision.post_decision_proposal")
        self.patched("consumer.usage_limit._gh", side_effect=self.gh)

    def gh(self, args, repo=None):
        self.calls.append(args)
        return subprocess.CompletedProcess(args, 0, json.dumps(self.state), "")

    def hit(self, when, reset_in=timedelta(hours=1)):
        usage_limit.record_hit(usage_limit.Limit(MESSAGE, when + reset_in), when)

    def verbs(self):
        return [c[1] for c in self.calls]

    def test_hits_on_three_days_within_seven_open_one_decision_and_a_further_hit_reuses_it(self):
        self.hit(utc(2026, 12, 1, 10))
        self.hit(utc(2026, 12, 1, 15))  # the same day
        self.hit(utc(2026, 12, 3, 10))
        self.filed.assert_not_called()
        self.hit(utc(2026, 12, 5, 10))
        self.filed.assert_called_once()
        self.assertEqual(self.filed.call_args.args[0], usage_limit.DECISION_TITLE)
        asked = parse_decision_options(self.posted.call_args.args[2])
        self.decider.assert_not_called()
        self.assertEqual([o.name for o in asked.options],
                         ["Upgrade the plan", "Lower `FLEET_MAX_CONCURRENCY`", "Accept the pauses"])
        self.moved.assert_called_once_with(Item(usage_limit_fleet(), 42), "needs-human")
        self.calls.clear()
        self.hit(utc(2026, 12, 6, 10))
        self.filed.assert_called_once()
        self.assertEqual(self.verbs(), ["view", "edit"])
        self.moved.assert_called_once()

    def test_days_more_than_a_week_apart_do_not_count(self):
        for day in (1, 5, 12):
            self.hit(utc(2026, 12, day, 10))
        self.filed.assert_not_called()

    def test_one_pause_longer_than_six_hours_asks(self):
        self.hit(utc(2026, 12, 1, 10), timedelta(hours=5))
        self.filed.assert_not_called()
        self.hit(utc(2026, 12, 2, 10), timedelta(hours=7))
        self.filed.assert_called_once()

    def test_a_held_pause_moved_past_six_hours_by_another_run_asks(self):
        """A concurrent run of the same moment is no new hit, but the reset it states can make the pause a long one."""
        now = utc(2026, 12, 3, 10)
        for first in (usage_limit.Limit("API Error: 429 rate_limit_error", None),  # the 30-minute fallback
                      usage_limit.Limit(MESSAGE, now + timedelta(hours=1))):  # a short stated reset
            with self.subTest(first=first):
                usage_limit.record_path().unlink(missing_ok=True)
                self.filed.reset_mock()
                usage_limit.record_hit(first, now)
                self.filed.assert_not_called()
                self.hit(now + timedelta(seconds=5), timedelta(hours=20))
                self.filed.assert_called_once()
                self.assertIn("longer than 6 hours", self.filed.call_args.args[1])
                self.assertEqual(usage_limit.load()["decision"], {"number": 42, "asked": True})
                self.assertEqual(len(usage_limit.load()["hits"]), 1)
                self.calls.clear()
                self.hit(now + timedelta(seconds=10), timedelta(hours=1))  # the reset does not move: nothing to ask
                self.assertEqual(self.calls, [])

    def test_a_closed_decision_is_reopened_only_for_what_happened_since(self):
        for day in (1, 2, 3):
            self.hit(utc(2026, 12, day, 10))
        self.state = {"state": "CLOSED", "closedAt": "2026-12-03T12:00:00Z"}
        self.calls.clear()
        self.hit(utc(2026, 12, 4, 10))
        self.hit(utc(2026, 12, 5, 10))
        self.assertEqual(set(self.verbs()), {"view"})
        self.hit(utc(2026, 12, 6, 10))
        self.assertIn("reopen", self.verbs())
        self.filed.assert_called_once()

    def test_a_failed_filing_is_retried(self):
        self.filed.return_value = None
        for day in (1, 2, 3):
            self.hit(utc(2026, 12, day, 10))
        self.filed.return_value = 42
        usage_limit.retry_ask(utc(2026, 12, 3, 10, 5))
        self.assertEqual(self.filed.call_count, 1)
        usage_limit.retry_ask(utc(2026, 12, 3, 10, 20))
        self.assertEqual(usage_limit.load()["decision"], {"number": 42, "asked": True})

    def test_nothing_is_labelled_when_the_question_cannot_be_posted(self):
        self.posted.return_value = False
        for day in (1, 2, 3):
            self.hit(utc(2026, 12, day, 10))
        self.moved.assert_not_called()
        self.assertIn("ask_pending", usage_limit.load())

    def test_the_decision_issue_is_never_triaged(self):
        with patch("consumer.waiting.migrate_issue", return_value=False), \
                patch("consumer.poll._is_waiting", return_value=False), \
                patch("consumer.poll.check_ready_for_triage") as triaged:
            outcome = poll.dispatch_issue_triage(usage_limit_fleet(), 42, usage_limit.DECISION_TITLE, "b", "main")
        self.assertTrue(outcome.startswith("SKIPPED"))
        triaged.assert_not_called()

    def test_the_owners_answer_closes_the_decision_issue_without_an_agent(self):
        repo = usage_limit_fleet()
        chosen = parse_decision_options(usage_limit._decision_comment()).options[2]
        with patch("consumer.poll._resolved_choice", return_value=(chosen, "Accept the pauses")), \
                patch("consumer.poll.check_ready_for_triage") as triaged:
            outcome = poll.retriage_parked_issue(repo, 42, usage_limit.DECISION_TITLE, "b", "main", "t")
        self.assertIn("closed", outcome)
        self.assertEqual(self.verbs(), ["comment"])
        self.closed.assert_called_once_with(Item(repo, 42), CLOSED)
        triaged.assert_not_called()

    def test_a_reply_choosing_nothing_leaves_the_decision_with_the_owner(self):
        with patch("consumer.poll._resolved_choice", return_value=None), \
                patch("consumer.poll.check_ready_for_triage") as triaged:
            poll.retriage_parked_issue(usage_limit_fleet(), 42, usage_limit.DECISION_TITLE, "b", "main", "t")
        self.assertEqual(self.calls, [])
        self.closed.assert_not_called()
        triaged.assert_not_called()


def usage_limit_fleet():
    from consumer.capability_gap import FLEET_REPO

    return FLEET_REPO


if __name__ == "__main__":
    unittest.main()
