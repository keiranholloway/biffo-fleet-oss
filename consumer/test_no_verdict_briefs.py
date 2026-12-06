"""What the closer, prosecutor, implementer, builder and rebaser briefs say about a run without a verdict line,
checked against what each agent's own pipeline does with one."""

import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from consumer import deploy_watch, no_verdict
from consumer import test_no_verdict as shared

ROOT = Path(__file__).resolve().parents[1]
# agent -> the deterministic act its run must not lead to without a verdict
WITHHELD = {
    "closer": "consumer.closure.apply_route",
    "prosecutor": "consumer.decide.merge",
    "implementer": "consumer.implement.commit_push_and_open_pr",
    "builder": "consumer.build.commit_and_push",
    "rebaser": "consumer.rebase.finish_merge_and_push",
}


def recorded_section(agent: str) -> str:
    text = (ROOT / ".claude" / "agents" / f"{agent}.md").read_text()
    section = text.split("## How your verdict is recorded", 1)[1].split("\n## ", 1)[0]
    return " ".join(section.split())


class NoVerdictBriefTest(unittest.TestCase):
    stub = shared.EveryAgentTableTest.stub
    sandbox = shared.EveryAgentTableTest.sandbox
    agent_process = shared.EveryAgentTableTest.agent_process
    closer = shared.EveryAgentTableTest.closer
    prosecutor = shared.EveryAgentTableTest.prosecutor
    implementer = shared.EveryAgentTableTest.implementer
    builder = shared.EveryAgentTableTest.builder
    rebaser = shared.EveryAgentTableTest.rebaser
    core_upgrade = shared.EveryAgentTableTest.core_upgrade

    def setUp(self):
        shared.EveryAgentTableTest.setUp(self)

    def test_each_brief_says_the_run_is_counted_retried_once_then_waits(self):
        for agent in WITHHELD:
            with self.subTest(agent=agent):
                said = recorded_section(agent)
                self.assertNotIn("never run", said)
                self.assertIn("as unfinished", said)
                self.assertIn("once more", said)
                self.assertIn("`waiting`", said)
                self.assertIn(f'"{no_verdict.GAP_TITLE}"', said)

    def test_omitting_the_line_does_what_each_brief_says(self):
        for agent, act in WITHHELD.items():
            with self.subTest(agent=agent):
                self.fake, calls = shared.Fake(self), []
                item, drive = getattr(self, agent)(no_verdict.NO_VERDICT_LINE, calls)
                with patch(act) as withheld:
                    drive()
                withheld.assert_not_called()
                self.assertEqual([c[0] for c in calls], [agent, agent])
                self.assertEqual(
                    self.fake.labels[(item.repo, item.number)], {"waiting"}
                )
                self.assertEqual(
                    [g["title"] for g in self.fake.gaps.values()],
                    [no_verdict.GAP_TITLE],
                )
                self.doCleanups()
                self.setUp()

    def test_a_rebaser_on_a_core_upgrade_leaves_the_issue_waiting(self):
        self.assertIn(
            "the issue, when you were resolving a core upgrade's conflicts",
            recorded_section("rebaser"),
        )
        self.fake, calls = shared.Fake(self), []
        item, drive = self.core_upgrade(no_verdict.NO_VERDICT_LINE, calls)
        drive()
        self.assertEqual(item.kind, "issue")
        self.assertEqual([c[0] for c in calls], ["rebaser", "rebaser"])
        self.assertEqual(self.fake.labels[(item.repo, item.number)], {"waiting"})

    def test_the_closer_as_second_opinion_on_broken_leaves_the_pr_waiting(self):
        from consumer import closure, dispatch

        self.assertIn(
            "the PR when you are the second opinion", recorded_section("closer")
        )
        self.fake, calls = shared.Fake(self), []
        workdir = self.sandbox(closure)
        self.agent_process(closure, "_run", no_verdict.NO_VERDICT_LINE, calls)
        result: dict = {}
        overridden, _ = dispatch.verify_broken_verdict_independently(
            shared.REPO,
            "claim",
            workdir,
            pr_number=shared.PR,
            head_sha=shared.HEAD,
            result=result,
        )
        self.assertFalse(overridden)
        self.assertTrue(no_verdict.waited(result["waiting"]))
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.fake.labels[(shared.REPO, shared.PR)], {"waiting"})

    def test_diagnosis_mode_is_judged_by_its_block_not_a_verdict_line(self):
        said = recorded_section("closer")
        self.assertIn("Diagnosis mode has no verdict line", said)
        self.assertIn("files no diagnosis", said)
        for message, runs in (("### Diagnosis: t\nbody", 1), ("still thinking", 2)):
            with self.subTest(runs=runs):
                self.fake, calls = shared.Fake(self), []
                workdir = self.sandbox(deploy_watch)

                def run(args, **_):
                    calls.append(args)
                    Path(args[5]).write_text(json.dumps({"result": message}))
                    return subprocess.CompletedProcess(args, 0, "", "")

                with patch.object(deploy_watch, "_run", side_effect=run):
                    settled = no_verdict.settle_unattached(
                        shared.REPO,
                        "closer",
                        "run",
                        lambda timeout, result: deploy_watch.run_deploy_diagnosis(
                            workdir, "b", shared.REPO, timeout=timeout, result=result
                        ),
                        missing=deploy_watch._no_diagnosis,
                    )
                self.assertEqual(len(calls), runs)
                self.assertEqual(no_verdict.waited(settled.waiting), runs == 2)
                self.assertEqual(len(self.fake.gaps), runs - 1)
                self.doCleanups()
                self.setUp()


if __name__ == "__main__":
    unittest.main()
