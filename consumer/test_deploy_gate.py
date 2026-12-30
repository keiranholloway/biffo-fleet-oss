import unittest
from unittest.mock import patch

from consumer import deploy_gate, poll, waiting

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
