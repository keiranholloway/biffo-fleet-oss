"""Every `claude -p` dispatch (bin/run_*.sh) reachable from route_message() must carry an
explicit wall-clock timeout, and a slow one must be killed and logged -- not hang or crash."""
from __future__ import annotations

import ast
import io
import os
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from consumer import dispatch, implement, build, rebase, epic, triage, closure, deploy_watch

CONSUMER_DIR = Path(__file__).resolve().parent
MODULES = ["dispatch", "implement", "build", "rebase", "epic", "triage", "closure", "deploy_watch"]
MAX_TIMEOUT = 1000


def _mentions_agent_script(call: ast.Call) -> bool:
    for node in ast.walk(call.args[0]) if call.args else []:
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value == "consumer.runner":
            return True
    return False


class StructuralTest(unittest.TestCase):
    def test_constant_is_within_limit(self):
        self.assertLessEqual(dispatch.AGENT_TIMEOUT_SECONDS, MAX_TIMEOUT)
        self.assertGreater(dispatch.AGENT_TIMEOUT_SECONDS, 0)

    def test_every_agent_script_call_has_explicit_timeout(self):
        for name in MODULES:
            tree = ast.parse((CONSUMER_DIR / f"{name}.py").read_text())
            found = 0
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "_run" and _mentions_agent_script(node):
                    found += 1
                    kw = {k.arg: k.value for k in node.keywords}
                    self.assertIn("timeout", kw, f"{name}.py: agent dispatch without timeout")
                    self.assertNotEqual(getattr(kw["timeout"], "id", None), "AGENT_TIMEOUT_SECONDS")
                    # build.py resolves the per-repo override into a local first.
                    if name == "build":
                        self.assertEqual(kw["timeout"].id, "agent_timeout")
            self.assertEqual(found, 1, f"{name}.py: expected exactly one agent dispatch")


class BuilderLongSuiteTest(unittest.TestCase):
    """A builder whose only job is one named test must finish inside the agent timeout even
    when the repo's full-suite lane is far longer than that timeout."""

    def test_brief_names_failing_test_and_forbids_full_suite(self):
        brief = build.build_fix_brief("t", "test_x fails", Path("/tmp/w"))
        self.assertNotIn("verify.sh", brief)
        self.assertIn("Do NOT run the repo's full", brief)
        # The Postgres harness is named only to run the one named `_pg.py` test (reuse ~0.3s, rebuild ~4s), never
        # the lane: a failing `_pg.py` test must be one a builder can actually run.
        self.assertIn("is still one test: run just it against", brief)

    def test_override_is_per_repo_only(self):
        self.assertEqual(dispatch.agent_timeout_for("o/r"), dispatch.AGENT_TIMEOUT_SECONDS)
        self.assertGreater(dispatch.agent_timeout_for("example-org/example-platform"), dispatch.AGENT_TIMEOUT_SECONDS)

    def test_run_fix_completes_when_agent_follows_narrow_brief(self):
        seen = {}

        def fake_run(args, cwd=None, env=None, timeout=None):
            if args[1:3] == ["-m", "consumer.runner"]:
                seen["timeout"] = timeout
                brief = args[4]
                # simulated agent: a full-suite lane (30s stand-in for 960s) only if the
                # brief asks for it; the named test is instant.
                lane = 30 if "verify.sh" in brief else 0
                if lane > (timeout or 0) / 100:
                    raise subprocess.TimeoutExpired(args, timeout)
                Path(args[5]).write_text('{"result": "VERDICT: FIXED"}')
                return subprocess.CompletedProcess(args, 0, "", "")
            return subprocess.CompletedProcess(args, 0, "FIXED\n", "")

        brief = build.build_fix_brief("t", "test_x fails", Path("/tmp/w"))
        with patch("consumer.build._run", side_effect=fake_run), \
             patch("consumer.build.env_for", return_value={}), \
             patch("consumer.build.harden_agent_env", side_effect=lambda e, r: e):
            token, _ = build.run_fix(Path("/tmp/w"), brief, "example-org/example-platform")
        self.assertEqual(token, "FIXED")
        self.assertEqual(seen["timeout"], dispatch.agent_timeout_for("example-org/example-platform"))


class OverrideReachesEveryAgentTest(unittest.TestCase):
    def test_run_implement_uses_per_repo_timeout(self):
        seen = {}

        def fake_run(args, cwd=None, env=None, timeout=None):
            seen["timeout"] = timeout
            raise subprocess.TimeoutExpired(args, timeout)

        buf = io.StringIO()
        with patch("consumer.implement._run", side_effect=fake_run), \
             patch("consumer.implement.env_for", return_value={}), \
             patch("consumer.implement.harden_agent_env", side_effect=lambda e, r: e), \
             redirect_stdout(buf):
            implement.run_implement(Path("/tmp/w"), "b", "example-org/example-platform")
        self.assertEqual(seen["timeout"], dispatch.agent_timeout_for("example-org/example-platform"))
        self.assertNotEqual(seen["timeout"], dispatch.AGENT_TIMEOUT_SECONDS)
        self.assertIn(f"timed out after {seen['timeout']}s", buf.getvalue())

    def test_no_dispatch_module_passes_constant_to_run_or_run_bounded(self):
        for path in sorted(CONSUMER_DIR.glob("*.py")):
            if path.name.startswith("test_"):
                continue
            tree = ast.parse(path.read_text())
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and getattr(node.func, "id", None) in ("_run", "run_bounded"):
                    for k in node.keywords:
                        if k.arg == "timeout":
                            self.assertNotEqual(getattr(k.value, "id", None), "AGENT_TIMEOUT_SECONDS",
                                                f"{path.name}:{node.lineno} bypasses agent_timeout_for")


class SlowSubprocessTest(unittest.TestCase):
    def test_run_bounded_kills_process_group(self):
        with tempfile.TemporaryDirectory() as d:
            marker = Path(d) / "survived"
            # sh spawns a grandchild (like run_*.sh spawning claude) that would write the marker.
            script = f"sleep 3 && touch {marker} & wait"
            start = time.monotonic()
            with self.assertRaises(subprocess.TimeoutExpired):
                dispatch.run_bounded(["sh", "-c", script], timeout=1)
            self.assertLess(time.monotonic() - start, 3)
            time.sleep(3.5)
            self.assertFalse(marker.exists(), "grandchild was left running")

    def test_run_prosecution_timeout_is_logged_not_raised(self):
        def slow(args, cwd=None, env=None, timeout=None):
            # stub a slow subprocess, honouring the timeout it was given
            return dispatch.run_bounded(["sh", "-c", "sleep 30"], timeout=1 if timeout else None)

        buf = io.StringIO()
        with patch("consumer.dispatch._run", side_effect=slow), \
             patch("consumer.dispatch.agent_env_for", return_value={}), \
             redirect_stdout(buf):
            start = time.monotonic()
            token, text = dispatch.run_prosecution(Path("/tmp"), "brief", "o/r")
        self.assertLess(time.monotonic() - start, 10)
        self.assertIsNone(token)
        self.assertIn("timed out", text)
        self.assertIn("timed out after", buf.getvalue())


if __name__ == "__main__":
    unittest.main()


class BiffoTemplateTimeoutTest(unittest.TestCase):
    def test_biffo_template_override(self):
        self.assertEqual(dispatch.agent_timeout_for("example-owner/biffo-template"), 800)
