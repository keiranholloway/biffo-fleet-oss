"""A template PR merged, then the core upgrade carrying it merged, then the instance's dev deploy
succeeded. The closer's live verification runs after that deploy; the template's own deploy workflow (skipped on every
run) is never waited on or dispatched."""
from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from consumer import deploy_gate, waiting
from consumer.extensions.biffo import template_delivery
from consumer.transition import Item

TEMPLATE, INSTANCE = "example-owner/biffo-template", "example-owner/biffo-platform"
UPGRADE_SHA = "c" * 40
MERGED_PR = {"number": 2547, "merge_commit_sha": "a" * 40, "base": {"ref": "dev"}, "head": {"ref": "fleet/issue-2546"},
             "body": "Refs #2546"}
UPGRADE_PR = {"number": 389, "merged_at": "2031-10-12T16:20:00Z", "merge_commit_sha": UPGRADE_SHA,
              "head": {"ref": "biffo/core-upgrade-0.400.0-to-0.410.0"},
              "body": "<!-- biffo:carries-template-prs:2540,2547 -->\n"}


class World:
    """The template and one deploying instance; `upgrades` is what the instance has merged."""

    def __init__(self):
        self.upgrades: list[dict] = []
        self.deploy_succeeded = False
        self.dispatched: list = []

    def gh_json(self, repo, args):
        if repo == INSTANCE and "pulls?state=closed" in args[-1]:
            return self.upgrades
        raise AssertionError(f"unexpected read {repo} {args}")


class TemplateFixDeliveryTest(unittest.TestCase):
    def setUp(self):
        self.world = World()
        self.record: dict = {}
        patches = [
            patch("consumer.repos.load_enabled_repos", return_value={TEMPLATE, INSTANCE}),
            patch("consumer.extensions.biffo.core_wait._core_version",
                  side_effect=lambda r: "0.400.0" if r == INSTANCE else "NOT_FOUND"),
            patch("consumer.deploy_gate.deploy_workflows",
                  side_effect=lambda r: ["deploy-app.yml"] if r == INSTANCE else []),
            patch("consumer.deploy_gate.never_deploys", side_effect=lambda r: r == TEMPLATE),
            patch("consumer.waiting._gh_json", side_effect=self.world.gh_json),
            patch("consumer.self_verify.is_fleet_repo", return_value=False),
            patch("consumer.verify.already_verified", return_value=False),
            patch("consumer.deploy_gate.fetch_issue", return_value={"body": "## Done when\n- [ ] on dev x\n"}),
            patch("consumer.deploy_gate.classify_issue_body",
                  return_value=MagicMock(live_items=["on dev x"], post_merge_items=[])),
            patch("consumer.dev_dispatch.dispatch", side_effect=AssertionError("a template deploy was dispatched")),
            patch("consumer.waiting.wait_on", side_effect=self.wait_on),
            patch("consumer.waiting.wait_until", side_effect=self.wait_until),
            patch("consumer.waiting.update_record", side_effect=lambda item, **c: self.record.update(c) or True),
            patch("consumer.waiting.current_issue_view", return_value=(False, [waiting.STATE_WAITING])),
            patch("consumer.waiting.find_record", side_effect=lambda item: (1, self.record)),
            patch("consumer.waiting._write_record", return_value=True),
            patch("consumer.waiting._clear"),
            patch("consumer.waiting.check_met", side_effect=lambda c: self.world.deploy_succeeded),
            patch("consumer.waiting.enter_stateless"),
            patch("consumer.deploy_gate.release_after_deploy", return_value="live verification: closer ran"),
        ]
        mocks = []
        for p in patches:
            mocks.append(p.start())
            self.addCleanup(p.stop)
        self.release = mocks[-1]

    def wait_on(self, item, targets, reason="", checks=None, **kw):
        self.record = {"targets": [], "reason": reason, "checks": list(checks or [])}
        return True

    def wait_until(self, item, reason, seconds):
        self.record = {"targets": [], "reason": reason, "checks": [], "recheck_at": 1.0}
        return True

    def recheck(self):
        self.record.pop("recheck_at", None) if self.record.get("recheck_at") else None
        return waiting.recheck(Item(TEMPLATE, 2546))

    def test_the_closer_runs_only_after_the_upgrade_merged_and_its_deploy_succeeded(self):
        # 17:05 template PR 2547 merges: the closer must not run, and no template deploy is waited on.
        outcome = deploy_gate.wait_for_deploy(TEMPLATE, MERGED_PR)
        self.assertIn("before live verification", outcome)
        self.assertEqual(self.record["checks"], [])
        self.assertTrue(self.record["recheck_at"])
        # 17:06 the check pass: the core upgrade has not merged, so it keeps waiting.
        self.assertIn("still waiting", self.recheck())
        self.release.assert_not_called()
        # 17:20 upgrade PR 389 merges: the wait moves to the instance's deploy of that merge.
        self.world.upgrades = [UPGRADE_PR]
        self.assertIn(f"waiting on delivered({INSTANCE}, ", self.recheck())
        self.assertEqual(self.record["checks"], [("delivered", (INSTANCE, UPGRADE_SHA))])
        self.release.assert_not_called()
        # the instance's dev deploy succeeds: the closer runs.
        self.world.deploy_succeeded = True
        self.assertIn("live verification", self.recheck())
        self.release.assert_called_once()
        self.assertEqual(self.release.call_args.args[1:], (2547, "dev"))
        for check in self.record["checks"]:
            self.assertNotEqual(check[1][0], TEMPLATE)

    def test_an_upgrade_with_nothing_to_deploy_is_delivered_when_it_merges(self):
        self.world.upgrades = [UPGRADE_PR]
        deploy_gate.wait_for_deploy(TEMPLATE, MERGED_PR)
        from consumer import checks

        with patch("consumer.checks._read_file", return_value=("absent", None)), \
             patch("consumer.checks.workflow_succeeded", return_value={"ok": False, "evidence": "no run"}), \
             patch("consumer.dev_dispatch.will_run", return_value=False), \
             patch("consumer.dev_dispatch._trigger_events", return_value={"push": {"paths": ["apps/**"]}}), \
             patch("consumer.dev_dispatch._deploy_matching_ancestor", return_value=None):
            name, args = self.record["checks"][0]
            self.assertTrue(checks.CHECKS[name](*args)["ok"])

    def test_an_upgrade_that_does_not_carry_the_pr_does_not_release_the_wait(self):
        other = {**UPGRADE_PR, "body": "<!-- biffo:carries-template-prs:2540,25470 -->"}
        self.world.upgrades = [other]
        deploy_gate.wait_for_deploy(TEMPLATE, MERGED_PR)
        self.assertEqual(self.record["checks"], [])

    def test_a_failed_instance_deploy_goes_to_needs_human_not_the_closer(self):
        self.world.upgrades = [UPGRADE_PR]
        deploy_gate.wait_for_deploy(TEMPLATE, MERGED_PR)
        with patch("consumer.waiting.check_met", return_value=waiting.FAILED), \
             patch("consumer.checks.delivery_path", return_value="instance"), \
             patch("consumer.deploy_watch.open_deploy_failure_issues", return_value=[]), \
             patch("consumer.deploy_gate.route_failed_deploy", return_value="deploy failed, needs-human") as failed:
            out = waiting.recheck(Item(TEMPLATE, 2546))
        self.assertEqual(out, "deploy failed, needs-human")
        self.assertEqual(failed.call_args.kwargs["run_repo"], INSTANCE)
        self.release.assert_not_called()

    def test_a_template_with_no_deploying_instance_verifies_at_merge_as_before(self):
        with patch("consumer.deploy_gate.deploy_workflows", return_value=[]):
            self.assertIsNone(deploy_gate.wait_for_deploy(TEMPLATE, MERGED_PR))

    def test_marker_matching_is_exact(self):
        self.assertTrue(template_delivery.carries("x <!-- biffo:carries-template-prs:1, 2547 -->", 2547))
        self.assertFalse(template_delivery.carries("<!-- biffo:carries-template-prs:25470 -->", 2547))
        self.assertFalse(template_delivery.carries("", 2547))


if __name__ == "__main__":
    unittest.main()
