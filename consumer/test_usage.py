import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from consumer import dispatch, run_item, runner, usage, usage_report

FIXTURE = Path(__file__).parent / "fixtures" / "claude_result_sonnet.json"
NOW = datetime(2026, 12, 6, 10, 30, 5, tzinfo=timezone.utc)


def untagged_environment(case: unittest.TestCase) -> None:
    """Runs the test without the run tag (BIFFO_RUN_*) that dispatch.run_bounded() sets inside an agent run, so a
    record built here carries no repo, number or run id whoever runs the suite."""
    tagged = {run_item.ENV_REPO, run_item.ENV_NUMBER, run_item.ENV_RUN_ID}
    patcher = mock.patch.dict(os.environ, {k: v for k, v in os.environ.items() if k not in tagged}, clear=True)
    patcher.start()
    case.addCleanup(patcher.stop)


class UsageRecord(unittest.TestCase):
    def setUp(self):
        untagged_environment(self)
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)

    def test_real_output_file_every_field(self):
        log = self.tmp / "state" / "usage.jsonl"
        self.assertTrue(usage.record_usage("prosecutor", FIXTURE, log, NOW))
        lines = log.read_text().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0]), {
            "timestamp": "2026-12-06T10:30:05Z", "agent": "prosecutor", "effort": "high",
            "output_path": str(FIXTURE.resolve()), "has_usage": True, "verdict": "no verdict",
            "models": ["claude-haiku-4-5-20251001", "claude-sonnet-5"],
            "cost_usd": 1.0433716000000004, "input_tokens": 118, "output_tokens": 12008,
            "cache_read_tokens": 3262683, "cache_creation_tokens": 67257,
            "turns": 59, "duration_ms": 2485191, "is_error": False})

    def test_appends_one_line_per_run(self):
        log = self.tmp / "usage.jsonl"
        usage.record_usage("a", FIXTURE, log, NOW)
        usage.record_usage("b", FIXTURE, log, NOW)
        self.assertEqual(len(log.read_text().splitlines()), 2)

    def test_empty_and_non_json_output_are_marked_no_usage(self):
        for name, content in (("empty", ""), ("text", "Error: boom\n"), ("list", "[1]")):
            out = self.tmp / name
            out.write_text(content)
            log = self.tmp / f"{name}.jsonl"
            usage.record_usage("closer", out, log, NOW)
            self.assertEqual(json.loads(log.read_text()),
                             {"timestamp": "2026-12-06T10:30:05Z", "agent": "closer", "effort": "high",
                              "output_path": str(out.resolve()), "has_usage": False, "verdict": "no verdict"}, name)

    def test_non_finite_numbers_are_dropped_not_raised_or_passed_through(self):
        out = self.tmp / "out.json"
        out.write_text('{"type": "result", "total_cost_usd": 1e999, "num_turns": NaN, "duration_ms": 1e999,'
                       ' "usage": {"input_tokens": 1e999, "output_tokens": 7}}')
        log = self.tmp / "usage.jsonl"
        self.assertTrue(usage.record_usage("closer", out, log, NOW))
        rec = json.loads(log.read_text())
        self.assertEqual((rec["cost_usd"], rec["input_tokens"], rec["turns"], rec["duration_ms"]), (None,) * 4)
        self.assertEqual(rec["output_tokens"], 7)
        self.assertIsNone(usage._num(float("nan")))
        self.assertIsNone(usage._num(10**400))

    def test_missing_output_file_is_marked_no_usage(self):
        log = self.tmp / "usage.jsonl"
        usage.record_usage("closer", self.tmp / "absent", log, NOW)
        self.assertFalse(json.loads(log.read_text())["has_usage"])

    def test_default_location_is_under_the_state_dir(self):
        from consumer.config import Config
        cfg = Config(state_dir=self.tmp)
        self.assertEqual(usage.usage_log_path(cfg), self.tmp / "usage.jsonl")
        cfg = Config(state_dir=self.tmp, usage_log_path=self.tmp / "x.jsonl")
        self.assertEqual(usage.usage_log_path(cfg), self.tmp / "x.jsonl")


class RunnerRecords(unittest.TestCase):
    def setUp(self):
        untagged_environment(self)

    def _run(self, log, output_text):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        tmp = Path(td.name)
        out = tmp / "out.json"

        def fake_run(cmd, **kw):
            kw["stdout"].write(output_text.encode())

        with mock.patch.object(runner.subprocess, "run", fake_run), \
                mock.patch.object(usage, "usage_log_path", return_value=log):
            return runner.run_agent("closer", "brief", str(out), str(tmp))

    def test_run_appends_a_record(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        log = Path(td.name) / "usage.jsonl"
        self.assertEqual(self._run(log, FIXTURE.read_text()), 0)
        (record,) = usage.read_records(log)  # the start line is replaced, not counted again
        self.assertEqual((record["agent"], record["has_usage"]), ("closer", True))
        self.assertNotIn("runner", record)

    def test_unwritable_log_does_not_change_the_exit_code(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        blocker = Path(td.name) / "file"
        blocker.write_text("x")
        log = blocker / "sub" / "usage.jsonl"  # parent is a file: cannot be created
        self.assertEqual(self._run(log, FIXTURE.read_text()), 0)
        self.assertEqual(self._run(log, ""), 1)


class KilledRun(unittest.TestCase):
    """A run killed at its cap dies with its runner, so only what the runner wrote before `claude` is left."""

    def setUp(self):
        untagged_environment(self)
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.log = self.tmp / "usage.jsonl"

    def test_a_run_killed_at_the_wall_clock_cap_leaves_one_record(self):
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "claude").write_text("#!/bin/sh\nsleep 60\n")
        (bin_dir / "claude").chmod(0o755)
        cfg = self.tmp / "config.toml"
        cfg.write_text(f'[paths]\nstate_dir = "{self.tmp}"\nusage_log = "{self.log}"\n')
        env = {**os.environ, "BIFFO_FLEET_CONFIG": str(cfg), "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
        args = [sys.executable, "-m", "consumer.runner", "closer", "brief", str(self.tmp / "out.json"), str(self.tmp)]
        with mock.patch.object(dispatch, "_scopes_work", return_value=False), self.assertRaises(subprocess.TimeoutExpired):
            dispatch.run_bounded(args, cwd=Path(__file__).parent.parent, env=env, timeout=5)
        (record,) = usage.read_records(self.log)
        self.assertEqual((record["agent"], record["has_usage"], record["verdict"]), ("closer", False, usage.NO_VERDICT))
        self.assertTrue(record["run_id"])
        (row,) = usage_report.build_rows([record])
        self.assertEqual((row[0], row[2], row[-1]), ("closer", "1", "no verdict=1"))

    def test_a_run_still_going_is_left_out_until_it_ends(self):
        out = self.tmp / "out.json"
        launch_id = usage.record_start("closer", out, self.log, NOW)  # by this process, which is alive
        self.assertEqual(usage.read_records(self.log), [])
        out.write_text(FIXTURE.read_text())
        usage.record_usage("closer", out, self.log, NOW, launch_id=launch_id)
        (record,) = usage.read_records(self.log)
        self.assertTrue(record["has_usage"])

    def test_the_start_record_never_reads_an_earlier_runs_output(self):
        out = self.tmp / "out.json"
        out.write_text(FIXTURE.read_text())
        usage.record_start("closer", out, self.log, NOW)
        line = json.loads(self.log.read_text())
        self.assertFalse(line["has_usage"])
        self.assertNotIn("cost_usd", line)

    def test_overlapping_runs_each_keep_one_record_and_their_own_verdict(self):
        a, b = self.tmp / "a.json", self.tmp / "b.json"
        with mock.patch.object(usage.os, "getpid", return_value=2**30):  # no such process: neither is still going
            first = usage.record_start("closer", a, self.log, NOW)
            usage.record_start("triage", b, self.log, NOW)  # killed
        usage.record_usage("closer", a, self.log, NOW, launch_id=first)
        usage.record_verdict(a, "CLOSE", self.log, NOW)
        self.assertEqual([(r["agent"], r["verdict"]) for r in usage.read_records(self.log)],
                         [("closer", "CLOSE"), ("triage", usage.NO_VERDICT)])


class EffortLevel(unittest.TestCase):
    SETTINGS = Path(__file__).parent.parent / ".claude" / "settings"

    def setUp(self):
        untagged_environment(self)

    def test_every_settings_file_pins_a_valid_effort_level(self):
        files = sorted(self.SETTINGS.glob("*.settings.json"))
        self.assertEqual(len(files), len(runner.AGENTS))
        for f in files:
            self.assertIn(json.loads(f.read_text()).get("effortLevel"), usage.EFFORT_LEVELS, f.name)

    def test_record_carries_the_effort_from_the_agents_settings_file(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            (home / ".claude" / "settings").mkdir(parents=True)
            (home / ".claude" / "settings" / "closer.settings.json").write_text('{"effortLevel": "xhigh"}')
            with mock.patch.object(runner, "agent_home", return_value=home):
                self.assertEqual(usage.build_record("closer", FIXTURE, NOW)["effort"], "xhigh")
                self.assertIsNone(usage.build_record("nope", FIXTURE, NOW)["effort"])


if __name__ == "__main__":
    unittest.main()
