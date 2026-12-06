"""`check(agent_ran, <kind>, <sha>)`: a wait for the next run of an agent on changed fleet code, met from the run
journal (consumer/run_journal.py)."""

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from consumer import checks, closure, dispatch, run_journal, self_deploy, waiting


def git(repo, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class JournalBase(unittest.TestCase):
    def setUp(self):
        self.addCleanup(patch.stopall)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "clone"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        shas = []
        for name in ("before", "change", "after"):
            git(self.repo, "commit", "-q", "--allow-empty", "-m", name)
            shas.append(git(self.repo, "rev-parse", "HEAD"))
        self.before, self.change, self.after = shas
        patch("consumer.self_deploy.DEPLOY_DIR", self.repo).start()
        patch.dict("os.environ", {"FLEET_STATE_DIR": str(Path(tmp.name) / "state")}).start()
        patch("consumer.self_deploy.RUNNING_SHA", None).start()

    def ran(self, agent, sha, epic=False):
        self_deploy.RUNNING_SHA = sha
        with run_journal.closing(lambda: epic):
            run_journal.record(agent)

    def met(self, agent="epic_closer"):
        return checks.agent_ran(agent, self.change)


class AgentRanTest(JournalBase):
    def test_no_run_in_the_journal_is_unmet(self):
        self.assertFalse(self.met()["ok"])
        self.ran("triage", self.after)
        self.assertFalse(self.met()["ok"])

    def test_a_run_on_an_earlier_commit_is_unmet(self):
        self.ran("closer", self.before, epic=True)
        self.assertFalse(self.met()["ok"])

    def test_a_run_on_the_commit_or_after_it_is_met(self):
        for sha in (self.change, self.after):
            with self.subTest(sha=sha):
                run_journal.path().unlink(missing_ok=True)
                self.ran("closer", sha, epic=True)
                self.assertTrue(self.met()["ok"])
                self.assertTrue(checks.agent_ran("epic_closer", self.change[:8])["ok"])

    def test_a_closer_run_on_an_issue_is_not_an_epic_closer_run(self):
        self.ran("closer", self.after)
        self.assertTrue(self.met("closer")["ok"])
        self.assertFalse(self.met()["ok"])

    def test_an_unreadable_journal_is_unmet_and_never_replaced(self):
        run_journal.path().parent.mkdir(parents=True)
        run_journal.path().write_text("{not json")
        res = self.met()
        self.assertFalse(res["ok"])
        self.assertTrue(res["evidence"].startswith("error:"))
        self.assertEqual(waiting.check_met(("agent_ran", ("epic_closer", self.change))), waiting.UNKNOWN)
        self.ran("closer", self.after, epic=True)
        self.assertEqual(run_journal.path().read_text(), "{not json")

    def test_an_unknown_agent_or_commit_can_never_be_met(self):
        self.assertTrue(checks.agent_ran("poller", self.change)["unevaluable"])
        with patch("consumer.checks.full_sha", return_value=False):
            self.assertTrue(checks.agent_ran("closer", "f" * 40)["unevaluable"])
        with patch("consumer.checks.full_sha", return_value=None):
            self.assertTrue(checks.agent_ran("closer", "f" * 40)["evidence"].startswith("error:"))

    def test_it_is_a_recordable_condition_and_a_closer_pending_target(self):
        check = closure.parse_pending_check(f"agent_ran(epic_closer, {self.change})")
        self.assertEqual(check, ("agent_ran", ("epic_closer", self.change)))
        waiting._validate_checks([check])
        body = waiting.format_record([], "r", checks=[check])
        self.assertEqual(waiting.parse_record(body)["checks"], [check])

    def test_the_closer_brief_offers_it(self):
        self.assertIn("agent_ran(<agent>, <sha>)", closure.build_closure_brief("t", "b", self.repo))


class RunsAreJournalledTest(JournalBase):
    ARGS = ("python3", "-m", "consumer.runner", "closer", "brief", "/nonexistent/out.json", "/nonexistent")

    def run_agent(self, **outcome):
        self_deploy.RUNNING_SHA = self.after
        with (
            patch("consumer.dispatch._run_bounded", **outcome),
            patch("consumer.dispatch._end_of_agent_run"),
            patch("consumer.tmp_hygiene.guard_dispatch", return_value=True),
        ):
            return dispatch.run_bounded(list(self.ARGS), timeout=1)

    def test_a_finished_run_is_recorded(self):
        with run_journal.closing(lambda: True):
            self.run_agent(return_value=subprocess.CompletedProcess(self.ARGS, 0, "", ""))
        self.assertEqual(run_journal.run_commits("closer"), [self.after])
        self.assertEqual(run_journal.run_commits("epic_closer"), [self.after])

    def test_a_killed_run_is_recorded(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            self.run_agent(side_effect=subprocess.TimeoutExpired(self.ARGS, 1))
        self.assertEqual(run_journal.run_commits("closer"), [self.after])

    def test_a_run_with_no_output_is_not_recorded(self):
        self.run_agent(return_value=subprocess.CompletedProcess(self.ARGS, 1, "", ""))
        self.assertEqual(run_journal.run_commits("closer"), [])


if __name__ == "__main__":
    unittest.main()
