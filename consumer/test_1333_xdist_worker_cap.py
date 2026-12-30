"""biffo-fleet#1333: an agent's `pytest -n auto` is capped so its workers fit the agent's 4G memory scope.

guards: on 2026-12-08T09:18:39Z a closer on a subject repo ran that repo's documented
`pytest -n auto` lane: 12 xdist workers plus the controller (13 x python, 4,330 MB) put its scope past
MemoryMax=4G and the kernel killed it, with no verdict. Ten agent scopes were OOM-killed in the week before.
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from consumer import dispatch, tmp_hygiene

STUB_CLAUDE = """#!/bin/sh
# stub `claude`: records the xdist cap it was started with as the agent's --output-format json result
python3 - <<'PY'
import json, os
print(json.dumps({"result": "stub ran\\nVERDICT: DONE",
                  "xdist": os.environ.get("PYTEST_XDIST_AUTO_NUM_WORKERS")}))
PY
"""


class CapTest(unittest.TestCase):
    def test_unset_too_high_or_garbage_becomes_the_cap(self):
        for before in (None, "12", "0", "-1", "auto"):
            env = {} if before is None else {tmp_hygiene.XDIST_AUTO_WORKERS_VAR: before}
            tmp_hygiene.cap_xdist_workers(env)
            self.assertEqual(env[tmp_hygiene.XDIST_AUTO_WORKERS_VAR], str(tmp_hygiene.XDIST_AUTO_WORKERS), before)

    def test_a_lower_setting_is_kept(self):
        env = {tmp_hygiene.XDIST_AUTO_WORKERS_VAR: "2"}
        tmp_hygiene.cap_xdist_workers(env)
        self.assertEqual(env[tmp_hygiene.XDIST_AUTO_WORKERS_VAR], "2")

    def test_the_cap_fits_the_agent_memory_cap(self):
        """~330 MB per worker (measured at the kill), plus the controller, must leave the agent room under 4G."""
        cap_mb = int(dispatch.AGENT_MEMORY_MAX.rstrip("G")) * 1024
        self.assertLessEqual((tmp_hygiene.XDIST_AUTO_WORKERS + 1) * 330, cap_mb // 2)


class NodeCapTest(unittest.TestCase):
    """biffo-fleet#1375: vitest's workers are capped in every agent run's environment."""

    def test_every_agent_run_environment_carries_the_cap(self):
        with tempfile.TemporaryDirectory() as cache:
            base = {"PATH": os.environ["PATH"], "VITEST_MAX_WORKERS": "12"}
            with tmp_hygiene.agent_tmp_env(base, Path(cache)) as env:
                for var in tmp_hygiene.NODE_TEST_WORKER_VARS:
                    self.assertEqual(env[var], "2", var)

    def test_a_lower_setting_is_kept(self):
        env = dict.fromkeys(tmp_hygiene.NODE_TEST_WORKER_VARS, "1")
        tmp_hygiene.cap_node_test_workers(env)
        self.assertEqual(set(env.values()), {"1"})


class DispatchedAgentTest(unittest.TestCase):
    def test_an_agent_run_through_run_bounded_gets_the_cap(self):
        with tempfile.TemporaryDirectory() as holder:
            tmp = Path(holder)
            bindir, subject, out = tmp / "stubbin", tmp / "subject", tmp / "out.json"
            bindir.mkdir()
            subject.mkdir()
            (bindir / "claude").write_text(STUB_CLAUDE)
            (bindir / "claude").chmod(0o755)
            env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}",
                   tmp_hygiene.XDIST_AUTO_WORKERS_VAR: "12"}  # an inherited higher value must not reach the agent
            args = [sys.executable, "-m", "consumer.runner", "closer", "check", str(out), str(subject)]
            run = dispatch.run_bounded(args, cwd=dispatch.ORCHESTRATOR_HOME, env=env, timeout=60)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(json.loads(out.read_text())["xdist"], str(tmp_hygiene.XDIST_AUTO_WORKERS))


if __name__ == "__main__":
    unittest.main()
