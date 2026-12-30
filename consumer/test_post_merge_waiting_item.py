"""The post-merge step of a waiting item runs on that item, and cannot repeat for ever.

Three duplicate issues waited on one PR whose body named only the first. The step found its issue from the PR body,
so the closer ran on the closed first issue every check pass and the other two never cleared.
"""
import contextlib
import unittest
from unittest import mock

from consumer import budget, closure, deploy_gate, no_verdict, poll, retry, self_deploy, verify, waiting
from consumer.capability_gap import FLEET_REPO
from consumer.transition import Item

PR = {"number": 9, "state": "closed", "merged_at": "2026-01-01T00:00:00Z", "pull_request": {}, "body": "Refs #1",
      "merge_commit_sha": "a" * 40, "base": {"ref": "main"}, "head": {"ref": "fleet/issue-1"}}


class Base(unittest.TestCase):
    def setUp(self):
        self.records = {}
        self.states = {}
        self.labels = {}
        retry.reset()
        self.addCleanup(retry.reset)
        self.addCleanup(no_verdict.reset)
        no_verdict.reset()
        self.patch(waiting, "find_record", side_effect=lambda i: (1, dict(self.records[i.number]))
                   if i.number in self.records else (None, None))
        self.patch(waiting, "_write_record", side_effect=self.write)
        self.patch(waiting, "transition", side_effect=self.move)
        self.patch(waiting, "current_issue_view", side_effect=self.view)
        self.patch(closure, "current_issue_view", create=True, side_effect=self.view)
        self.patch(waiting, "is_met", side_effect=lambda t, repo=None: t[1] == PR["number"])
        self.patch(waiting, "enter_stateless")
        self.patch(waiting, "_gh_json", side_effect=self.gh_json)

    def patch(self, target, name, **kw):
        p = mock.patch.object(target, name, **kw)
        m = p.start()
        self.addCleanup(p.stop)
        return m

    def waits(self, number, targets=(("o/r", 9),), **extras):
        self.records[number] = {"targets": list(targets), "reason": waiting.POST_MERGE_REASON, **extras}
        self.states[number], self.labels[number] = "OPEN", {"waiting"}

    def write(self, item, cid, targets, reason, **extras):
        self.records[item.number] = {"targets": list(targets), "reason": reason, **extras}
        return True

    def move(self, item, state, *a, **k):
        self.labels[item.number] = {state} if state else set()
        return True

    def view(self, repo, number):
        return self.states.get(number) == "CLOSED", set(self.labels.get(number, ()))

    def gh_json(self, repo, args):
        if args[1].endswith("/issues/9") or args[1].endswith("/pulls/9"):
            return dict(PR)
        return None

    def issue(self, repo, number, **kw):
        return {"title": f"t{number}", "body": "", "state": self.states.get(number, "OPEN")}


class WaitingItemTest(Base):
    def setUp(self):
        super().setUp()
        self.judged = []
        self.patch(self_deploy, "restart_requested", return_value=False)
        self.patch(closure, "unverified_at_merge", return_value="")
        self.patch(deploy_gate, "unverified_at_merge", return_value="")
        for module in (closure, verify, deploy_gate):
            self.patch(module, "fetch_issue", side_effect=self.issue)
        self.patch(closure, "check_issue_closure", side_effect=self.judge)

    def judge(self, repo, number, *a, **k):
        self.judged.append(number)
        self.states[number], self.labels[number] = "CLOSED", set()
        return "CLOSE: closed"

    def test_three_waiting_issues_one_pr_naming_the_first(self):
        for n in (1, 2, 3):
            self.waits(n)
        for _ in range(3):
            for n in (1, 2, 3):
                waiting.recheck(Item("o/r", n))
        self.assertEqual(self.judged, [1, 2, 3])
        self.assertEqual([n for n in (1, 2, 3) if "waiting" in self.labels[n]], [])

    def test_the_step_after_a_deploy_runs_on_the_item_that_waited(self):
        self.waits(2)
        deploy_gate.release_after_deploy(Item("o/r", 2), 9, "main")
        self.assertEqual(self.judged, [2])


class ClosedIssueTest(Base):
    def setUp(self):
        super().setUp()
        self.states[1] = "CLOSED"
        self.agents = [self.patch(closure, "checkout_pr"), self.patch(closure, "run_closure_check"),
                       self.patch(verify, "checkout_pr"), self.patch(verify, "run_verifier")]
        self.posts = [self.patch(closure, "post_issue_comment"), self.patch(verify, "post_issue_comment")]
        self.patch(self_deploy, "restart_requested", return_value=False)
        self.patch(closure, "unverified_at_merge", return_value="")
        for module in (closure, verify, deploy_gate):
            self.patch(module, "fetch_issue", side_effect=lambda r, n, **k: {
                "title": "t", "body": "## Done when\n- [ ] (live) it answers", "state": "CLOSED"})

    def test_no_agent_and_no_comment_on_the_post_merge_path(self):
        outcome = poll.run_post_merge("o/r", PR, "test")
        self.assertIn("closed", outcome)
        for m in (*self.agents, *self.posts):
            m.assert_not_called()

    def test_no_closer_starts_from_any_other_caller(self):
        outcome = closure.check_issue_closure("o/r", 1, "t", "b", "main")
        self.assertIn("closed", outcome)
        for m in (*self.agents, *self.posts):
            m.assert_not_called()


class UnchangedStepTest(Base):
    def assert_stops_at_the_budget(self, step):
        self.patch(budget, "latest_progress", return_value=None)
        with mock.patch("consumer.issue_state.current_issue_labels", side_effect=lambda r, n: set(self.labels[n])), \
                mock.patch("consumer.routes.apply_route",
                           side_effect=lambda a, o, r, n, **k: self.move(Item(r, n), "needs-human")) as route:
            for _ in range(20):
                waiting.recheck(Item("o/r", 2))
        self.assertEqual(step.call_count, budget.limit())
        route.assert_called_once()
        self.assertEqual(self.labels[2], {"needs-human"})

    def test_repeated_passes_stop_at_the_budget(self):
        self.waits(2)
        self.assert_stops_at_the_budget(self.patch(poll, "run_post_merge", return_value="nothing to do"))

    def test_the_step_after_a_deploy_stops_at_the_budget_too(self):
        self.waits(2, targets=())
        self.records[2]["reason"] = deploy_gate.wait_reason(9, "main")
        self.patch(deploy_gate, "never_deploys", return_value=False)
        self.assert_stops_at_the_budget(self.patch(deploy_gate, "release_after_deploy", return_value="nothing to do"))


class HeldByGapTest(Base):
    def test_repeated_passes_post_nothing(self):
        self.waits(2, targets=(("o/r", 9), (FLEET_REPO, 77)),
                   no_verdict={"closer": {"input": "k", "runs": 2, "gap": 77, "resume": no_verdict.RESUME_CLOSER}})
        self.patch(waiting, "read_target", return_value={"state": "open", "labels": [], "is_pr": False})
        self.patch(no_verdict, "input_key", return_value="k")
        filed = self.patch(no_verdict, "_file_gap")
        posted = self.patch(closure, "post_issue_comment")
        ran = self.patch(closure, "run_closure_check")
        for name in ("checkout_pr", "write_dispatch_status", "install_dependencies", "cleanup", "env_for",
                     "owner_input", "with_fleet_record", "fleet_evidence_for", "default_branch_ci_evidence",
                     "build_closure_brief", "_open_milestones"):
            self.patch(closure, name, return_value="")
        self.patch(closure, "owner_input")
        self.patch(closure, "_counted_by_watcher", return_value=contextlib.nullcontext(None))
        step = self.patch(poll, "run_post_merge")
        for _ in range(3):
            self.assertIn("still waiting", waiting.recheck(Item("o/r", 2)))
            self.assertTrue(no_verdict.waited(closure.check_issue_closure("o/r", 2, "t", "b", "main")))
        for m in (filed, posted, ran, step):
            m.assert_not_called()


if __name__ == "__main__":
    unittest.main()
