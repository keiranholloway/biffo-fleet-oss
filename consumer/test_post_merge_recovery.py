"""The post-merge step must reach the closer even when its first run is cut off.

The implementer's PR makes its issue `waiting` on it (waiting.POST_MERGE_REASON); the merge meets the wait and the
waiting re-check runs the step with the issue still `waiting`, so one cut off runs again at the next re-check.
Issues sat with their PR merged and no closer run. A fleet merge requests a self-deploy
just before the step, so the verifier ran in a draining poller and the closer could not start; a rate limit made
fetch_issue() fail; an evidence comment failed to post.
"""
import json
import threading
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from consumer import lease, pool, poll, self_deploy, waiting
from consumer.pool import Dispatcher
from consumer.transition import Item


def _ago(**kw) -> str:
    return (datetime.now(timezone.utc) - timedelta(**kw)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pr(number, issue, merged_at=None, state="closed"):
    return {"number": number, "state": state, "merged_at": merged_at, "pull_request": {}, "body": f"Refs #{issue}",
            "merge_commit_sha": "a" * 40, "base": {"ref": "main"}, "head": {"ref": f"fleet/issue-{issue}"}}


class FakeSqs:
    def __init__(self):
        self.deleted = []

    def delete_message(self, QueueUrl, ReceiptHandle):
        self.deleted.append(ReceiptHandle)


class DrainingMergeTest(unittest.TestCase):
    """A merge event handled by a draining poller runs nothing and is left for the restarted poller."""

    def setUp(self):
        self.d = Dispatcher(2)
        pool.set_dispatcher(self.d)
        self.addCleanup(pool.set_dispatcher, None)
        for p in (mock.patch.object(poll, "verify", return_value=True),
                  mock.patch.object(poll, "load_enabled_repos", return_value={"o/r"}),
                  mock.patch.object(poll, "record_delivery"),
                  mock.patch.object(waiting, "recheck_waiters", return_value=[]),
                  mock.patch.object(waiting, "awaits_merge", return_value=False),
                  mock.patch.object(poll, "check_merged_pr", return_value="no completed failed checks")):
            p.start()
            self.addCleanup(p.stop)

    def test_merge_while_draining_is_deferred_whole(self):
        body = json.dumps({"action": "closed", "repository": {"full_name": "o/r", "default_branch": "main"},
                           "pull_request": {**_pr(9, 5, _ago(minutes=1)), "merged": True, "title": "t",
                                            "head": {"ref": "fleet/issue-5", "sha": "b" * 40}}})
        message = {"Body": body, "ReceiptHandle": "h", "MessageId": "m", "MessageAttributes": {
            "x-github-event": {"StringValue": "pull_request"}, "x-hub-signature-256": {"StringValue": "x"},
            "x-github-delivery": {"StringValue": "d1"}}}
        sqs = FakeSqs()
        with mock.patch.object(self_deploy, "restart_requested", return_value=True), \
                mock.patch.object(poll, "verify_from_merged_pr") as verify_, \
                mock.patch.object(poll, "check_closure_from_merged_pr") as closure:
            self.d.submit(poll._process_message, sqs, "q", "s", message).result(5)
        verify_.assert_not_called()  # no evidence posted that a redelivery would then mistake for the handoff
        closure.assert_not_called()
        self.assertEqual(sqs.deleted, [])
        self.assertEqual(len(self.d.deferred_messages), 1)


class ClosureLeaseTest(unittest.TestCase):
    def test_a_running_post_merge_step_is_not_run_twice(self):
        with lease.hold(lease.closure_lease("o/r", 5)) as held, \
                mock.patch.object(poll, "check_closure_from_merged_pr") as closure:
            self.assertTrue(held)
            ran = poll.after_merge("o/r", _pr(9, 5, _ago(hours=2)), wait=False)
        self.assertFalse(ran)
        closure.assert_not_called()


class PostMergeWaitTest(unittest.TestCase):
    """Issue o/r#5 waits on its PR o/r#9 for the post-merge step."""

    def recheck(self, pulls, after=(True, set()), held=False, step=None, issues=()):
        """`pulls`: {n: PR json or None (unreadable)}; `issues`: numbers of plain issue targets (closed, met)."""
        record = {"targets": [("o/r", n) for n in (*issues, *pulls)], "reason": waiting.POST_MERGE_REASON}

        def read(repo, args):
            kind, n = args[1].rsplit("/", 2)[-2:]
            n = int(n)
            if kind == "issues":
                if n in issues:
                    return {"number": n, "state": "closed"}
                return {"number": n, "state": "closed", "pull_request": {}} if pulls[n] is not None else None
            return pulls[n]

        views = iter([(False, {"waiting"}), after])
        self.transitions = []
        patches = [mock.patch.object(waiting, "current_issue_view", side_effect=lambda r, n: next(views)),
                   mock.patch.object(waiting, "find_record", return_value=(1, record)),
                   mock.patch.object(waiting, "is_met", return_value=True),
                   mock.patch.object(waiting, "_gh_json", side_effect=read),
                   mock.patch.object(waiting, "transition", side_effect=lambda i, s, *a, **k: self.transitions.append(s)),
                   mock.patch.object(waiting, "_clear"),
                   mock.patch.object(poll, "run_post_merge", return_value="CLOSE: closed", side_effect=step),
                   mock.patch("consumer.escalate.fail", return_value=True)]
        mocks = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)
        if held:
            with lease.hold(lease.closure_lease("o/r", 5)):
                outcome = waiting.recheck(Item("o/r", 5))
        else:
            outcome = waiting.recheck(Item("o/r", 5))
        return outcome, mocks[5], mocks[6], mocks[7]

    def test_a_merged_fleet_pr_runs_the_post_merge_step_with_no_awaiting_label(self):
        outcome, clear, step, fail = self.recheck({9: _pr(9, 5, _ago(minutes=1))})
        self.assertEqual(outcome, "CLOSE: closed")
        self.assertEqual(step.call_args.args[1]["number"], 9)
        self.assertEqual(self.transitions, [])  # the issue stays `waiting` while the step runs: no transient label
        clear.assert_called_once_with(Item("o/r", 5), met=True)
        fail.assert_not_called()

    def test_a_closer_that_goes_to_needs_human_clears_the_wait(self):
        _, clear, step, _ = self.recheck({9: _pr(9, 5, _ago(minutes=1))}, after=(False, {"needs-human"}))
        step.assert_called_once()
        clear.assert_called_once_with(Item("o/r", 5), met=True)

    def test_a_step_cut_off_keeps_the_wait_so_the_next_recheck_runs_it_again(self):
        _, clear, step, _ = self.recheck({9: _pr(9, 5, _ago(minutes=1))}, after=(False, {"waiting"}))
        step.assert_called_once()
        clear.assert_not_called()

    def test_the_newest_merged_pr_is_the_one_run(self):
        _, _, step, _ = self.recheck({9: _pr(9, 5, _ago(hours=30)), 12: _pr(12, 5, _ago(hours=2))})
        self.assertEqual(step.call_args.args[1]["number"], 12)

    def test_a_pr_closed_without_merging_goes_to_needs_human(self):
        outcome, _, step, fail = self.recheck({9: _pr(9, 5)})
        step.assert_not_called()
        fail.assert_called_once()
        self.assertEqual(fail.call_args.args[1:3], ("waiting", "PR_CLOSED"))
        self.assertIn("needs-human", outcome)

    def test_a_draining_poller_leaves_the_wait_for_the_startup_recheck(self):
        outcome, clear, _, _ = self.recheck({9: _pr(9, 5, _ago(minutes=1))}, step=lambda *a, **k: pool.defer("draining"))
        self.assertIn("deferred", outcome)
        clear.assert_not_called()
        self.assertFalse(pool.deferred_on_this_thread())

    def test_a_post_merge_wait_on_a_closed_issue_and_a_merged_pr_runs_the_step_for_the_pr(self):
        outcome, clear, step, fail = self.recheck({9: _pr(9, 5, _ago(minutes=1))}, issues=(4,))
        self.assertEqual(outcome, "CLOSE: closed")
        self.assertEqual(step.call_args.args[1]["number"], 9)
        fail.assert_not_called()

    def test_an_unreadable_target_goes_to_needs_human_with_the_error(self):
        outcome, clear, step, fail = self.recheck({9: None})
        step.assert_not_called()
        clear.assert_not_called()
        fail.assert_called_once()
        self.assertEqual(fail.call_args.args[1:3], ("waiting", "TARGET_UNREADABLE"))
        self.assertIn("o/r#9", fail.call_args.args[3])
        self.assertIn("could not be read", fail.call_args.args[3])
        self.assertIn("needs-human", outcome)

    def test_a_closed_issue_target_never_stops_the_step_for_the_merged_pr(self):
        issue = {"number": 4, "state": "closed", "body": "dep"}
        outcome, clear, step, fail = self.recheck({4: issue, 9: _pr(9, 5, _ago(minutes=1))})
        self.assertEqual(step.call_args.args[1]["number"], 9)
        fail.assert_not_called()
        self.assertEqual(outcome, "CLOSE: closed")

    def test_a_running_post_merge_step_is_not_run_twice(self):
        outcome, clear, step, _ = self.recheck({9: _pr(9, 5, _ago(minutes=1))}, held=True)
        step.assert_not_called()
        self.assertIn("already running", outcome)


class MergeEventTest(unittest.TestCase):
    """The merge event leaves an issue waiting on its PR to the waiting re-check, so the step never runs twice."""

    def deliver(self, awaits):
        body = json.dumps({"action": "closed", "repository": {"full_name": "o/r", "default_branch": "main"},
                           "pull_request": {**_pr(9, 5, _ago(minutes=1)), "merged": True, "title": "t",
                                            "head": {"ref": "fleet/issue-5", "sha": "b" * 40}}})
        attributes = {"x-github-event": {"StringValue": "pull_request"}, "x-hub-signature-256": {"StringValue": "x"},
                      "x-github-delivery": {"StringValue": "d1"}}
        with mock.patch.object(poll, "verify", return_value=True), \
                mock.patch.object(poll, "load_enabled_repos", return_value={"o/r"}), \
                mock.patch.object(poll, "check_merged_pr", return_value="no completed failed checks"), \
                mock.patch.object(self_deploy, "is_fleet_merge", return_value=False), \
                mock.patch.object(waiting, "recheck_waiters", return_value=[]) as rechecked, \
                mock.patch.object(waiting, "awaits_merge", return_value=awaits), \
                mock.patch.object(poll, "after_merge") as after:
            poll.handle_message("s", body, attributes)
        return rechecked, after

    def test_an_issue_waiting_on_the_merged_pr_gets_its_step_from_the_recheck(self):
        rechecked, after = self.deliver(awaits=True)
        rechecked.assert_any_call("o/r", 9)
        after.assert_not_called()

    def test_an_issue_not_waiting_on_it_gets_its_step_from_the_merge_event(self):
        _, after = self.deliver(awaits=False)
        after.assert_called_once()


if __name__ == "__main__":
    unittest.main()
