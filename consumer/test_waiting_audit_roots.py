"""Root causes behind `waiting` items with no path to closure (from an audit of all enabled repos): a
stateless blocker nothing picks up (R1), a dispatched run of a path-filtered push workflow that cannot carry the
change (R2), a disabled workflow (R3), a deploy wait in a repo that never deploys (R4), and an issue waiting on its
own PR that would be re-implemented when the PR merges (R7)."""
from __future__ import annotations

import json
import unittest
from unittest.mock import MagicMock, patch

from consumer import checks, deploy_gate, dev_dispatch, open_pr_dependency, waiting
from consumer.test_runnable_waits import SHA, Gh, decide
from consumer.transition import Item


def cp(code, out):
    return MagicMock(returncode=code, stdout=out, stderr="")


class StatelessBlockerTest(unittest.TestCase):
    """R1: out-of-scope filings that skipped triage, and an item whose `parked`
    label was retired, had no state, so the six items waiting on them could never move."""

    def setUp(self):
        waiting._entered.clear()
        waiting._to_triage.clear()

    def enter(self, info, dispatcher=True):
        with patch("consumer.waiting.load_enabled_repos", return_value={"o/r"}), \
             patch("consumer.waiting.read_target", return_value=info), \
             patch("consumer.pool.get_dispatcher", return_value=object() if dispatcher else None), \
             patch("consumer.pool.submit_background") as submit:
            sent = waiting.enter_stateless([("o/r", 553)])
        return sent, submit

    def test_an_open_stateless_target_is_handed_on_once_to_be_triaged(self):
        sent, submit = self.enter({"state": "open", "labels": ["lane:in-repo"], "is_pr": False})
        self.assertEqual(sent, [("o/r", 553)])
        submit.assert_called_once()
        self.assertEqual(submit.call_args.args[0], waiting._recheck_one)  # the existing handoff, no new one
        self.assertIn(("o/r", 553), waiting._to_triage)
        again, submit = self.enter({"state": "open", "labels": [], "is_pr": False})
        self.assertEqual(again, [])  # at most once per STATELESS_ENTRY_SECONDS
        submit.assert_not_called()

    def test_a_target_with_a_state_an_epic_a_pr_or_a_closed_issue_is_left_alone(self):
        for info in ({"state": "open", "labels": ["needs-human"], "is_pr": False},
                     {"state": "open", "labels": ["epic"], "is_pr": False},
                     {"state": "open", "labels": [], "is_pr": True},
                     {"state": "closed", "labels": [], "is_pr": False}):
            waiting._entered.clear()
            sent, submit = self.enter(info)
            self.assertEqual(sent, [], info)
            submit.assert_not_called()

    def test_the_handed_on_target_is_triaged_as_a_new_issue(self):
        waiting._to_triage.add(("o/r", 1917))
        issue = {"title": "Delete the ADR-0018 path", "body": "work", "user": {"login": "example-owner", "type": "User"}}
        with patch("consumer.waiting._gh_json", side_effect=[issue, {"default_branch": "dev"}]), \
             patch("consumer.poll.issue_author_trusted", return_value=(True, "trusted")), \
             patch("consumer.poll.dispatch_issue_triage", return_value="triage: READY") as triage:
            out = waiting.recheck(Item("o/r", 1917))
        triage.assert_called_once()
        self.assertEqual(triage.call_args.args[:2], ("o/r", 1917))
        self.assertIn("triage: READY", out)
        self.assertNotIn(("o/r", 1917), waiting._to_triage)

    def test_an_outsiders_stateless_issue_is_not_triaged(self):
        waiting._to_triage.add(("o/r", 7))
        issue = {"title": "t", "body": "b", "user": {"login": "stranger", "type": "User"}}
        with patch("consumer.waiting._gh_json", side_effect=[issue, {"default_branch": "main"}]), \
             patch("consumer.poll.is_repo_maintainer", return_value=False), \
             patch("consumer.poll.dispatch_issue_triage") as triage, \
             patch("consumer.escalate.fail") as fail:
            out = waiting.recheck(Item("o/r", 7))
        triage.assert_not_called()
        fail.assert_not_called()
        self.assertIn("not triaged", out)

    def test_a_stateless_capability_issue_triage_would_skip_is_shown_at_needs_human(self):
        waiting._to_triage.add(("example-owner/biffo-fleet", 553))
        issue = {"title": "Template-ownership routing rejects", "body": "<!-- x -->\nBlocker class: FLEET FAULT\n"}
        with patch("consumer.waiting._gh_json", side_effect=[issue, {"default_branch": "main"}]), \
             patch("consumer.poll.dispatch_issue_triage") as triage, \
             patch("consumer.escalate.fail", return_value=True) as fail:
            out = waiting.recheck(Item("example-owner/biffo-fleet", 553))
        triage.assert_not_called()
        fail.assert_called_once()
        self.assertIn("needs-human", out)

    def test_a_waiter_on_a_stateless_target_keeps_waiting_and_hands_the_target_on(self):
        rec = {"targets": [("o/r", 553)], "reason": waiting.CLOSER_PENDING_REASON}
        with patch("consumer.waiting.current_issue_view", return_value=(False, [waiting.STATE_WAITING])), \
             patch("consumer.waiting.find_record", return_value=(1, rec)), \
             patch("consumer.waiting.is_met", return_value=False), \
             patch("consumer.waiting.enter_stateless") as enter:
            out = waiting.recheck(Item("o/r", 590))
        enter.assert_called_once_with([("o/r", 553)])
        self.assertTrue(out.startswith("still waiting on"))


class PathFilteredPushTest(unittest.TestCase):
    """R2: a dispatch-only workflow is still dispatched; a push workflow excluded by its path filter is refused."""

    def test_a_dispatch_only_workflow_is_still_dispatched(self):
        self.assertEqual(decide(Gh("on:\n  workflow_dispatch: {}\n"))[0], dev_dispatch.MOVED)

    def test_a_push_excluded_by_its_paths_is_refused_and_never_dispatched(self):
        gh = Gh("on:\n  push:\n    branches: [dev]\n    paths: [biffo.plugin.json]\n  workflow_dispatch:\n")
        outcome, _, why = decide(gh)
        self.assertEqual(outcome, dev_dispatch.REFUSED)
        self.assertIn("no run of it will carry this change", why)
        self.assertEqual(gh.posted, [])


class DisabledWorkflowTest(unittest.TestCase):
    """R3: An item waited on Deploy, which is `disabled_manually`; nothing would ever start it."""

    @patch("consumer.checks.env_for", return_value={})
    @patch("consumer.checks.subprocess.run")
    def test_a_disabled_workflow_with_no_success_is_failed(self, run, _env):
        def fake(cmd, **kw):
            url = cmd[2]
            if url.endswith("/actions/workflows/deploy.yml"):
                return cp(0, "disabled_manually\n")
            if "head_sha=" in url or "branch=" in url:
                return cp(0, json.dumps({"workflow_runs": []}))
            if url == "repos/o/r":
                return cp(0, "main\n")
            return MagicMock(returncode=1, stdout="", stderr="unexpected")
        run.side_effect = fake
        res = checks.workflow_succeeded("o/r", "deploy.yml", "9" * 40)
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("failed"), res)
        self.assertIn("disabled_manually", res["evidence"])

    def test_a_disabled_workflow_is_never_dispatched(self):
        class DisabledGh(Gh):
            def __call__(self, args, repo, stdin=None):
                if args[-1] == "repos/o/r/actions/workflows/verify.yml":
                    import subprocess
                    return subprocess.CompletedProcess(args, 0, json.dumps({"state": "disabled_manually"}), "")
                return super().__call__(args, repo, stdin)
        gh = DisabledGh("on:\n  workflow_dispatch: {}\n")
        outcome, check, _ = decide(gh)
        self.assertEqual((outcome, check), (dev_dispatch.KEEP, ("workflow_succeeded", ("o/r", "verify.yml", SHA))))
        self.assertEqual(gh.posted, [])  # workflow_succeeded reports it failed; recheck() routes it on


class NeverDeploysTest(unittest.TestCase):
    """R4: An item waited on a template deploy-app run that never comes (every run is skipped)."""

    def test_the_template_never_deploys_and_has_no_deploy_workflow(self):
        with patch("consumer.waiting._gh_json") as gh:
            self.assertTrue(deploy_gate.never_deploys("example-owner/biffo-template"))
            self.assertIsNone(deploy_gate.deploy_workflow("example-owner/biffo-template"))
        gh.assert_not_called()

    def test_a_repo_whose_deploy_runs_are_all_skipped_never_deploys(self):
        workflows = {"workflows": [{"state": "active", "name": "Deploy Application", "path": ".github/workflows/deploy-app.yml"}]}
        skipped = {"workflow_runs": [{"conclusion": "skipped"}] * deploy_gate.NEVER_DEPLOYED_RUNS}
        mixed = {"workflow_runs": [{"conclusion": "skipped"}] * 4 + [{"conclusion": "success"}]}
        with patch("consumer.waiting._gh_json", side_effect=[workflows, skipped]):
            self.assertTrue(deploy_gate.never_deploys("o/r"))
        with patch("consumer.waiting._gh_json", side_effect=[workflows, mixed]):
            self.assertFalse(deploy_gate.never_deploys("o/r"))
        with patch("consumer.waiting._gh_json", return_value=None):
            self.assertFalse(deploy_gate.never_deploys("o/r"))  # unreadable: not known, so not assumed

    def test_an_existing_deploy_wait_in_the_template_runs_live_verification_now(self):
        check = ("workflow_succeeded", ("example-owner/biffo-template", "deploy-app.yml", "f" * 40))
        rec = {"targets": [], "checks": [check], "reason": deploy_gate.wait_reason(2441, "dev")}
        with patch("consumer.waiting.current_issue_view", return_value=(False, [waiting.STATE_WAITING])), \
             patch("consumer.waiting.find_record", return_value=(1, rec)), \
             patch("consumer.waiting.check_met", return_value=False), \
             patch("consumer.waiting._write_record", return_value=True), \
             patch("consumer.waiting._clear"), \
             patch("consumer.deploy_gate.release_after_deploy", return_value="live verification: ok") as release, \
             patch("consumer.waiting._retarget_unrunnable") as retarget:
            out = waiting.recheck(Item("example-owner/biffo-template", 2439))
        release.assert_called_once()
        self.assertEqual(release.call_args.args[1:], (2441, "dev"))
        retarget.assert_not_called()
        self.assertIn("live verification", out)


class OwnPrPostMergeTest(unittest.TestCase):
    """R7: An issue waited on its own PR as "Waiting on an open PR", so the merge would release it
    to `ready` and the implementer would rebuild merged work."""

    def test_a_wait_on_the_items_own_pr_takes_the_post_merge_reason(self):
        with patch("consumer.waiting.wait_on", return_value=True) as wait_on, \
             patch("consumer.open_pr_dependency.env_for", return_value={}), \
             patch("consumer.open_pr_dependency._run"):
            self.assertTrue(open_pr_dependency.depend_on_open_pr("o/r", 1551, 1648, references_issue=True))
        self.assertEqual(wait_on.call_args.args[2], waiting.POST_MERGE_REASON)

    def test_a_wait_on_another_pr_keeps_the_open_pr_reason(self):
        with patch("consumer.waiting.wait_on", return_value=True) as wait_on, \
             patch("consumer.open_pr_dependency._pr_held_live", return_value=False), \
             patch("consumer.open_pr_dependency.env_for", return_value={}), \
             patch("consumer.open_pr_dependency._run"):
            open_pr_dependency.depend_on_open_pr("o/r", 1551, 1700)
        self.assertEqual(wait_on.call_args.args[2], waiting.OPEN_PR_REASON)

    def test_an_existing_open_pr_wait_on_its_own_pr_takes_the_post_merge_step_not_ready(self):
        rec = {"targets": [("o/r", 1648)], "reason": waiting.OPEN_PR_REASON}
        pr = {"body": "Refs #1551", "headRefName": "fleet/issue-1551"}
        with patch("consumer.waiting.current_issue_view", return_value=(False, [waiting.STATE_WAITING])), \
             patch("consumer.waiting.find_record", return_value=(1, rec)), \
             patch("consumer.waiting.is_met", return_value=True), \
             patch("consumer.waiting._gh_json", return_value=pr), \
             patch("consumer.waiting._read", return_value=pr), \
             patch("consumer.waiting._post_merge", return_value="post-merge step") as post, \
             patch("consumer.waiting.transition") as transition:
            out = waiting.recheck(Item("o/r", 1551))
        post.assert_called_once()
        transition.assert_not_called()  # never released to `ready`
        self.assertEqual(out, "post-merge step")

    def test_an_open_pr_wait_on_someone_elses_pr_is_still_released_to_ready(self):
        rec = {"targets": [("o/r", 1700)], "reason": waiting.OPEN_PR_REASON}
        pr = {"body": "Adds the symbol", "headRefName": "feature/x"}
        with patch("consumer.waiting.current_issue_view", return_value=(False, [waiting.STATE_WAITING])), \
             patch("consumer.waiting.find_record", return_value=(1, rec)), \
             patch("consumer.waiting.is_met", return_value=True), \
             patch("consumer.waiting._gh_json", return_value=pr), \
             patch("consumer.waiting._read", return_value=pr), \
             patch("consumer.waiting._post_merge") as post, \
             patch("consumer.waiting._clear"), \
             patch("consumer.waiting.transition", return_value=True) as transition:
            out = waiting.recheck(Item("o/r", 1551))
        post.assert_not_called()
        transition.assert_called_once_with(Item("o/r", 1551), waiting.STATE_READY)
        self.assertEqual(out, "released to ready")


if __name__ == "__main__":
    unittest.main()
