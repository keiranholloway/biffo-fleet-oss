import contextlib
import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from consumer import runner, usage, usage_report

ROOT = Path(__file__).resolve().parent.parent


def rec(ts, agent, model, cost, turns, ms, out):
    return {"timestamp": ts, "agent": agent, "output_path": out, "has_usage": True, "models": [model],
            "cost_usd": cost, "turns": turns, "duration_ms": ms}


class VerdictRecorded(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)

    def _run(self, result_text):
        out = self.tmp / "out.json"
        out.write_text(json.dumps({"result": result_text, "total_cost_usd": 1.0, "num_turns": 2}))
        log = self.tmp / "usage.jsonl"
        usage.record_usage("prosecutor", out, log)
        return out, log

    def test_record_carries_verdict_token(self):
        out, log = self._run("done\nVERDICT: PASS")
        usage.record_verdict(out, "PASS", log)
        (r,) = usage.read_records(log)
        self.assertEqual(r["verdict"], "PASS")
        self.assertEqual(r["agent"], "prosecutor")

    def test_record_carries_no_verdict(self):
        out, log = self._run("nothing")
        usage.record_verdict(out, None, log)
        (r,) = usage.read_records(log)
        self.assertEqual(r["verdict"], usage.NO_VERDICT)

    def _extract(self, text, log):
        import importlib.util

        spec = importlib.util.spec_from_file_location("extract_verdict", ROOT / "bin" / "extract_verdict.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        out = self.tmp / "o.json"
        out.write_text(json.dumps({"result": text}))
        usage.record_usage("prosecutor", out, log)
        with mock.patch.object(usage, "usage_log_path", return_value=log), \
                mock.patch.object(sys, "argv", ["x", "prosecutor", str(out)]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = mod.main()
        return code, usage.read_records(log)

    def test_extractor_adds_verdict_to_record(self):
        code, (r,) = self._extract("x\nVERDICT: BROKEN", self.tmp / "u.jsonl")
        self.assertEqual((code, r["verdict"]), (0, "BROKEN"))

    def test_extractor_adds_no_verdict_to_record(self):
        code, (r,) = self._extract("no verdict line", self.tmp / "u2.jsonl")
        self.assertEqual((code, r["verdict"]), (1, usage.NO_VERDICT))


class EveryRunHasAVerdict(unittest.TestCase):
    """Runs through the runner alone, as the decider, verifier and deploy-diagnosis callers do: no extractor."""

    def _record(self, agent, output_text):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "u.jsonl"

            def fake_run(cmd, **kw):
                kw["stdout"].write(output_text.encode())

            with mock.patch.object(runner.subprocess, "run", fake_run), \
                    mock.patch.object(usage, "usage_log_path", return_value=log), \
                    contextlib.redirect_stderr(io.StringIO()):
                runner.run_agent(agent, "brief", str(Path(td) / "out.json"), td)
            (r,) = usage.read_records(log)
            return r

    def test_each_agent_records_its_own_token(self):
        self.assertEqual(set(usage.VOCABULARIES), set(runner.AGENTS) - {"verifier"})
        for agent, vocabulary in usage.VOCABULARIES.items():
            for token in vocabulary.TOKENS:
                with self.subTest(agent=agent, token=token):
                    r = self._record(agent, json.dumps({"result": f"x\nVERDICT: {token}"}))
                    self.assertEqual(r["verdict"], token)

    def test_runs_without_a_token_say_so(self):
        cases = {
            "decider with no verdict line": ("decider", json.dumps({"result": "nothing to say"})),
            "deploy diagnosis": ("closer", json.dumps({"result": "### Diagnosis: t\nbody"})),
            "verifier": ("verifier", json.dumps({"result": "<!-- biffo-verification-record v1 -->"})),
            "no output": ("implementer", ""),
            "not JSON": ("prosecutor", "Error: boom"),
            "no result field": ("triage", json.dumps({"is_error": True})),
        }
        for name, (agent, text) in cases.items():
            with self.subTest(name):
                self.assertEqual(self._record(agent, text)["verdict"], usage.NO_VERDICT)


class Report(unittest.TestCase):
    def test_every_printed_number_from_a_log(self):
        runs = [
            ("2026-12-01T01:00:00Z", "closer", "m1", 1.0, 10, 60000, "CLOSE"),
            ("2026-12-02T01:00:00Z", "closer", "m1", 3.0, 21, 125000, "CLOSE"),
            ("2026-12-02T02:00:00Z", "closer", "m1", 0.5, 2, 1000, None),
            ("2026-12-03T01:00:00Z", "closer", "m2", 0.25, 5, 30000, "NOT_CLOSE"),
            ("2026-12-03T02:00:00Z", "planner", "m1", 4.0, 7, 45000, "PLAN"),
            ("2026-12-04T02:00:00Z", "planner", "m2", 2.0, 8, 90000, "PLAN"),
            ("2026-12-05T02:00:00Z", "planner", "m2", 5.0, 11, 30500, "NEEDS_DECISION"),
            ("2026-11-01T02:00:00Z", "planner", "m2", 9.0, 9, 9000, "PLAN"),  # before --since
            ("2027-01-01T02:00:00Z", "closer", "m1", 9.0, 9, 9000, "CLOSE"),  # after --until
        ]
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "u.jsonl"
            for i, (ts, agent, model, cost, turns, ms, verdict) in enumerate(runs):
                with open(log, "a") as f:
                    f.write(json.dumps(rec(ts, agent, model, cost, turns, ms, f"/o{i}")) + "\n")
                usage.record_verdict(f"/o{i}", verdict, log)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = usage_report.main(["--log", str(log), "--since", "2026-12-01", "--until", "2026-12-31"])
        self.assertEqual(code, 0)
        self.assertEqual([re.split(r" {2,}", line) for line in buf.getvalue().splitlines()], [
            usage_report.HEADER,
            ["closer", "m1", "3", "4.5000", "1.5000", "11.0", "62.0", "CLOSE=2 no verdict=1"],
            ["closer", "m2", "1", "0.2500", "0.2500", "5.0", "30.0", "NOT_CLOSE=1"],
            ["planner", "m1", "1", "4.0000", "4.0000", "7.0", "45.0", "PLAN=1"],
            ["planner", "m2", "2", "7.0000", "3.5000", "9.5", "60.2", "NEEDS_DECISION=1 PLAN=1"],
        ])

    def test_every_number(self):
        records = [
            rec("2026-12-01T01:00:00Z", "closer", "m1", 1.0, 10, 60000, "/a"),
            rec("2026-12-02T01:00:00Z", "closer", "m1", 3.0, 20, 120000, "/b"),
            rec("2026-12-03T01:00:00Z", "closer", "m2", 0.5, 5, 30000, "/c"),
            rec("2026-12-03T02:00:00Z", "planner", "m2", 2.0, 8, 90000, "/d"),
            rec("2026-11-01T02:00:00Z", "planner", "m2", 9.0, 9, 9000, "/e"),
        ]
        rows = usage_report.build_rows(records, since="2026-12-01", until="2026-12-31")
        self.assertEqual(rows, [["closer", "m1", "2", "4.0000", "2.0000", "15.0", "90.0", "-"],
                                ["closer", "m2", "1", "0.5000", "0.5000", "5.0", "30.0", "-"],
                                ["planner", "m2", "1", "2.0000", "2.0000", "8.0", "90.0", "-"]])

    def test_verdict_counts_and_cli(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "u.jsonl"
            for i, v in enumerate(["PASS", "PASS", "FAIL", None]):
                r = rec("2026-12-03T01:00:00Z", "closer", "m1", 1.0, 4, 1000, f"/o{i}")
                with open(log, "a") as f:
                    f.write(json.dumps(r) + "\n")
                usage.record_verdict(f"/o{i}", v, log)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(usage_report.main(["--log", str(log)]), 0)
            last = buf.getvalue().splitlines()[1]
            self.assertEqual(last.split(None, 2)[:2], ["closer", "m1"])
            self.assertIn("FAIL=1 PASS=2 no verdict=1", last)
            self.assertEqual(last.split()[2:8], ["4", "4.0000", "1.0000", "4.0", "1.0", "FAIL=1"])

    def test_since_and_until_must_be_yyyy_mm_dd(self):
        for flag in ("--since", "--until"):
            for value in ("2026-12-7", "20261201", "yesterday", "12/01/2026", "2026-13-01", "2026-02-30",
                          "2026-12-01T00:00:00Z", ""):
                with self.subTest(flag=flag, value=value):
                    out, err = io.StringIO(), io.StringIO()
                    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                            self.assertRaises(SystemExit) as stop:
                        usage_report.main([flag, value, "--log", "/nonexistent"])
                    self.assertEqual((stop.exception.code, out.getvalue()), (2, ""))
                    self.assertIn("not a YYYY-MM-DD date", err.getvalue())

    def test_empty_and_missing_log(self):
        with tempfile.TemporaryDirectory() as td:
            empty = Path(td) / "e.jsonl"
            empty.write_text("")
            for log in (empty, Path(td) / "missing.jsonl"):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    self.assertEqual(usage_report.main(["--log", str(log)]), 0)
                self.assertTrue(buf.getvalue().startswith("no records"))


if __name__ == "__main__":
    unittest.main()
