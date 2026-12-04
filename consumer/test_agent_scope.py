"""Each agent runs in its own memory-capped systemd user scope, stopped when the agent ends (dispatch._run_bounded()).

Fake `systemd-run` / `systemctl` on PATH record their arguments; `systemd-run` then runs the wrapped command, as a
real scope does. FAKE_RESULT is what `systemctl show -p Result` reports for the agent's scope."""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from consumer import dispatch

FAKE_SYSTEMD_RUN = """#!/bin/sh
echo "$@" >> "$FAKE_LOG.run"
while [ "$#" -gt 0 ] && [ "$1" != "--" ]; do shift; done
shift
exec "$@"
"""

FAKE_SYSTEMCTL = """#!/bin/sh
echo "$@" >> "$FAKE_LOG.ctl"
case "$*" in
  *show*Result*) echo "${FAKE_RESULT:-success}" ;;
esac
exit 0
"""


class AgentScopeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.fakebin = self.tmp / "fakebin"
        self.fakebin.mkdir()
        self.log = self.tmp / "log"
        agent_bin = self.tmp / "bin"
        agent_bin.mkdir()
        self.agent = agent_bin / "run_builder.sh"
        self.agent.write_text('if [ -n "$SLEEP" ]; then sleep "$SLEEP"; fi\necho ran\n')
        dispatch._scopes_available = None
        self.addCleanup(setattr, dispatch, "_scopes_available", None)

    def _env(self, with_systemd=True, result="success"):
        if with_systemd:
            for name, body in (("systemd-run", FAKE_SYSTEMD_RUN), ("systemctl", FAKE_SYSTEMCTL)):
                p = self.fakebin / name
                p.write_text(body)
                p.chmod(0o755)
        path = f"{self.fakebin}:/usr/bin:/bin" if with_systemd else f"{self.fakebin}:{self._path_without_systemd()}"
        return mock.patch.dict(os.environ, {"PATH": path, "FAKE_LOG": str(self.log), "FAKE_RESULT": result})

    def _path_without_systemd(self):
        # a PATH with sh/sleep/echo but no systemd-run: copy the needed tools' directory-free resolution
        nosys = self.tmp / "nosys"
        nosys.mkdir(exist_ok=True)
        for tool in ("sh", "sleep", "echo", "true"):
            real = subprocess.run(["sh", "-c", f"command -v {tool}"], capture_output=True, text=True).stdout.strip()
            if real.startswith("/") and not (nosys / tool).exists():
                (nosys / tool).symlink_to(real)
        return str(nosys)

    def _lines(self, suffix):
        f = Path(f"{self.log}.{suffix}")
        return f.read_text().splitlines() if f.exists() else []

    def test_an_agent_runs_in_a_capped_scope_that_is_stopped_after(self):
        with self._env():
            run = dispatch._run_bounded(["sh", str(self.agent)], None, None, 30)
        self.assertEqual(run.stdout.strip(), "ran")
        wrapped = [l for l in self._lines("run") if "--unit=" in l]
        self.assertEqual(len(wrapped), 1, self._lines("run"))
        self.assertIn("--scope", wrapped[0])
        self.assertIn("--slice=fleet-agents.slice", wrapped[0])  # all agents share one memory ceiling
        self.assertIn("MemoryMax=4G", wrapped[0])
        self.assertIn("MemorySwapMax=0", wrapped[0])
        self.assertNotIn("MemoryHigh", wrapped[0])  # a soft cap with no swap throttles forever instead of killing
        unit = wrapped[0].split("--unit=", 1)[1].split()[0]
        self.assertTrue(unit.startswith("fleet-agent-builder-"), unit)
        ctl = self._lines("ctl")
        self.assertIn(f"--user stop {unit}.scope", ctl)
        self.assertIn(f"--user reset-failed {unit}.scope", ctl)

    def test_a_timed_out_agent_is_killed_and_its_scope_stopped(self):
        with self._env(), mock.patch.dict(os.environ, {"SLEEP": "5"}):
            with self.assertRaises(subprocess.TimeoutExpired) as caught:
                dispatch._run_bounded(["sh", str(self.agent)], None, None, 1)
        self.assertNotIsInstance(caught.exception, dispatch.AgentMemoryExceeded)
        self.assertEqual(dispatch.killed("builder", caught.exception), "(the builder timed out and was killed)")
        self.assertTrue(any(" stop fleet-agent-builder-" in l for l in self._lines("ctl")), self._lines("ctl"))

    def test_an_oom_killed_scope_is_reported_as_the_memory_cap(self):
        with self._env(result="oom-kill"):
            with self.assertRaises(dispatch.AgentMemoryExceeded) as caught:
                dispatch._run_bounded(["sh", str(self.agent)], None, None, 30)
        self.assertIsInstance(caught.exception, subprocess.TimeoutExpired)  # every agent site's "killed" handling
        self.assertEqual(dispatch.killed("implementer", caught.exception),
                         "(the implementer exceeded its 4G memory cap and was killed)")
        self.assertTrue(any(" stop fleet-agent-builder-" in l for l in self._lines("ctl")))

    def test_without_systemd_run_the_agent_runs_unscoped(self):
        with self._env(with_systemd=False):
            run = dispatch._run_bounded(["sh", str(self.agent)], None, None, 30)
        self.assertEqual(run.stdout.strip(), "ran")
        self.assertFalse(dispatch._scopes_available)
        self.assertEqual(self._lines("run"), [])
        self.assertEqual(self._lines("ctl"), [])

    def test_a_failed_probe_falls_back_once(self):
        failing = self.fakebin / "systemd-run"
        with self._env():
            failing.write_text('#!/bin/sh\necho "Failed to connect to bus" >&2\nexit 1\n')
            first = dispatch._run_bounded(["sh", str(self.agent)], None, None, 30)
            second = dispatch._run_bounded(["sh", str(self.agent)], None, None, 30)
        self.assertEqual((first.stdout.strip(), second.stdout.strip()), ("ran", "ran"))
        self.assertFalse(dispatch._scopes_available)

    def test_a_non_agent_command_is_never_scoped(self):
        with self._env():
            run = dispatch._run_bounded(["sh", "-c", "echo plain"], None, None, 30)
        self.assertEqual(run.stdout.strip(), "plain")
        self.assertEqual([l for l in self._lines("run") if "--unit=" in l], [])


if __name__ == "__main__":
    unittest.main()
