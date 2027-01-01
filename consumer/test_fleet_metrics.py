"""fleet-metrics.json: the hourly file of what only the fleet host knows (consumer/fleet_metrics.py), and the event log
(consumer/fleet_events.py) it is built from."""
from __future__ import annotations

import builtins
import json
import os
import subprocess
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from consumer import config, dispatch, fleet_events, fleet_metrics, no_verdict, pool, run_item, usage, usage_limit
from consumer.transition import Item

NOW = datetime(2026, 12, 6, 10, 30, tzinfo=UTC)
HOUR = datetime(2026, 12, 6, 10, 0, tzinfo=UTC)
REPO = "o/r"
ALL_EVENT_PARTS = ["item_usage", "pauses", "runs", "stages"]  # what losing the event log names


def at(hours_ago: float, base: datetime = NOW) -> datetime:
    return base - timedelta(hours=hours_ago)


class MetricsCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        env = patch.dict(os.environ, {"FLEET_STATE_DIR": str(self.dir / "state")})
        env.start()
        self.addCleanup(env.stop)
        self.configured = replace(config.get(), dashboard_bucket="zz-dashboard", state_dir=self.dir / "state")
        for target, kw in (("consumer.config.get", {"return_value": self.configured}),
                           ("consumer.fleet_metrics._s3_client", {})):
            p = patch(target, **kw)
            mock = p.start()
            self.addCleanup(p.stop)
            if target.endswith("_s3_client"):
                self.s3 = MagicMock()
                mock.return_value = self.s3
        fleet_metrics._last_attempt = None
        self.addCleanup(setattr, fleet_metrics, "_last_attempt", None)

    def usage_line(self, hours_ago: float, agent="closer", models=("claude-sonnet-5",), cost=0.5, has_usage=True):
        return json.dumps({"timestamp": fleet_events.iso(at(hours_ago)), "agent": agent, "has_usage": has_usage,
                           "models": list(models), "cost_usd": cost, "input_tokens": 10, "output_tokens": 20,
                           "cache_read_tokens": 30, "cache_creation_tokens": 40, "turns": 3, "duration_ms": 9,
                           "is_error": False, "effort": "high"})

    def write_usage(self, *lines: str):
        path = self.configured.state_dir / "usage.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + "\n")

    def published(self) -> list[dict]:
        return [json.loads(c.kwargs["Body"]) for c in self.s3.put_object.call_args_list]

    @staticmethod
    def bucket(doc: dict, hour: datetime) -> dict:
        return next(b for b in doc["buckets"] if b["hour"] == fleet_events.iso(hour))


class BuildTest(MetricsCase):
    def test_one_bucket_per_hour_of_thirty_days_ending_with_the_hour_in_progress(self):
        doc = fleet_metrics.build(NOW)
        hours = [b["hour"] for b in doc["buckets"]]
        self.assertEqual(len(hours), 30 * 24 + 1)
        self.assertEqual(hours[-1], "2026-12-06T10:00:00Z")
        self.assertEqual(hours[0], "2026-11-06T10:00:00Z")
        self.assertEqual(hours, sorted(hours))
        self.assertEqual((doc["generated_at"], doc["window_days"], doc["skipped"]), ("2026-12-06T10:30:00Z", 30, 0))

    def test_agent_runs_are_counted_by_agent_and_outcome_in_their_hour(self):
        for hours_ago, agent, outcome in ((0.1, "closer", "verdict"), (0.2, "closer", "verdict"),
                                          (0.3, "closer", "no_verdict"), (0.4, "closer", "retried"),
                                          (0.4, "triage", "interrupted"), (1.2, "triage", "verdict")):
            fleet_events.record("run", at(hours_ago), agent=agent, outcome=outcome)
        doc = fleet_metrics.build(NOW)
        self.assertEqual(self.bucket(doc, HOUR)["runs"], {
            "closer": {"verdict": 2, "no_verdict": 1, "interrupted": 0, "retried": 1},
            "triage": {"verdict": 0, "no_verdict": 0, "interrupted": 1, "retried": 0}})
        self.assertEqual(self.bucket(doc, HOUR - timedelta(hours=1))["runs"], {
            "triage": {"verdict": 1, "no_verdict": 0, "interrupted": 0, "retried": 0}})

    def test_pauses_carry_start_end_and_reason_and_an_open_one_has_no_end(self):
        fleet_events.record("pause_start", at(5), reason="claude_usage_limit")
        fleet_events.record("pause_end", at(3), reason="claude_usage_limit")
        fleet_events.record("pause_start", at(4), reason="github_rate_limit")
        fleet_events.record("pause_end", at(3.9), reason="github_rate_limit")
        fleet_events.record("pause_start", at(1), reason="claude_usage_limit")
        doc = fleet_metrics.build(NOW)
        pauses = [p for b in doc["buckets"] for p in b["pauses"]]
        self.assertEqual(pauses, [
            {"reason": "claude_usage_limit", "start": "2026-12-06T05:30:00Z", "end": "2026-12-06T07:30:00Z"},
            {"reason": "github_rate_limit", "start": "2026-12-06T06:30:00Z", "end": "2026-12-06T06:36:00Z"},
            {"reason": "claude_usage_limit", "start": "2026-12-06T09:30:00Z", "end": None}])
        self.assertEqual(len(self.bucket(doc, HOUR - timedelta(hours=1))["pauses"]), 1)

    def test_a_pause_start_while_one_is_open_ends_the_earlier_one(self):
        fleet_events.record("pause_start", at(5), reason="claude_usage_limit")
        fleet_events.record("pause_start", at(2), reason="claude_usage_limit")
        fleet_events.record("pause_end", at(1), reason="claude_usage_limit")
        pauses = [p for b in fleet_metrics.build(NOW)["buckets"] for p in b["pauses"]]
        self.assertEqual([(p["start"], p["end"]) for p in pauses], [
            ("2026-12-06T05:30:00Z", "2026-12-06T08:30:00Z"), ("2026-12-06T08:30:00Z", "2026-12-06T09:30:00Z")])

    def test_stages_come_from_the_fleets_own_transitions(self):
        repo = REPO
        fleet_events.record("stage", at(10), repo=repo, number=7, item_kind="issue", stage="triaged")
        for hours_ago, state in ((9, "ready"), (8, "fleet-in-progress"), (7, "waiting"), (7, "waiting"), (6, "ready"),
                                 (5, "fleet-in-progress"), (4, "closed")):
            fleet_events.record("state", at(hours_ago), repo=repo, number=7, item_kind="issue", state=state)
        fleet_events.record("stage", at(3), repo=repo, number=7, item_kind="issue", stage="pr_opened", pr=70)
        fleet_events.record("stage", at(2), repo=repo, number=70, item_kind="pr", stage="merged")
        stages = [(s["stage"], s["kind"], s["number"], s.get("pr"))
                  for b in fleet_metrics.build(NOW)["buckets"] for s in b["stages"]]
        self.assertEqual(stages, [
            ("triaged", "issue", 7, None), ("claimed", "issue", 7, None), ("waiting_started", "issue", 7, None),
            ("waiting_ended", "issue", 7, None), ("claimed", "issue", 7, None), ("closed", "issue", 7, None),
            ("pr_opened", "issue", 7, 70), ("merged", "pr", 70, None)])

    def test_usage_is_summed_by_agent_and_model_within_the_hour(self):
        self.write_usage(self.usage_line(0.1), self.usage_line(0.2, cost=0.25),
                         self.usage_line(0.2, agent="triage", models=("a", "b")),
                         self.usage_line(0.3, has_usage=False), self.usage_line(2))
        doc = fleet_metrics.build(NOW)
        self.assertEqual(self.bucket(doc, HOUR)["usage"], {
            "closer": {"claude-sonnet-5": {"runs": 2, "cost_usd": 0.75, "input_tokens": 20, "output_tokens": 40,
                                           "cache_read_tokens": 60, "cache_creation_tokens": 80}},
            "triage": {"a+b": {"runs": 1, "cost_usd": 0.5, "input_tokens": 10, "output_tokens": 20,
                               "cache_read_tokens": 30, "cache_creation_tokens": 40}}})
        self.assertEqual(self.bucket(doc, HOUR - timedelta(hours=2))["usage"]["closer"]["claude-sonnet-5"]["runs"], 1)

    def test_verdict_lines_in_the_usage_log_are_not_counted_as_unreadable(self):
        self.write_usage(self.usage_line(0.1))
        self.assertTrue(usage.record_verdict("/out/run.json", "BROKEN", now=at(0.05)))
        self.assertTrue(usage.record_verdict("/out/run2.json", None, now=at(0.04)))
        doc = fleet_metrics.build(NOW)
        self.assertEqual(doc["skipped"], 0)
        self.assertEqual(self.bucket(doc, HOUR)["usage"]["closer"]["claude-sonnet-5"]["runs"], 1)

    def test_non_finite_numbers_in_the_usage_log_leave_valid_json(self):
        bad = json.loads(self.usage_line(0.1))
        bad.update(cost_usd=float("nan"), input_tokens=float("inf"), output_tokens=-float("inf"))
        raw = json.dumps(bad)  # json.dumps writes NaN / Infinity, as the usage log may hold
        huge = self.usage_line(0.2).replace('"input_tokens": 10', '"input_tokens": 1e999').replace(
            '"cost_usd": 0.5', '"cost_usd": 1e999')
        self.write_usage(raw, huge, self.usage_line(0.3))
        doc = fleet_metrics.build(NOW)
        row = self.bucket(doc, HOUR)["usage"]["closer"]["claude-sonnet-5"]
        self.assertEqual(row["runs"], 3)
        self.assertEqual((row["cost_usd"], row["input_tokens"], row["output_tokens"]), (0.5, 10, 40))
        json.loads(json.dumps(doc, allow_nan=False))  # strict: raises on NaN / Infinity
        fleet_metrics.publish(NOW)
        json.loads(self.s3.put_object.call_args.kwargs["Body"], parse_constant=self.fail)

    def test_events_older_than_the_window_are_left_out(self):
        fleet_events.record("run", NOW - timedelta(days=31), agent="closer", outcome="verdict")
        self.assertEqual([b["runs"] for b in fleet_metrics.build(NOW)["buckets"] if b["runs"]], [])

    def test_the_file_holds_only_repo_names_numbers_and_what_is_listed(self):
        repo = REPO
        fleet_events.record("state", at(1), repo=repo, number=7, item_kind="issue", state="waiting", title="SECRET",
                            body="SECRET")
        fleet_events.record("run", at(1), agent="closer", outcome="verdict", output="SECRET")
        self.write_usage(self.usage_line(1))
        doc = fleet_metrics.build(NOW)
        self.assertNotIn("SECRET", json.dumps(doc))
        self.assertEqual(set(self.bucket(doc, HOUR - timedelta(hours=1))["stages"][0]),
                         {"repo", "number", "kind", "stage", "at"})

    def test_it_reads_nothing_from_github(self):
        fleet_events.record("run", at(1), agent="closer", outcome="verdict")
        with patch("subprocess.run", side_effect=AssertionError("a process was run")), \
                patch("subprocess.Popen", side_effect=AssertionError("a process was run")):
            fleet_metrics.build(NOW)
            fleet_metrics.publish(NOW)
        self.assertEqual(len(self.published()), 1)


class UnreadableRecordTest(MetricsCase):
    def test_one_unreadable_record_leaves_every_other_in_the_file_and_is_counted(self):
        day = self.configured.state_dir / "fleet-events"
        fleet_events.record("run", at(1), agent="closer", outcome="verdict")
        with open(day / f"{at(1):%Y-%m-%d}.jsonl", "a") as f:
            f.write("{not json\n[1]\n" + json.dumps({"at": "nope", "kind": "run"}) + "\n")
        fleet_events.record("run", at(1), agent="closer", outcome="no_verdict")
        (day / "2026-12-05.jsonl").mkdir()  # a file that cannot be read at all
        self.write_usage(self.usage_line(1), "not json at all", self.usage_line(1))
        doc = fleet_metrics.build(NOW)
        bucket = self.bucket(doc, HOUR - timedelta(hours=1))
        self.assertEqual(bucket["runs"]["closer"], {"verdict": 1, "no_verdict": 1, "interrupted": 0, "retried": 0})
        self.assertEqual(bucket["usage"]["closer"]["claude-sonnet-5"]["runs"], 2)
        self.assertEqual(doc["skipped"], 3 + 1 + 1)

    def test_an_unreadable_usage_log_leaves_the_event_part_complete(self):
        fleet_events.record("run", at(1), agent="closer", outcome="verdict")
        (self.configured.state_dir / "usage.jsonl").mkdir(parents=True)
        doc = fleet_metrics.build(NOW)
        self.assertEqual(self.bucket(doc, HOUR - timedelta(hours=1))["runs"]["closer"]["verdict"], 1)
        self.assertEqual(doc["skipped"], 1)

    def test_a_part_that_raises_costs_only_itself(self):
        fleet_events.record("run", at(1), agent="closer", outcome="verdict")
        fleet_events.record("pause_start", at(1), reason="claude_usage_limit")
        with patch("consumer.fleet_metrics._stages", side_effect=RuntimeError("boom")):
            doc = fleet_metrics.build(NOW)
        self.assertEqual(doc["skipped"], 1)
        self.assertEqual(self.bucket(doc, HOUR - timedelta(hours=1))["runs"]["closer"]["verdict"], 1)
        self.assertEqual(len(self.bucket(doc, HOUR - timedelta(hours=1))["pauses"]), 1)

    def test_recording_never_raises_when_the_log_cannot_be_written(self):
        blocker = self.dir / "blocker"
        blocker.write_text("a file, not a directory")
        with patch.dict(os.environ, {"FLEET_STATE_DIR": str(blocker)}):
            self.assertFalse(fleet_events.run("closer", "verdict"))
            self.assertFalse(fleet_events.stage("a/b", 1, "triaged"))
            self.assertFalse(fleet_events.state("a/b", 1, "issue", "ready"))


class UnreadablePartsTest(MetricsCase):
    def events_path(self) -> Path:
        return self.configured.state_dir / "fleet-events"

    def assert_built(self, unreadable: list[str], skipped: int) -> dict:
        doc = fleet_metrics.build(NOW)
        self.assertEqual((doc["unreadable"], doc["skipped"]), (unreadable, skipped))
        return doc

    def record_both_logs(self):
        fleet_events.record("run", at(1), agent="closer", outcome="verdict")
        self.write_usage(self.usage_line(1))

    def test_everything_readable(self):
        self.record_both_logs()
        self.assert_built([], 0)

    def test_logs_that_do_not_exist_yet(self):
        self.assert_built([], 0)

    def test_single_bad_lines_in_each_log_only_add_to_skipped(self):
        self.record_both_logs()
        with open(self.events_path() / f"{at(1):%Y-%m-%d}.jsonl", "a") as f:
            f.write("{not json\n[1]\n")
        self.write_usage(self.usage_line(1), "not json at all")
        self.assert_built([], 3)

    def test_one_unreadable_day_file(self):
        self.record_both_logs()
        (self.events_path() / "2026-12-05.jsonl").mkdir()
        doc = self.assert_built(ALL_EVENT_PARTS, 1)
        self.assertEqual(self.bucket(doc, HOUR - timedelta(hours=1))["runs"]["closer"]["verdict"], 1)

    def test_fleet_events_read_raising(self):
        self.record_both_logs()
        with patch("consumer.fleet_events.read", side_effect=OSError("no")):
            self.assert_built(ALL_EVENT_PARTS, 1)

    def test_an_event_directory_that_is_not_a_directory(self):
        self.write_usage(self.usage_line(1))
        self.events_path().write_text("")
        self.assert_built(ALL_EVENT_PARTS, 1)

    def test_an_event_directory_that_cannot_be_listed(self):
        self.record_both_logs()
        self.events_path().chmod(0)
        self.addCleanup(self.events_path().chmod, 0o755)
        if os.access(self.events_path(), os.R_OK):
            self.skipTest("this user can list any directory")
        self.assert_built(ALL_EVENT_PARTS, 1)

    def test_an_unreadable_usage_log(self):
        fleet_events.record("run", at(1), agent="closer", outcome="verdict")
        (self.configured.state_dir / "usage.jsonl").mkdir()
        self.assert_built(["closer_triggers", "item_usage", "usage"], 1)

    def test_a_part_that_raises_names_that_part(self):
        self.record_both_logs()
        for name in ("runs", "pauses", "stages", "usage", "item_usage"):
            with self.subTest(name), patch(f"consumer.fleet_metrics._{name}", side_effect=RuntimeError("no")):
                # item costs come from the usage log, so losing `usage` loses them too
                self.assert_built(["closer_triggers", "item_usage", "usage"] if name == "usage" else [name], 1)


class FailedUploadTest(MetricsCase):
    """One failed upload, or one unreadable record, leaves the poller running and the next hour's file complete."""

    def test_a_failed_upload_is_logged_and_the_next_hours_file_is_complete(self):
        fleet_events.record("run", at(1), agent="closer", outcome="verdict")
        self.s3.put_object.side_effect = [OSError("the bucket is unreachable"), None]
        with patch("consumer.fleet_metrics.log") as logged:
            self.assertFalse(fleet_metrics.publish(NOW))  # raises nothing
        self.assertIn("could not publish fleet-metrics.json", logged.call_args.args[0])
        self.assertIsNone(fleet_metrics.last_published())  # so one is due again
        fleet_events.record("run", at(0.1), agent="triage", outcome="no_verdict")  # what the next hour holds
        later = NOW + timedelta(hours=1)
        self.assertTrue(fleet_metrics.publish(later))
        doc = self.published()[-1]
        self.assertEqual(self.bucket(doc, HOUR - timedelta(hours=1))["runs"]["closer"]["verdict"], 1)  # not lost
        self.assertEqual(self.bucket(doc, HOUR)["runs"]["triage"]["no_verdict"], 1)
        self.assertEqual(doc["buckets"][-1]["hour"], "2026-12-06T11:00:00Z")
        self.assertEqual(doc["skipped"], 0)
        self.assertEqual(fleet_metrics.last_published(), later)

    def test_an_unreadable_record_and_a_failed_upload_in_the_same_hour(self):
        day = self.configured.state_dir / "fleet-events"
        fleet_events.record("run", at(1), agent="closer", outcome="verdict")
        with open(day / f"{at(1):%Y-%m-%d}.jsonl", "a") as f:
            f.write("garbage\n")
        self.s3.put_object.side_effect = [RuntimeError("denied"), None]
        self.assertFalse(fleet_metrics.publish(NOW))
        self.assertTrue(fleet_metrics.publish(NOW + timedelta(hours=1)))
        doc = self.published()[-1]
        self.assertEqual(self.bucket(doc, HOUR - timedelta(hours=1))["runs"]["closer"]["verdict"], 1)
        self.assertEqual(doc["skipped"], 1)

    def test_the_poller_goes_on_after_a_failed_upload(self):
        self.s3.put_object.side_effect = OSError("the bucket is unreachable")
        with patch("consumer.poll.time.sleep", side_effect=[None, _Stop()]), \
                patch("consumer.usage_limit.publish_status"), \
                patch("consumer.waiting.check_pass", return_value=[]) as checked, \
                patch("consumer.liveness.scan", return_value="ok") as scanned, \
                patch("consumer.poll.release_approved_bounds_prs", return_value=[]), \
                patch("consumer.fleet_metrics.threading.Thread", side_effect=_inline_thread), \
                self.assertRaises(_Stop):
            from consumer import poll
            poll._check_pass_loop()
        self.assertEqual(self.s3.put_object.call_count, 1)  # the upload was tried, and failed
        checked.assert_called_once()  # the check pass in the same turn still ran
        scanned.assert_called_once()

    def test_starting_the_publish_never_raises_and_never_waits(self):
        with patch("consumer.fleet_metrics.threading.Thread", side_effect=RuntimeError("no threads")):
            fleet_metrics.start_publish_if_due()
        started = MagicMock()
        with patch("consumer.fleet_metrics.threading.Thread", return_value=started) as thread:
            fleet_metrics.start_publish_if_due()
        thread.assert_called_once()
        self.assertTrue(thread.call_args.kwargs["daemon"])
        started.start.assert_called_once_with()  # started, not joined


class NoBucketTest(MetricsCase):
    """With no dashboard bucket the file is still written locally each hour, and S3 is left alone."""

    def setUp(self):
        super().setUp()
        self.configured = replace(self.configured, dashboard_bucket="")
        for target, kw in (("consumer.config.get", {"return_value": self.configured}),
                           ("consumer.fleet_metrics._s3_client", {})):
            p = patch(target, **kw)
            mock = p.start()
            self.addCleanup(p.stop)
        self.s3_client = mock
        self.path = self.configured.state_dir / "fleet-metrics.json"

    def generated_at(self) -> str:
        return json.loads(self.path.read_text())["generated_at"]

    def test_it_is_written_when_due_and_not_before(self):
        fleet_events.record("run", at(1), agent="closer", outcome="verdict")
        self.assertFalse(fleet_metrics.publish_if_due(NOW))  # nothing was uploaded
        doc = json.loads(self.path.read_text())
        self.assertEqual(self.bucket(doc, HOUR - timedelta(hours=1))["runs"]["closer"]["verdict"], 1)
        for minutes in (15, 30, 59):
            fleet_metrics._last_attempt = None  # a new process: the mark alone decides
            fleet_metrics.publish_if_due(NOW + timedelta(minutes=minutes))
            self.assertEqual(self.generated_at(), fleet_events.iso(NOW), minutes)
        fleet_metrics.publish_if_due(NOW + timedelta(hours=1))
        self.assertEqual(self.generated_at(), fleet_events.iso(NOW + timedelta(hours=1)))
        self.assertEqual(fleet_metrics.last_written(), NOW + timedelta(hours=1))
        self.assertIsNone(fleet_metrics.last_published())

    def test_boto3_is_not_imported_and_no_s3_client_is_made(self):
        real_import, imported = builtins.__import__, []

        def spy(name, *args, **kwargs):
            imported.append(name.split(".")[0])
            return real_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=spy):
            fleet_metrics.publish_if_due(NOW)
        self.assertTrue(self.path.is_file())
        self.assertEqual({"boto3", "botocore"} & set(imported), set())
        self.s3_client.assert_not_called()

    def test_a_failed_write_is_logged_and_tried_again_after_ten_minutes(self):
        with patch("consumer.fleet_metrics._write_local", side_effect=OSError("disk full")), \
                patch("consumer.fleet_metrics.log") as logged:
            self.assertFalse(fleet_metrics.publish_if_due(NOW))
        self.assertIn("could not keep a copy", logged.call_args.args[0])
        self.assertIsNone(fleet_metrics.last_written())
        fleet_metrics.publish_if_due(NOW + timedelta(minutes=9))
        self.assertFalse(self.path.exists())
        fleet_metrics.publish_if_due(NOW + timedelta(minutes=10))
        self.assertEqual(self.generated_at(), fleet_events.iso(NOW + timedelta(minutes=10)))


class ScheduleTest(MetricsCase):
    def test_nothing_is_uploaded_without_a_bucket(self):
        self.configured_no_bucket = replace(self.configured, dashboard_bucket="")
        with patch("consumer.config.get", return_value=self.configured_no_bucket):
            self.assertFalse(fleet_metrics.publish(NOW))
            self.assertFalse(fleet_metrics.publish_if_due(NOW))
        self.s3.put_object.assert_not_called()

    def test_it_is_published_once_an_hour(self):
        self.assertTrue(fleet_metrics.publish_if_due(NOW))
        for minutes in (15, 30, 59):
            self.assertFalse(fleet_metrics.publish_if_due(NOW + timedelta(minutes=minutes)), minutes)
        self.assertTrue(fleet_metrics.publish_if_due(NOW + timedelta(hours=1)))
        self.assertEqual(self.s3.put_object.call_count, 2)
        call = self.s3.put_object.call_args
        self.assertEqual((call.kwargs["Bucket"], call.kwargs["Key"], call.kwargs["ContentType"]),
                         ("zz-dashboard", "fleet-metrics.json", "application/json"))

    def test_a_restart_does_not_publish_again_within_the_hour(self):
        self.assertTrue(fleet_metrics.publish_if_due(NOW))
        fleet_metrics._last_attempt = None  # a new process
        self.assertFalse(fleet_metrics.publish_if_due(NOW + timedelta(minutes=20)))

    def test_a_failed_upload_is_tried_again_after_ten_minutes_not_before(self):
        self.s3.put_object.side_effect = [OSError("down"), None]
        self.assertFalse(fleet_metrics.publish_if_due(NOW))
        self.assertFalse(fleet_metrics.publish_if_due(NOW + timedelta(minutes=9)))
        self.assertEqual(self.s3.put_object.call_count, 1)
        self.assertTrue(fleet_metrics.publish_if_due(NOW + timedelta(minutes=10)))

    def test_a_local_write_does_not_stand_in_for_a_failed_upload(self):
        self.s3.put_object.side_effect = [OSError("down"), None]
        self.assertFalse(fleet_metrics.publish_if_due(NOW))
        self.assertTrue((self.configured.state_dir / "fleet-metrics.json").is_file())
        self.assertFalse((self.configured.state_dir / "fleet-metrics.published").exists())
        fleet_metrics._last_attempt = None  # a new process: the upload is still owed
        self.assertTrue(fleet_metrics.publish_if_due(NOW + timedelta(minutes=1)))
        self.assertEqual(fleet_metrics.last_published(), NOW + timedelta(minutes=1))

    def test_the_file_is_also_kept_in_the_state_directory(self):
        fleet_metrics.publish(NOW)
        kept = json.loads((self.configured.state_dir / "fleet-metrics.json").read_text())
        self.assertEqual(kept, self.published()[0])

    def test_old_day_files_are_deleted_and_recent_ones_kept(self):
        directory = self.configured.state_dir / "fleet-events"
        directory.mkdir(parents=True)
        for day in ("2026-10-01", "2026-11-04", "2026-11-05", "2026-12-06"):
            (directory / f"{day}.jsonl").write_text("")
        fleet_events.prune(NOW)
        self.assertEqual(sorted(p.stem for p in directory.glob("*.jsonl")), ["2026-11-05", "2026-12-06"])


class _Stop(Exception):
    pass


def _inline_thread(target, name=None, daemon=None):
    """A Thread that runs its target when started, on the caller's thread."""
    thread = MagicMock()
    thread.start.side_effect = target
    return thread


# ------------------------------------------------------------------ the places that record

class RunOutcomeTest(MetricsCase):
    ARGS = ["python3", "-m", "consumer.runner", "closer", "brief", None, "dir"]

    def run_with(self, content, returncode=0, raises=None, usage_limited=False):
        out = self.dir / "out.json"
        out.write_text(content)
        args = list(self.ARGS)
        args[5] = str(out)
        done = subprocess.CompletedProcess(args, returncode, "", "")
        end = patch("consumer.dispatch.usage_limit.end_of_run",
                    side_effect=pool.UsageLimited("limit") if usage_limited else None)
        with patch("consumer.dispatch._run_bounded", side_effect=raises, return_value=done), end, \
                patch("consumer.dispatch.agent_slot"), patch("consumer.dispatch._journal_agent_run"):
            try:
                dispatch.run_bounded(args)
            except (subprocess.TimeoutExpired, pool.UsageLimited):
                pass
        events, _, _ = fleet_events.read(datetime.now(UTC))
        return [(e["agent"], e["outcome"]) for e in events if e["kind"] == "run"]

    def test_a_result_ending_on_a_verdict_line_is_a_verdict(self):
        self.assertEqual(self.run_with(json.dumps({"result": "reasoning\nVERDICT: DONE"})), [("closer", "verdict")])

    def test_a_result_with_no_verdict_line_and_unreadable_output_are_no_verdict(self):
        self.assertEqual(self.run_with(json.dumps({"result": "I could not finish"})), [("closer", "no_verdict")])
        self.assertEqual(self.run_with("not json"), [("closer", "no_verdict")] * 2)
        self.assertEqual(self.run_with("", returncode=1), [("closer", "no_verdict")] * 3)

    def test_a_usage_limit_a_time_kill_and_a_memory_kill_are_interrupted(self):
        self.assertEqual(self.run_with("limit", usage_limited=True), [("closer", "interrupted")])
        timeout = subprocess.TimeoutExpired(self.ARGS, 5)
        self.assertEqual(self.run_with("", raises=timeout), [("closer", "interrupted")] * 2)
        self.assertEqual(self.run_with("", raises=dispatch.AgentMemoryExceeded(self.ARGS, 5)), [("closer", "interrupted")] * 3)

    def test_a_run_that_is_not_an_agent_is_not_noted(self):
        with patch("consumer.dispatch._run_bounded", return_value=subprocess.CompletedProcess([], 0, "", "")):
            dispatch.run_bounded(["git", "status"])
        self.assertEqual(fleet_events.read(NOW)[0], [])

    def test_the_retry_after_a_run_with_no_verdict_is_noted_as_retried(self):
        item = Item(REPO, 7)
        with patch("consumer.no_verdict._counted", return_value=({}, {}, {})), \
                patch("consumer.no_verdict._runs", return_value=0), \
                patch("consumer.waiting.update_record", return_value=True):
            routed = no_verdict.after_no_verdict(item, "triage", no_verdict.NO_VERDICT_LINE, "head", lambda: None)
        self.assertEqual(routed.action, no_verdict.RETRY)
        events, _, _ = fleet_events.read(datetime.now(UTC))
        self.assertEqual([(e["agent"], e["outcome"]) for e in events if e["kind"] == "run"], [("triage", "retried")])


class PauseRecordedTest(MetricsCase):
    def test_a_claude_pause_and_a_github_pause_each_have_a_start_and_an_end(self):
        now = datetime.now(UTC)
        with patch("consumer.usage_limit.ask_owner_if_due"), patch("consumer.usage_limit.publish_status"), \
                patch("consumer.usage_limit._github_reset", return_value=None):
            usage_limit.record_hit(usage_limit.Limit("You've hit your limit", now + timedelta(minutes=5)), now)
            usage_limit.record_hit(usage_limit.Limit("You've hit your limit", now + timedelta(minutes=9)), now)  # same pause
            usage_limit.github_limited("API rate limit exceeded", now)
            usage_limit.github_limited("API rate limit exceeded", now)  # same pause
            self.assertIsNotNone(usage_limit.take_resume(now + timedelta(hours=2)))
        events, _, _ = fleet_events.read(now)
        self.assertEqual(sorted((e["kind"], e["reason"]) for e in events if e["kind"].startswith("pause")), [
            ("pause_end", "claude_usage_limit"), ("pause_end", "github_rate_limit"),
            ("pause_start", "claude_usage_limit"), ("pause_start", "github_rate_limit")])


class TransitionRecordedTest(MetricsCase):
    def test_a_state_written_is_noted_and_a_state_refused_is_not(self):
        from consumer import transition as transition_module

        with patch("consumer.transition._write_issue", return_value=True), \
                patch("consumer.transition._has_condition", return_value=True):
            self.assertTrue(transition_module.transition(Item("a/b", 3), "waiting"))
        with patch("consumer.transition._write_issue", return_value=False), \
                patch("consumer.transition._supersede_stall"):
            self.assertFalse(transition_module.transition(Item("a/b", 4), "needs-human"))
        events, _, _ = fleet_events.read(datetime.now(UTC))
        self.assertEqual([(e["repo"], e["number"], e["state"]) for e in events if e["kind"] == "state"],
                         [("a/b", 3, "waiting")])


if __name__ == "__main__":
    unittest.main()


# ------------------------------------------------------------------ item_usage: cost per item

class ItemUsageTest(MetricsCase):
    def run_event(self, hours_ago, agent, outcome, run_id=None, repo=None, number=None):
        extra = {k: v for k, v in (("run_id", run_id), ("repo", repo), ("number", number)) if v is not None}
        fleet_events.record("run", at(hours_ago), agent=agent, outcome=outcome, **extra)

    def usage_for(self, hours_ago, run_id, cost, agent="closer", repo=None, number=None):
        rec = json.loads(self.usage_line(hours_ago, agent=agent, cost=cost))
        rec.update({k: v for k, v in (("run_id", run_id), ("repo", repo), ("number", number)) if v is not None})
        return json.dumps(rec)

    def test_runs_are_grouped_by_item_agent_and_outcome_with_their_cost(self):
        other = "o/other"
        self.write_usage(
            self.usage_for(0.5, "a1", 1.0, repo=REPO, number=7),
            self.usage_for(0.4, "a2", 0.25, repo=REPO, number=7),
            self.usage_for(0.4, "a3", 0.5, repo=REPO, number=7),
            self.usage_for(0.3, "b1", 2.0, agent="triage", repo=other, number=9),
            self.usage_for(0.3, "b2", 0.125, agent="triage", repo=other, number=9),
            self.usage_for(0.2, "b3", 0.75, agent="triage", repo=other, number=9),
            self.usage_for(0.2, "n1", 4.0),  # a run with no item
            self.usage_line(0.2, cost=8.0))  # a record from before the tags
        self.run_event(0.5, "closer", "verdict", "a1", REPO, 7)
        self.run_event(0.4, "closer", "no_verdict", "a2", REPO, 7)
        self.run_event(0.4, "closer", "no_verdict", "a3", REPO, 7)
        self.run_event(0.3, "triage", "interrupted", "b1", other, 9)
        self.run_event(0.3, "triage", "no_verdict", "b2", other, 9)
        self.run_event(0.3, "triage", "retried", "b2", other, 9)  # b2 is the run that was retried
        self.run_event(0.2, "triage", "verdict", "b3", other, 9)
        self.run_event(0.2, "closer", "verdict", "n1")
        doc = fleet_metrics.build(NOW)
        rows = self.bucket(doc, HOUR)["item_usage"]
        self.assertEqual(rows, [
            {"repo": other, "number": 9, "agent": "triage", "outcome": "interrupted", "runs": 1, "cost_usd": 2.0},
            {"repo": other, "number": 9, "agent": "triage", "outcome": "retried", "runs": 1, "cost_usd": 0.125},
            {"repo": other, "number": 9, "agent": "triage", "outcome": "verdict", "runs": 1, "cost_usd": 0.75},
            {"repo": REPO, "number": 7, "agent": "closer", "outcome": "no_verdict", "runs": 2, "cost_usd": 0.75},
            {"repo": REPO, "number": 7, "agent": "closer", "outcome": "verdict", "runs": 1, "cost_usd": 1.0},])
        # the run with no item and the old record still count in `usage`
        self.assertEqual(self.bucket(doc, HOUR)["usage"]["closer"]["claude-sonnet-5"]["cost_usd"], 13.75)
        self.assertEqual(doc["skipped"], 0)

    def test_a_bucket_with_no_tagged_run_has_no_rows_and_the_rows_carry_nothing_else(self):
        self.write_usage(self.usage_for(0.5, "a1", 1.0, repo=REPO, number=7))
        self.run_event(0.5, "closer", "verdict", "a1", REPO, 7)
        doc = fleet_metrics.build(NOW)
        self.assertEqual(self.bucket(doc, HOUR - timedelta(hours=1))["item_usage"], [])
        self.assertEqual(set(self.bucket(doc, HOUR)["item_usage"][0]), {"repo", "number", "agent", "outcome", "runs", "cost_usd"})

    def test_a_run_with_no_usage_record_counts_as_a_run_costing_nothing(self):
        self.run_event(0.5, "closer", "no_verdict", "gone", REPO, 7)
        self.assertEqual(self.bucket(fleet_metrics.build(NOW), HOUR)["item_usage"], [
            {"repo": REPO, "number": 7, "agent": "closer", "outcome": "no_verdict", "runs": 1, "cost_usd": 0.0}])

    def test_events_that_are_not_well_formed_runs_are_left_out(self):
        for number in (True, "7", 0, None):
            fleet_events.record("run", at(0.5), agent="closer", outcome="verdict", run_id="x", repo=REPO, number=number)
        fleet_events.record("run", at(0.5), agent="closer", outcome="odd", run_id="y", repo=REPO, number=7)
        fleet_events.record("run", at(0.5), agent="closer", outcome="verdict", run_id="", repo=REPO, number=7)
        self.assertEqual(self.bucket(fleet_metrics.build(NOW), HOUR)["item_usage"], [])


class RunTaggingTest(MetricsCase):
    ARGS = ["python3", "-m", "consumer.runner", "closer", "brief", None, "dir"]

    def run_agent(self, item=None, content=json.dumps({"result": "VERDICT: DONE", "total_cost_usd": 0.5,
                                                         "usage": {}, "modelUsage": {"m": {}}})):
        out = self.dir / "out.json"
        out.write_text(content)
        args = list(self.ARGS)
        args[5] = str(out)
        seen = {}

        def runner(args_, cwd, env, timeout):  # what `python -m consumer.runner` does with the env it is given
            seen["env"] = dict(env)
            with patch.dict(os.environ, env, clear=True):
                usage.record_usage("closer", out)
            return subprocess.CompletedProcess(args_, 0, "", "")

        with patch("consumer.dispatch._run_bounded", side_effect=runner), patch("consumer.dispatch.agent_slot"), \
                patch("consumer.dispatch._journal_agent_run"), patch("consumer.dispatch.usage_limit.end_of_run"), \
                patch.dict(os.environ, {"BIFFO_RUN_REPO": "stale/repo", "BIFFO_RUN_NUMBER": "99"}):
            if item:
                with run_item.working_on(*item):
                    dispatch.run_bounded(args)
            else:
                dispatch.run_bounded(args)
        events = [e for e in fleet_events.read(datetime.now(UTC))[0] if e["kind"] == "run"]
        records = [json.loads(line) for line in usage.usage_log_path().read_text().splitlines()]
        return seen["env"], events, records

    def test_the_current_item_and_one_run_id_are_on_the_usage_record_and_the_run_event(self):
        env, events, records = self.run_agent((REPO, 7))
        self.assertEqual((env["BIFFO_RUN_REPO"], env["BIFFO_RUN_NUMBER"]), (REPO, "7"))
        (event,), (record,) = events, records
        self.assertTrue(event["run_id"])
        self.assertEqual((event["repo"], event["number"], event["run_id"]), (REPO, 7, env["BIFFO_RUN_ID"]))
        self.assertEqual((record["repo"], record["number"], record["run_id"]), (REPO, 7, event["run_id"]))

    def test_a_run_with_no_item_has_a_run_id_and_no_item_even_when_the_environment_names_one(self):
        env, events, records = self.run_agent()
        (event,), (record,) = events, records
        self.assertNotIn("BIFFO_RUN_REPO", env)
        self.assertEqual(event["run_id"], record["run_id"])
        for rec in (event, record):
            self.assertNotIn("repo", rec)
            self.assertNotIn("number", rec)

    def test_two_runs_have_two_run_ids(self):
        self.run_agent((REPO, 7))
        _, events, _ = self.run_agent((REPO, 7))
        self.assertEqual(len({e["run_id"] for e in events}), 2)

    def test_the_retry_names_the_run_it_retried_and_that_run_is_counted_once_as_retried(self):
        self.run_agent((REPO, 7), content=json.dumps({"result": "no verdict here", "total_cost_usd": 0.5,
                                                       "modelUsage": {"m": {}}}))
        with patch("consumer.no_verdict._counted", return_value=({}, {}, {})), \
                patch("consumer.no_verdict._runs", return_value=0), \
                patch("consumer.waiting.update_record", return_value=True):
            no_verdict.after_no_verdict(Item(REPO, 7), "closer", no_verdict.NO_VERDICT_LINE, "head", lambda: None)
        events = [e for e in fleet_events.read(datetime.now(UTC))[0] if e["kind"] == "run"]
        self.assertEqual([e["outcome"] for e in events], ["no_verdict", "retried"])
        self.assertEqual(events[0]["run_id"], events[1]["run_id"])
        rows = self.bucket(fleet_metrics.build(datetime.now(UTC)), fleet_metrics._hour(datetime.now(UTC)))["item_usage"]
        self.assertEqual([(r["outcome"], r["runs"], r["cost_usd"]) for r in rows], [("retried", 1, 0.5)])

    def test_settle_runs_its_launch_for_its_item_and_no_longer_afterwards(self):
        seen = []
        with patch("consumer.no_verdict.held_without_a_run", return_value=None), \
                patch("consumer.no_verdict.run_timeout", return_value=5), \
                patch("consumer.no_verdict.forget_after_verdict"):
            no_verdict.settle(Item(REPO, 7), "closer", "k", lambda timeout, result: seen.append(run_item.current()) or ("DONE", ""))
        self.assertEqual((seen, run_item.current()), ([(REPO, 7)], None))
