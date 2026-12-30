"""biffo-fleet#1329: an agent is told when its run is killed, and a verifier waits for a scheduled run by naming
`check(time_reached, <when>)` instead of sleeping toward it.

guards: on fleet-dashboard#149 the verifier, told to "wait with a foreground command if it is due within that command's
time limit", ran `sleep 570` (then `sleep 580`) toward the dashboard's 16:00 cron run inside a 600s (then 900s) run,
was killed both times and left no verdict. Nothing told it its own kill time, and no condition could name a time.
"""
import json
import os
import re
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from consumer import checks, dispatch, precondition, run_item, runner, waiting
from consumer.test_packaging import REPO, stub_env


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class DeadlineEnvTest(unittest.TestCase):
    def test_tag_and_read_back(self):
        env = {}
        run_item.tag_deadline(env, 600, now=1000.0)
        self.assertEqual(env[run_item.ENV_DEADLINE], "1600")
        self.assertEqual(run_item.deadline_from_env(env), 1600.0)

    def test_no_timeout_drops_an_inherited_deadline(self):
        env = {run_item.ENV_DEADLINE: "1600"}
        run_item.tag_deadline(env, None)
        self.assertNotIn(run_item.ENV_DEADLINE, env)
        self.assertIsNone(run_item.deadline_from_env(env))

    def test_unreadable_is_none(self):
        for value in ("", "soon", "0", "-5"):
            self.assertIsNone(run_item.deadline_from_env({run_item.ENV_DEADLINE: value}), value)


class PromptStatesTheDeadlineTest(unittest.TestCase):
    def _prompt(self, deadline):
        cmd = runner.claude_command("verifier", "b", "/subject", Path("/home"), deadline)
        return cmd[cmd.index("--append-system-prompt") + 1]

    def test_known_deadline_is_stated_with_its_reserve(self):
        deadline = time.time() + 600
        prompt = self._prompt(deadline)
        self.assertIn(f"killed at {_iso(deadline)}", prompt)
        self.assertIn(f"at least {runner.DEADLINE_RESERVE_SECONDS // 60} minutes before then", prompt)
        self.assertNotIn("command's time limit", prompt)

    def test_unknown_deadline_still_bounds_the_wait(self):
        self.assertIn(f"more than {runner.UNKNOWN_DEADLINE_WAIT_SECONDS} seconds", self._prompt(None))

    def test_a_dispatched_agent_is_told_its_real_kill_time(self):
        """Through run_bounded(), as the poller runs agents: the stated time is the timeout's, not a guess."""
        with tempfile.TemporaryDirectory() as holder:
            tmp = Path(holder)
            out, subject = tmp / "out.json", tmp / "subject"
            subject.mkdir()
            args = [os.sys.executable, "-m", "consumer.runner", "verifier", "check", str(out), str(subject)]
            env = stub_env(tmp)
            env[run_item.ENV_DEADLINE] = "1"  # a stale inherited deadline must not reach the agent
            before = time.time()
            run = dispatch.run_bounded(args, cwd=dispatch.ORCHESTRATOR_HOME, env=env, timeout=300)
            after = time.time()
            self.assertEqual(run.returncode, 0, run.stderr)
            argv = json.loads(out.read_text())["argv"]
        prompt = argv[argv.index("--append-system-prompt") + 1]
        m = re.search(r"killed at (\S+Z)", prompt)
        self.assertIsNotNone(m, prompt)
        stated = datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
        self.assertGreaterEqual(stated, int(before) + 300 - 1)
        self.assertLessEqual(stated, after + 300)


class VerifierBriefTest(unittest.TestCase):
    def test_brief_measures_waits_against_the_run_deadline(self):
        text = (REPO / ".claude" / "agents" / "verifier.md").read_text()
        self.assertNotIn("that command's time limit", text)
        self.assertIn("check(time_reached,", text)

    def test_named_time_condition_parses(self):
        cond = precondition.parse_blocked("### Blocked by\nCondition: check(time_reached, 2026-12-07T16:05:00Z)\n")
        self.assertEqual(cond, precondition.Condition("check", ("time_reached", ("2026-12-07T16:05:00Z",))))
        self.assertEqual(precondition.format_condition(cond), "check(time_reached, 2026-12-07T16:05:00Z)")


class TimeReachedTest(unittest.TestCase):
    def test_past_is_met_and_future_is_not(self):
        self.assertTrue(checks.time_reached(_iso(time.time() - 60))["ok"])
        future = checks.time_reached(_iso(time.time() + 600))
        self.assertFalse(future["ok"])
        self.assertNotIn("unevaluable", future)

    def test_far_future_and_garbage_can_never_be_met(self):
        far = checks.time_reached(_iso(time.time() + checks.TIME_REACHED_MAX_AHEAD_SECONDS + 3600))
        self.assertTrue(far.get("unevaluable"))
        self.assertTrue(checks.time_reached("next tuesday").get("unevaluable"))

    def test_check_met_through_the_bounded_vocabulary(self):
        """As the 15-minute check pass evaluates it: listed in fleet-bounds.yml, so not UNKNOWN."""
        self.assertIs(waiting.check_met(("time_reached", (_iso(time.time() - 60),))), True)
        self.assertIs(waiting.check_met(("time_reached", (_iso(time.time() + 600),))), False)
        self.assertEqual(waiting.check_met(("time_reached", ("2099-01-01T00:00:00Z",))), waiting.FAILED)

    def test_naive_time_is_utc(self):
        when = datetime.fromtimestamp(time.time() - 60, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        with mock.patch.dict(os.environ, {"TZ": "Pacific/Auckland"}):
            self.assertTrue(checks.time_reached(when)["ok"])


if __name__ == "__main__":
    unittest.main()
