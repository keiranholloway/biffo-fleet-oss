import json
import unittest
from unittest.mock import patch

from consumer import config, deploy_gate, poll, stall, waiting

SHA = "a" * 40
LIVE_BODY = "## Done when\n- the grantability endpoint works live in production\n"
PR = {"number": 9, "body": "Refs #5", "merge_commit_sha": SHA, "base": {"ref": "dev"}, "head": {"ref": "fix"}}
CHECK = ("workflow_succeeded", ("o/r", "deploy.yml", SHA))
DELIVERED = ("delivered", ("o/r", SHA))


class MergeTest(unittest.TestCase):
    def merge(self, workflow="deploy.yml", body=LIVE_BODY, path="instance"):
        with patch("consumer.deploy_gate.fetch_issue", return_value={"title": "t", "body": body}), \
             patch("consumer.verify.fetch_raw_comments", return_value=[]), \
             patch("consumer.deploy_gate.deploy_workflow", return_value=workflow), \
             patch("consumer.deploy_gate.never_deploys", return_value=False), \
             patch("consumer.checks.delivery_path", return_value=path), \
             patch("consumer.waiting.wait_on", return_value=True) as wait, \
             patch("consumer.closure.unverified_at_merge", return_value=""), \
             patch("consumer.poll.verify_from_merged_pr", return_value="verified") as ver, \
             patch("consumer.poll.check_closure_from_merged_pr", return_value="x") as closure:
            poll.after_merge("o/r", PR)
        return wait, ver, closure

    def test_live_item_with_deploy_workflow_waits_on_deploy_not_verified(self):
        wait, ver, closure = self.merge()
        wait.assert_called_once()
        item, targets, reason = wait.call_args[0]
        self.assertEqual((item.repo, item.number, targets), ("o/r", 5, []))
        self.assertEqual(wait.call_args.kwargs["checks"], [DELIVERED])
        self.assertEqual(deploy_gate.parse_wait_reason(reason), (9, "dev"))
        ver.assert_not_called()
        closure.assert_not_called()

    def test_plugin_repo_waits_on_delivered_too(self):
        wait, ver, _ = self.merge(workflow=None, path="plugin")
        self.assertEqual(wait.call_args.kwargs["checks"], [DELIVERED])
        ver.assert_not_called()

    def test_no_deploy_workflow_verifies_at_merge(self):
        wait, ver, _ = self.merge(workflow=None, path="none")
        wait.assert_not_called()
        ver.assert_called_once()

    def test_no_live_items_is_not_gated(self):
        wait, ver, _ = self.merge(body="## Done when\n- tests pass\n")
        wait.assert_not_called()

    def test_a_deploy_that_already_failed_is_still_recorded_as_the_wait(self):
        """Through the merge step, which holds the issue's closure lease: nothing is routed from inside it."""
        with patch("consumer.deploy_gate.fetch_issue", return_value={"title": "t", "body": LIVE_BODY}), \
             patch("consumer.verify.already_verified", return_value=False), \
             patch("consumer.deploy_gate.deploy_workflows", return_value=["deploy.yml"]), \
             patch("consumer.deploy_gate.never_deploys", return_value=False), \
             patch("consumer.checks.delivery_path", return_value="instance"), \
             patch("consumer.checks.delivered", return_value={"ok": False, "failed": True, "evidence": "failure"}), \
             patch("consumer.waiting._validate_checks"), patch("consumer.waiting._ensure_waiting_label"), \
             patch("consumer.waiting.find_record", return_value=(None, None)), \
             patch("consumer.waiting._write_record", return_value=True) as written, \
             patch("consumer.waiting.transition", return_value=True) as moved, \
             patch("consumer.retry.fault") as fault, patch("consumer.escalate.fail_on_fault") as failed:
            poll.after_merge("o/r", PR)
        self.assertEqual(written.call_args.kwargs["checks"], [DELIVERED])
        self.assertEqual(moved.call_args.args[1], waiting.STATE_WAITING)
        fault.assert_not_called()
        failed.assert_not_called()


class FailedDeliveryTest(unittest.TestCase):
    """A deploy wait whose deploy failed: held while an issue the item does not hold up itself is on it."""

    def setUp(self):
        self.base = config.get().base_branch
        self.path, self.issues, self.listed = "instance", [], [("deploy.yml", "Deploy Application")]
        self.targets = {}  # issue number -> what it waits on
        self.allowed = True

    def tracker(self, number, workflow="Deploy Application", branch=None):
        return {"number": number, "body": f"x\nWorkflow: {workflow}\nBranch: {branch or self.base}\n"}

    def recheck(self, number=5, assess=False):
        rec = {"targets": [], "checks": [DELIVERED], "reason": deploy_gate.wait_reason(9, "dev")}
        with patch("consumer.checks.delivered", return_value={"ok": False, "failed": True, "evidence": "failure"}), \
             patch("consumer.checks.delivery_path", side_effect=lambda r: self.path), \
             patch("consumer.deploy_gate.deploy_workflows", return_value=["deploy.yml"]), \
             patch("consumer.checks.list_workflows", side_effect=lambda r: self.listed), \
             patch("consumer.deploy_watch.open_deploy_failure_issues", side_effect=lambda r: self.issues), \
             patch("consumer.waiting._read_edges", side_effect=lambda t: (self.targets.get(t[1], []), "")), \
             patch("consumer.intake.may_work_issue", side_effect=lambda r, n, *a: self.allowed if n == 7 else True), \
             patch("consumer.waiting.current_issue_view", return_value=(False, [waiting.STATE_WAITING])), \
             patch("consumer.waiting.find_record", return_value=(1, rec)), \
             patch("consumer.waiting._clear"), \
             patch("consumer.escalate.fail_on_fault", return_value=True) as failed:
            if assess:
                return stall.assess({"repo": "o/r", "number": number, "labels": set(), "rec": rec})[0]
            return waiting.recheck(waiting.Item("o/r", number)), failed.called

    def test_it_waits_for_a_later_deploy_while_an_issue_is_on_the_failure(self):
        self.issues = [self.tracker(7)]
        out, failed = self.recheck()
        self.assertIn("tracked in o/r#7", out)
        self.assertFalse(failed)
        self.assertEqual(self.recheck(assess=True), "external")  # the stall check does not call it impossible

    def test_with_no_issue_on_it_the_failed_deploy_is_routed(self):
        for issues in ([], [self.tracker(7, workflow="CI")], [self.tracker(7, branch="other")], [{"number": 7, "body": ""}]):
            with self.subTest(issues=issues):
                self.issues = issues
                self.assertTrue(self.recheck()[1])
        self.assertEqual(self.recheck(assess=True), "impossible")

    def test_an_item_never_waits_on_an_issue_that_waits_on_it(self):
        self.issues = [self.tracker(5)]  # the deploy-failure issue itself, whose own fix failed to deploy
        self.assertTrue(self.recheck()[1])
        self.issues = [self.tracker(5), self.tracker(7)]  # two of them would hold each other
        self.assertTrue(self.recheck()[1])
        self.issues, self.targets = [self.tracker(7)], {7: [("o/r", 6)], 6: [("o/r", 5)]}  # its epic, by a milestone
        self.assertTrue(self.recheck()[1])

    def test_an_issue_the_fleet_does_not_work_holds_nothing(self):
        self.issues, self.allowed = [self.tracker(7)], False
        self.assertTrue(self.recheck()[1])

    def test_an_unreadable_answer_is_never_no_issue(self):
        from consumer.reads import COULD_NOT_READ

        self.issues = COULD_NOT_READ
        self.assertFalse(self.recheck()[1])
        self.issues, self.listed = [self.tracker(7)], None
        self.assertFalse(self.recheck()[1])
        self.listed, self.allowed = [], COULD_NOT_READ
        self.issues = [self.tracker(7, workflow="deploy.yml")]
        self.assertFalse(self.recheck()[1])
        self.path = "error"
        self.assertFalse(self.recheck()[1])
        self.assertEqual(self.recheck(assess=True), "external")


class PluginFailedDeliveryTest(unittest.TestCase):
    """A plugin item whose vendoring instance's deploy failed: the deploy-failure issue is looked for on that
    instance, through the real delivered() of a plugin repo."""

    PLUGIN, FIRST, SECOND = "o/biffo-plugin-scout", "o/platform", "o/second"

    def setUp(self):
        self.base = config.get().base_branch
        self.issues, self.broken, self.unread = {}, {self.FIRST}, set()

    def tracker(self, number):
        return {"number": number, "body": f"x\nWorkflow: Deploy Application\nBranch: {self.base}\n"}

    def recheck(self, assess=False, reason=None):
        rec = {"targets": [], "checks": [("delivered", (self.PLUGIN, SHA))],
               "reason": reason or deploy_gate.wait_reason(9, "dev")}

        def read(repo, path, ref=None):
            if path == "biffo.plugin.json":
                return ("ok", '{"name": "scout"}') if repo == self.PLUGIN else ("absent", None)
            return "ok", json.dumps({"sha": SHA})

        def deploy(repo, workflow, sha):
            if repo in self.unread:
                return {"ok": False, "evidence": "error: could not be read"}
            return {"ok": False, "evidence": "failure", "failed": True} if repo in self.broken \
                else {"ok": True, "evidence": "success"}

        with patch("consumer.checks._read_file", side_effect=read), \
             patch("consumer.repos.load_enabled_repos",
                   return_value=frozenset({self.PLUGIN, self.FIRST, self.SECOND})), \
             patch("consumer.checks._last_commit_touching", return_value="d" * 40), \
             patch("consumer.checks.workflow_succeeded", side_effect=deploy), \
             patch("consumer.deploy_gate.deploy_workflows", return_value=["deploy.yml"]), \
             patch("consumer.checks.list_workflows", return_value=[("deploy.yml", "Deploy Application")]), \
             patch("consumer.deploy_watch.open_deploy_failure_issues",
                   side_effect=lambda r: self.issues.get(r, [])), \
             patch("consumer.waiting._read_edges", return_value=([], "")), \
             patch("consumer.intake.may_work_issue", return_value=True), \
             patch("consumer.waiting.current_issue_view", return_value=(False, [waiting.STATE_WAITING])), \
             patch("consumer.waiting.find_record", return_value=(1, rec)), \
             patch("consumer.waiting._clear"), \
             patch("consumer.escalate.fail", return_value=True) as self.check_failed, \
             patch("consumer.escalate.fail_on_fault", return_value=True) as failed:
            if assess:
                return stall.assess({"repo": self.PLUGIN, "number": 5, "labels": set(), "rec": rec})[0]
            out = waiting.recheck(waiting.Item(self.PLUGIN, 5))
            self.faults = [c.args[3].detail for c in failed.call_args_list]
            return out, failed.called

    def test_it_waits_while_an_issue_on_the_instance_covers_the_failure(self):
        self.issues = {self.FIRST: [self.tracker(7)]}
        out, failed = self.recheck()
        self.assertIn("tracked in o/platform#7", out)
        self.assertFalse(failed)
        self.assertEqual(self.recheck(assess=True), "external")

    def test_with_no_issue_on_the_instance_it_is_routed(self):
        for issues in ({}, {self.PLUGIN: [self.tracker(7)]}, {self.SECOND: [self.tracker(8)]}):
            with self.subTest(issues=issues):
                self.issues = issues
                self.assertTrue(self.recheck()[1])
        self.assertEqual(self.recheck(assess=True), "impossible")

    def test_the_fault_names_each_failed_instance_not_the_plugin_repo(self):
        self.broken = {self.FIRST, self.SECOND}
        for reason in (None, waiting.DISPATCH_WAIT_REASON):
            with self.subTest(reason=reason):
                self.assertTrue(self.recheck(reason=reason)[1])
                named = f"{self.FIRST}, {self.SECOND}"
                self.assertEqual(self.faults, [f"the delivery deploy of merge commit {SHA} failed in {named}"])

    def test_a_failed_check_outside_a_deploy_wait_names_each_failed_instance(self):
        self.broken = {self.FIRST, self.SECOND}
        self.recheck(reason="waits on the delivery")
        cause = self.check_failed.call_args.args[3]
        self.assertIn(f"failed in {self.FIRST}, {self.SECOND} and can no longer be met", cause)
        self.assertEqual(self.check_failed.call_args.args[4], cause)

    def test_every_failed_instance_needs_its_own_issue(self):
        self.broken = {self.FIRST, self.SECOND}
        self.issues = {self.FIRST: [self.tracker(7)]}
        self.assertTrue(self.recheck()[1])
        self.issues[self.SECOND] = [self.tracker(8)]
        out, failed = self.recheck()
        self.assertIn("tracked in o/platform#7, o/second#8", out)
        self.assertFalse(failed)

    def test_an_unread_instance_beside_a_covered_failure_is_not_routed(self):
        self.issues, self.unread = {self.FIRST: [self.tracker(7)]}, {self.SECOND}
        out, failed = self.recheck()
        self.assertIn("could not be read", out)
        self.assertFalse(failed)


class DeployOutcomeTest(unittest.TestCase):
    def recheck(self, deploy_met, failed, written_ok=True):
        rec = {"targets": [], "checks": [CHECK], "reason": deploy_gate.wait_reason(9, "dev")}
        item = waiting.Item("o/r", 5)
        with patch("consumer.waiting.current_issue_view", return_value=(False, [waiting.STATE_WAITING])), \
             patch("consumer.waiting.find_record", return_value=(1, rec)), \
             patch("consumer.waiting.check_met", return_value=waiting.FAILED if failed else deploy_met), \
             patch("consumer.waiting._clear") as cleared, \
             patch("consumer.waiting._write_record", return_value=True) as written, \
             patch("consumer.waiting.transition", return_value=True) as moved, \
             patch("consumer.deploy_gate.unverified_at_merge", return_value=""), \
             patch("consumer.waiting._gh_json", return_value={"body": "Refs #5", "head": {"ref": "fix"}}), \
             patch("consumer.escalate.fail_on_fault", return_value=written_ok) as gap, \
             patch("consumer.verify.verify_from_merged_pr", return_value="verified") as ver, \
             patch("consumer.deploy_gate.check_closure_from_merged_pr") as closure:
            out = waiting.recheck(item)
        self.written, self.moved, self.cleared = written, moved, cleared
        return out, ver, gap, closure

    def test_deploy_success_runs_verifier_once(self):
        out, ver, gap, _ = self.recheck(True, False)
        ver.assert_called_once_with("o/r", 9, "Refs #5", "dev", "fix", "", 5)
        gap.assert_not_called()
        self.assertIn("verified", out)
        self.moved.assert_not_called()  # the issue stays `waiting` while the verifier runs
        self.assertEqual(self.written.call_args.args[2:], ([], deploy_gate.wait_reason(9, "dev")))
        self.assertNotIn("checks", self.written.call_args.kwargs)  # the met deploy check is dropped: no re-run

    def test_deploy_failure_routes_as_fault_and_skips_verifier(self):
        out, ver, gap, closure = self.recheck(False, True)
        ver.assert_not_called()
        closure.assert_not_called()
        gap.assert_called_once()
        self.assertEqual(gap.call_args[0][3].kind, "deploy failure")
        self.cleared.assert_called_once()

    def test_a_failure_that_could_not_be_written_keeps_the_wait(self):
        out, ver, _, _ = self.recheck(False, True, written_ok=False)
        self.assertIn("wait kept", out)
        self.cleared.assert_not_called()
        ver.assert_not_called()

    def test_deploy_still_running_keeps_waiting(self):
        out, ver, gap, _ = self.recheck(False, False)
        ver.assert_not_called()
        gap.assert_not_called()
        self.assertIn("still waiting", out)


if __name__ == "__main__":
    unittest.main()
