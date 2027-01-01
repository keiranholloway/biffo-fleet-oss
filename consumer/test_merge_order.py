"""Merge one approved PR at a time under strict protection; UNKNOWN is not a failure; no PR left stateless."""
import json
import unittest
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

from consumer import decide as D
from consumer import merge_order, waiting
from consumer._testing import no_review_open_module

REPO = "owner/service"

# example-service's `dev` protection as the fleet reads it: strict up-to-date plus six required contexts. The names
# are a reconstruction (the real protection was unreadable to the author's token), the shape is the real one.
DEV_PROTECTION = {
    "required_status_checks": {
        "strict": True,
        "contexts": ["Python", "JS", "Dependency Audit", "Release Guards", "Lint", "Typecheck"],
    },
}


def pr_row(number, status, created, head=None, labels=(), comments=()):
    return {"number": number, "createdAt": created, "headRefOid": head or f"sha{number}",
            "mergeStateStatus": status, "mergeable": "MERGEABLE",
            "labels": [{"name": l} for l in labels], "comments": list(comments)}


def setUpModule():
    no_review_open_module()


class FakeGh:
    """The open PRs of one repo under strict protection, with the protection read from DEV_PROTECTION."""

    def __init__(self, rows):
        self.rows = rows
        self.updated = []
        self.waits = []

    def strict(self):
        return DEV_PROTECTION["required_status_checks"]["strict"]


class MergeOrderTest(unittest.TestCase):
    def setUp(self):
        self.gh = FakeGh([pr_row(10, "BEHIND", "2031-10-06T09:00:00Z"), pr_row(11, "BEHIND", "2031-10-06T09:30:00Z")])
        self.assertTrue(self.gh.strict())
        verdicts = {n: {"token": "SURVIVES", "head": f"sha{n}"} for n in (10, 11)}
        self.patches = [
            patch("consumer.merge_order._open_prs", side_effect=lambda repo: self.gh.rows),
            patch("consumer.poll.stored_verdict", side_effect=lambda repo, n: verdicts.get(n)),
            patch("consumer.decide.update_branch", side_effect=lambda r, n: self.gh.updated.append(n) or True),
            patch("consumer.decide.head_after_update", side_effect=lambda r, n, old, **k: f"new{n}"),
            patch("consumer.waiting.wait_on", side_effect=lambda item, t, reason="", **k: self.gh.waits.append(
                (item.number, list(t), k.get("events"))) or True),
            patch("consumer.waiting.clear_waits", return_value=True),
            patch("consumer.poll.redispatch_pr", return_value="SURVIVES"),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def test_two_behind_survives_prs_exactly_one_is_updated(self):
        out = merge_order.advance(REPO, "test")
        self.assertEqual(self.gh.updated, [10])  # oldest first, the other is not updated
        self.assertIn((10, [], [("check_suite", "new10")]), self.gh.waits)
        self.assertIn((11, [10], None), self.gh.waits)  # waits for 10's merge, not for its own CI
        self.assertIn("#10", out)

    def test_the_second_is_not_touched_until_the_first_leaves_the_queue(self):
        merge_order.advance(REPO, "test")
        # 10 is now in flight (waiting on its suite), 11 waits on 10: a repeat changes nothing
        self.gh.rows = [pr_row(10, "BLOCKED", "2031-10-06T09:00:00Z", head="new10", labels=["waiting"],
                               comments=[]), pr_row(11, "BEHIND", "2031-10-06T09:30:00Z", labels=["waiting"])]
        with patch("consumer.poll.stored_verdict", side_effect=lambda r, n: {"token": "SURVIVES", "head": f"new{n}" if n == 10 else f"sha{n}"}), \
                patch("consumer.waiting.record_from_comments", return_value={"events": [("check_suite", "new10")]}):
            merge_order.advance(REPO, "test")
        self.assertEqual(self.gh.updated, [10])
        # 10 merged: the push finds 11 first in the order and moves it
        self.gh.rows = [pr_row(11, "BEHIND", "2031-10-06T09:30:00Z", labels=["waiting"])]
        with patch("consumer.waiting.record_from_comments", return_value={"reason": f"x; {merge_order.MERGE_ORDER_MARK}"}):
            merge_order.advance(REPO, "test")
        self.assertEqual(self.gh.updated, [10, 11])

    def test_a_clean_first_pr_is_merged_through_the_normal_path(self):
        self.gh.rows[0]["mergeStateStatus"] = "CLEAN"
        merge_order.advance(REPO, "test")
        self.assertEqual(self.gh.updated, [])
        from consumer import poll

        poll.redispatch_pr.assert_called_once()
        self.assertEqual(poll.redispatch_pr.call_args[0][:2], (REPO, 10))

    def test_conflicting_needs_human_and_other_verdicts_are_not_in_the_order(self):
        rows = [pr_row(1, "DIRTY", "2031-10-01T00:00:00Z"), pr_row(2, "BEHIND", "2031-10-01T01:00:00Z", labels=["needs-human"]),
                pr_row(3, "BEHIND", "2031-10-01T02:00:00Z"), pr_row(4, "BEHIND", "2031-10-01T03:00:00Z"),
                pr_row(5, "BEHIND", "2031-10-01T04:00:00Z", head="moved")]
        verdicts = {1: "SURVIVES", 2: "SURVIVES", 3: "BROKEN", 4: "SURVIVES-INCOMPLETE", 5: "SURVIVES"}
        with patch("consumer.poll.stored_verdict", side_effect=lambda r, n: {"token": verdicts[n], "head": f"sha{n}"}):
            q = merge_order.queue(REPO, rows)
        self.assertEqual([p["number"] for p in q], [4])

    def test_decide_waits_for_its_turn_instead_of_updating_when_another_pr_is_ahead(self):
        with patch("consumer.decide.pr_diff", return_value=""), patch("consumer.decide.current_head_sha", return_value="sha11"), \
                patch("consumer.decide.open_high_severity_codeql_alerts", return_value=[]), \
                patch("consumer.decide.squash_body_with_trailers", return_value=None), \
                patch("consumer.decide.merge", return_value=False), \
                patch("consumer.decide.merge_block_reason", return_value=(D.ACTION_BEHIND, "behind")):
            d = D.decide(REPO, 11, "SURVIVES", "sha11")
        self.assertEqual(self.gh.updated, [])
        self.assertEqual(d.action, D.ACTION_WAIT)
        self.assertIn((11, [10], None), self.gh.waits)


class FirstWithAStaleTurnWaitTest(MergeOrderTest):
    """A PR first in the order, red (BLOCKED), still `waiting` on its
    turn behind a PR that had left the order (at needs-human, or waiting on an issue). advance() read
    "first, BLOCKED, waiting" as "its checks are running" and moved nothing; every PR behind it was parked."""

    def first_blocked(self, record):
        self.gh.rows = [pr_row(10, "BLOCKED", "2031-10-06T09:00:00Z", labels=["waiting"]),
                        pr_row(11, "BEHIND", "2031-10-06T09:30:00Z", labels=["waiting"])]
        with patch("consumer.waiting.record_from_comments", return_value=record):
            return merge_order.advance(REPO, "test")

    def test_a_first_pr_still_waiting_on_its_turn_is_moved(self):
        from consumer import poll

        out = self.first_blocked({"targets": [(REPO, 9)], "reason": f"behind base; {merge_order.MERGE_ORDER_MARK} (after #9)"})
        waiting.clear_waits.assert_called()
        self.assertEqual(waiting.clear_waits.call_args[0][0].number, 10)
        poll.redispatch_pr.assert_called_once()
        self.assertEqual(poll.redispatch_pr.call_args[0][:2], (REPO, 10))
        self.assertIn("re-dispatched", out)

    def test_a_first_pr_waiting_on_its_own_check_suite_is_left_to_it(self):
        from consumer import poll

        out = self.first_blocked({"events": [("check_suite", "sha10")]})
        poll.redispatch_pr.assert_not_called()
        self.assertIn("checks are running", out)


class UnknownMergeStateTest(unittest.TestCase):
    def _gh_view(self, statuses):
        seq = list(statuses)

        def run(args, env=None):
            return MagicMock(returncode=0, stdout=json.dumps({"mergeStateStatus": seq.pop(0) if len(seq) > 1 else seq[0],
                                                              "reviewDecision": ""}))
        return run

    def _decide(self, statuses, merges):
        results = list(merges)
        with patch("consumer.decide.pr_diff", return_value=""), patch("consumer.decide.current_head_sha", return_value="abc"), \
                patch("consumer.decide.open_high_severity_codeql_alerts", return_value=[]), \
                patch("consumer.decide.squash_body_with_trailers", return_value=None), \
                patch("consumer.decide._run", side_effect=self._gh_view(statuses)), \
                patch("consumer.decide.env_for", return_value={}), patch("time.sleep") as sleep, \
                patch("consumer.decide.merge", side_effect=lambda *a, **k: results.pop(0)) as merge, \
                patch("consumer.waiting.wait_on", return_value=True) as wait_on, \
                patch("consumer.waiting.wait_for_merge_retry", return_value=True) as retry, \
                patch("consumer.transition.transition"):
            decision = D.decide(REPO, 5, "SURVIVES", "abc")
        return decision, merge, wait_on, retry, sleep

    def test_unknown_once_then_clean_is_merged_with_no_check_suite_wait(self):
        decision, merge, wait_on, retry, sleep = self._decide(["UNKNOWN", "CLEAN"], [False, True])
        self.assertTrue(decision.merged)
        self.assertEqual(merge.call_count, 2)
        wait_on.assert_not_called()
        retry.assert_not_called()
        sleep.assert_called_once()

    @patch("consumer.waiting.find_record", new=lambda *a, **k: (None, None))  # the fleet record is read: none
    def test_still_unknown_after_the_rereads_is_retried_later_not_a_check_suite_wait(self):
        with patch("consumer.pool.submit_background"):
            decision, merge, wait_on, retry, sleep = self._decide(["UNKNOWN"], [False])
        self.assertEqual(sleep.call_count, D.UNKNOWN_RETRIES)
        wait_on.assert_not_called()
        retry.assert_called_once()
        self.assertEqual(decision.action, D.ACTION_WAIT)


class NoStatelessExitTest(unittest.TestCase):
    """Every outcome of decide() for an open PR is a state label (waiting / needs-human) or WORKING (the lease)."""

    def run_outcome(self, token="SURVIVES", live="abc", reason=(D.ACTION_WAIT, "x"), merged=False, diff=""):
        states = []
        P = "consumer.decide."
        patches = [
            patch(P + "pr_diff", return_value=diff), patch(P + "current_head_sha", return_value=live),
            patch(P + "open_high_severity_codeql_alerts", return_value=[]),
            patch(P + "squash_body_with_trailers", return_value=None),
            patch(P + "post_comment"), patch(P + "merge", return_value=merged),
            patch(P + "merge_block_reason", return_value=reason),
            patch(P + "update_branch", return_value=True), patch(P + "head_after_update", return_value="new"),
            patch(P + "rerun_jobs", return_value=True),
            patch(P + "failed_check_details", return_value=[{"name": "c", "job_id": 1, "runner_lost": 1}]),
            patch(P + "required_check_contexts", return_value={"c"}), patch(P + "base_branch_name", return_value="dev"),
            patch("consumer.merge_order.ahead_of", return_value=None),
            patch("consumer.waiting.wait_on", side_effect=lambda *a, **k: states.append("waiting") or True),
            patch("consumer.waiting.wait_for_timer", side_effect=lambda *a, **k: states.append("waiting") or True),
            patch("consumer.waiting.update_record", return_value=True),
            patch(P + "_approved_on_head", return_value=False),
            patch("consumer.waiting.wait_for_merge_retry", side_effect=lambda *a, **k: states.append("waiting") or True),
            patch("consumer.waiting.wait_for_diff_retry", side_effect=lambda *a, **k: states.append("waiting") or True),
            patch("consumer.pool.submit_background"), patch("consumer.waiting.find_record", return_value=(None, None)),
            patch("consumer.escalate.decide", side_effect=lambda *a, **k: states.append("needs-human") or MagicMock(
                __bool__=lambda s: True, describe=lambda: "ok")),
            patch("consumer.escalate.fail", side_effect=lambda *a, **k: states.append("needs-human") or True),
            patch("consumer.transition.transition", side_effect=lambda item, st: states.append(st or "none") or True),
        ]
        with ExitStack() as stack:
            for p_ in patches:
                stack.enter_context(p_)
            decision = D.decide(REPO, 5, token, "abc")
        return decision, states

    def assertHasState(self, decision, states):
        working = decision.action in (D.ACTION_FIX, D.ACTION_REBASE)  # WORKING: no label, the PR's lease
        self.assertTrue(decision.merged or working or any(s in ("waiting", "needs-human") for s in states),
                        f"{decision} left the PR stateless ({states})")

    @patch("consumer.decide._head_with_ci_running", new=lambda *a, **k: None)  # the CI is read: none running
    def test_every_outcome_has_a_state(self):
        cases = {
            "merged": dict(merged=True),
            "stale verdict": dict(live="other"),
            "unreadable head": dict(live=None),
            "behind": dict(reason=(D.ACTION_BEHIND, "b")),
            "conflict": dict(reason=(D.ACTION_REBASE, "c")),
            "red checks": dict(reason=(D.ACTION_FIX, "f")),
            "runner lost": dict(reason=(D.ACTION_RERUN, "r")),
            "review missing": dict(reason=(D.ACTION_REVIEW, "r")),
            "checks pending": dict(reason=(D.ACTION_WAIT, "p")),
            "clean merge failed": dict(reason=(D.ACTION_WAIT, D.CLEAN_MERGE_FAILED)),
            "unknown": dict(reason=(D.ACTION_WAIT, D.UNKNOWN_MERGE_FAILED)),
            "unknown settled to clean, merge fails": dict(reason=(D.ACTION_RETRY_MERGE, "again")),
            "broken": dict(token="BROKEN"),
            "unverified": dict(token="UNVERIFIED"),
            "diff unreadable": dict(diff=None),
        }
        for name, kwargs in cases.items():
            with self.subTest(name):
                decision, states = self.run_outcome(**kwargs)
                self.assertHasState(decision, states)
        with self.subTest("no verdict twice"), patch("consumer.waiting.update_record", return_value=True), \
                patch("consumer.no_verdict._counted", return_value=({}, {"runs": 1}, {})), \
                patch("consumer.waiting.reaches", return_value=False), \
                patch("consumer.capability_gap.file_capability_gap", return_value=900):
            self.assertHasState(*self.run_outcome(token=None))  # the first one is retried (test_no_verdict.py)


class DevProtectionTest(unittest.TestCase):
    def test_strict_protection_and_six_required_contexts(self):
        rsc = DEV_PROTECTION["required_status_checks"]
        self.assertTrue(rsc["strict"])
        self.assertEqual(len(rsc["contexts"]), 6)

    def test_the_fleet_reads_the_required_contexts_from_that_protection(self):
        run = MagicMock(returncode=0, stdout=json.dumps(DEV_PROTECTION["required_status_checks"]["contexts"]))
        with patch("consumer.decide._run", return_value=run), patch("consumer.decide.env_for", return_value={}):
            self.assertEqual(D.required_check_contexts(REPO, "dev"), set(DEV_PROTECTION["required_status_checks"]["contexts"]))


class CarriedVerdictTest(unittest.TestCase):
    def test_verdict_at_head_a_follows_an_update_from_base_to_head_b_and_the_pr_is_queued(self):
        import tempfile

        from consumer import poll

        row = pr_row(20, "BEHIND", "2031-10-06T09:00:00Z", head="headA")
        with tempfile.TemporaryDirectory() as d, patch.dict("os.environ", {"FLEET_STATE_DIR": d}), \
                patch("consumer.poll.pr_diff_fingerprint", return_value="fp1"):
            poll.save_verdict(REPO, 20, "fp1", "headA", "SURVIVES", "text")
            self.assertEqual([p["number"] for p in merge_order.queue(REPO, [row])], [20])
            moved = {**row, "headRefOid": "headB"}
            self.assertTrue(poll.carry_verdict(REPO, 20, "headB"))
            self.assertEqual(poll.stored_verdict(REPO, 20)["head"], "headB")
            self.assertEqual([p["number"] for p in merge_order.queue(REPO, [moved])], [20])
        # a different diff still excludes the PR, and carries nothing over
        with tempfile.TemporaryDirectory() as d, patch.dict("os.environ", {"FLEET_STATE_DIR": d}):
            with patch("consumer.poll.pr_diff_fingerprint", return_value="fp1"):
                poll.save_verdict(REPO, 20, "fp1", "headA", "SURVIVES", "text")
            with patch("consumer.poll.pr_diff_fingerprint", return_value="fp2"):
                self.assertEqual(merge_order.queue(REPO, [{**row, "headRefOid": "headB"}]), [])
                self.assertFalse(poll.carry_verdict(REPO, 20, "headB"))
            self.assertEqual(poll.stored_verdict(REPO, 20)["head"], "headA")


class RecheckAfterHolderTest(unittest.TestCase):
    def test_same_head_recheck_runs_when_the_holders_outcome_left_the_pr_without_state(self):
        import tempfile

        from consumer import poll

        calls = []
        args = (REPO, 30, "h", "br", "t", "b", "dev", "test", False)

        def holder(*a):
            calls.append(a[7])
            if len(calls) == 1:
                poll._record_recheck(args)  # a wait released at the same head while the holder ran

        pr = {"state": "OPEN", "labels": []}
        with tempfile.TemporaryDirectory() as d, patch.dict("os.environ", {"FLEET_STATE_DIR": d}), \
                patch("consumer.poll._dispatch_pr", side_effect=holder), \
                patch("consumer.poll.fetch_pr", side_effect=[pr, {"state": "OPEN", "labels": [{"name": "waiting"}]}]):
            poll.dispatch_pr(*args)
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
