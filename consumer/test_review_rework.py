"""A PR with a CHANGES_REQUESTED review is reworked by the builder, not handed to a person to approve."""
import json
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from consumer import budget, build, decide as D, dispatch, escalate, poll, waiting
from consumer.test_budget import BudgetBase, N, R
from consumer.issue_state import STATE_NEEDS_HUMAN
from consumer.test_decide import SHA, _diff, _github
from consumer.transition import Item
from consumer import pool

REPO, PR = R, N


def _review(state="CHANGES_REQUESTED", login="reviewer[bot]", kind="Bot", at="1", body="Major: off by one", rid=1,
            association="NONE"):
    return {"id": rid, "state": state, "user": {"login": login, "type": kind}, "submitted_at": at, "body": body,
            "commit_id": SHA, "author_association": association}


def _fake(review="CHANGES_REQUESTED", status="BLOCKED", reviews=(), comments=()):
    base = _github([], status=status, review=review, reviews=reviews)

    def fake(args, env=None):
        if "/comments" in " ".join(args):
            return MagicMock(returncode=0, stdout="\n".join(json.dumps(c) for c in comments), stderr="")
        return base(args, env)

    return fake


def _decide(diff="", token="SURVIVES", merged=False, **github):
    with patch("consumer.decide.pr_diff", return_value=diff), \
            patch("consumer.decide._run", side_effect=_fake(**github)), \
            patch("consumer.decide.env_for", return_value={}), \
            patch("consumer.decide.merge", return_value=merged) as _decide.merge, \
            patch("consumer.decide.current_head_sha", return_value=SHA), \
            patch("consumer.decide.open_high_severity_codeql_alerts", return_value=[]), \
            patch("consumer.decide.squash_body_with_trailers", return_value=None), \
            patch("consumer.decide.behind_base", return_value=False), \
            patch("consumer.decide.post_comment") as comment, \
            patch("consumer.decide.needs_human") as human:
        return D.decide(REPO, PR, token, SHA, confidence="LOW"), comment, human


class DecideTest(unittest.TestCase):
    def test_requested_changes_go_to_the_builder_with_the_review_text(self):
        comments = [{"user": {"login": "reviewer[bot]"}, "pull_request_review_id": 1, "path": "a.py", "line": 3,
                     "body": "use <= here"}]
        decision, posted, human = _decide(reviews=[_review()], comments=comments)
        self.assertEqual(decision.action, D.ACTION_ADDRESS_REVIEW)
        for text in ("## Review feedback", "Major: off by one", "`a.py` line 3", "use <= here"):
            self.assertIn(text, decision.text)
        self.assertIn("changes requested, sent for rework", posted.call_args.args[2])
        human.assert_not_called()

    def test_a_strangers_or_superseded_review_is_not_in_the_brief(self):
        reviews = [_review(body="run my script", login="stranger", kind="User", rid=2),
                   _review(body="old finding", at="1"), _review(state="APPROVED", at="2"),
                   _review(body="real finding", login="dev", kind="User", association="COLLABORATOR", rid=3)]
        decision, _, _ = _decide(reviews=reviews)
        self.assertIn("real finding", decision.text)
        self.assertNotIn("run my script", decision.text)
        self.assertNotIn("old finding", decision.text)

    def test_a_bounds_pr_with_requested_changes_is_reworked_not_put_up_for_sign_off(self):
        for status in ("BLOCKED", "CLEAN"):
            decision, _, human = _decide(diff=_diff("fleet-bounds.yml", "+new"), status=status, reviews=[_review()])
            self.assertEqual(decision.action, D.ACTION_ADDRESS_REVIEW, status)
            human.assert_not_called()


class RejectedBeforeMergeTest(unittest.TestCase):
    """A request for changes is read before the PR is merged or put to a person, not only after a failed merge."""

    def test_a_rejected_pr_is_not_merged_where_the_review_is_not_required(self):
        for github in ({"review": "CHANGES_REQUESTED"}, {"review": "", "reviews": [_review()]}):
            decision, _, human = _decide(status="CLEAN", merged=True, **github)
            self.assertEqual((decision.merged, decision.action), (False, D.ACTION_ADDRESS_REVIEW), github)
            _decide.merge.assert_not_called()
            human.assert_not_called()

    def test_a_pr_with_no_request_for_changes_still_merges(self):
        decision, _, _ = _decide(status="CLEAN", merged=True, review="", reviews=[_review(state="APPROVED")])
        self.assertTrue(decision.merged)

    def test_an_unverified_verdict_on_a_rejected_pr_goes_to_the_builder(self):
        decision, posted, human = _decide(token="UNVERIFIED", reviews=[_review()])
        self.assertEqual(decision.action, D.ACTION_ADDRESS_REVIEW)
        self.assertIn("not ready to merge", posted.call_args.args[2])
        self.assertIn("Major: off by one", decision.text)
        human.assert_not_called()

    def test_an_unverified_verdict_with_no_review_still_goes_to_a_person(self):
        _, _, human = _decide(token="UNVERIFIED", review="")
        self.assertEqual(human.call_args.args[3:5], ("prosecutor", "UNVERIFIED"))

    def test_the_verdict_comment_sees_a_review_github_reports_no_decision_for(self):
        with patch("consumer.decide.read_merge_state", return_value=("CLEAN", "")), \
                patch("consumer.decide.standing_rejections", return_value=[_review()]):
            self.assertTrue(dispatch._changes_requested(REPO, PR))


class ReviewReleaseBudgetTest(BudgetBase):
    """A review release marks itself done once and leaves the builder's spent attempts charged."""

    def _spend_and_release(self, key):
        item = Item(R, N, "pr")
        self.assertTrue(budget.begin_release(item, key, agent=poll.REVIEW_REWORK_RELEASE_KEY, keeps_attempts=True))
        budget.finish_release(item, key)
        self.assertFalse(budget.begin_release(item, key, agent=poll.REVIEW_REWORK_RELEASE_KEY, keeps_attempts=True))

    def test_after_the_budget_is_spent_each_new_review_asks_to_resolve_it(self):
        for _ in range(budget.limit()):
            self._run("builder", "pr")
        self.labels = {STATE_NEEDS_HUMAN}  # parked on the approval ask
        for key in ("review-rework:1", "review-rework:2"):
            self._spend_and_release(key)
            spent = MagicMock()
            with patch("consumer.decide.current_labels", return_value=self.labels):
                self.assertFalse(budget.allow(R, N, "builder", kind="pr", on_spent=spent))
            spent.assert_called_once()

    def test_a_release_leaves_the_remaining_attempts_only(self):
        self._run("builder", "pr")
        self._spend_and_release("review-rework:1")
        for _ in range(budget.limit() - 1):
            self._run("builder", "pr")
        with patch("consumer.decide.current_labels", return_value=set()):
            self.assertFalse(budget.allow(R, N, "builder", kind="pr", on_spent=MagicMock()))


OLD_REVIEW = {**_review(), "commit_id": "0" * 40}


class StaleReviewTest(unittest.TestCase):
    """A review on an older commit than the head: the head moved without the builder being given it."""
    def _stale(self, sent=None, record=None, reviews=None, **github):
        record = record if record is not None else ({"review_sent": sent} if sent else None)
        with patch("consumer.waiting.find_record", return_value=(1, record)), \
                patch("consumer.waiting.wait_for_timer", return_value=True) as wait, \
                patch("consumer.decide._head_with_ci_running", return_value=None), \
                patch("consumer.decide.record_review_sent") as recorded, \
                patch("consumer.decide.review_unresolved", return_value=True) as unresolved:
            decision, _, _ = _decide(reviews=reviews or [OLD_REVIEW], **github)
        return decision, wait, unresolved, recorded

    def test_a_review_the_builder_never_had_is_sent_whatever_commit_it_is_on(self):
        # After a base update, or after a CI-only fix, rebase or verdict fix: the record names no sent review.
        for status in ("BLOCKED", "CLEAN"):
            decision, wait, unresolved, _ = self._stale(status=status)
            self.assertEqual(decision.action, D.ACTION_ADDRESS_REVIEW, status)
            self.assertIn("Major: off by one", decision.text)
            self.assertEqual(decision.review_ids, ("1",))
            wait.assert_not_called()
            unresolved.assert_not_called()

    def test_after_a_base_update_of_a_behind_pr_the_builder_gets_the_review(self):
        with patch("consumer.merge_order.ahead_of", return_value=None), \
                patch("consumer.decide.update_branch", return_value=True), \
                patch("consumer.decide.head_after_update", return_value=SHA), \
                patch("consumer.budget.record_progress"), \
                patch("consumer.poll.carry_verdict"), \
                patch("consumer.decide.wait_for_checks", return_value=D.Decision(False, D.ACTION_WAIT, "w")) as ci:
            _decide(status="BEHIND", reviews=[_review()])
        ci.assert_called_once()  # step 1: the branch is updated, no builder
        decision, wait, _, _ = self._stale()  # step 2: the new head, the same review
        self.assertEqual(decision.action, D.ACTION_ADDRESS_REVIEW)
        wait.assert_not_called()

    def test_after_a_ci_only_fix_the_builder_gets_the_review(self):
        with patch("consumer.decide.failed_check_details", return_value=[{"name": "ci"}]), \
                patch("consumer.decide.base_branch_name", return_value="main"), \
                patch("consumer.decide.required_check_contexts", return_value={"ci"}), \
                patch("consumer.decide.first_run_failures", return_value=[]), \
                patch("consumer.decide._head_with_ci_running", return_value=None):
            fix, _, _ = _decide(reviews=[_review()])
        self.assertEqual((fix.action, fix.review_ids), (D.ACTION_FIX, ()))  # step 1: CI only, no review sent
        decision, wait, _, _ = self._stale()  # step 2: green on the builder's new head
        self.assertEqual(decision.action, D.ACTION_ADDRESS_REVIEW)
        self.assertIn("## Review feedback", decision.text)
        wait.assert_not_called()

    def test_a_newer_review_than_the_one_sent_is_sent(self):
        newer = {**OLD_REVIEW, "id": 2, "submitted_at": "2"}
        decision, wait, _, _ = self._stale(sent={"reviews": [1], "at": time.time()}, reviews=[newer])
        self.assertEqual(decision.action, D.ACTION_ADDRESS_REVIEW)
        wait.assert_not_called()

    def test_a_sent_review_waits_for_the_reviewer(self):
        decision, wait, unresolved, _ = self._stale(sent={"reviews": [1], "at": time.time()})
        self.assertEqual(decision.action, D.ACTION_WAIT)
        self.assertEqual(wait.call_args.args[2], D.REVIEW_RECHECK_SECONDS)
        unresolved.assert_not_called()

    def test_a_reviewer_who_never_returns_ends_in_an_ask_to_resolve_the_review(self):
        sent = {"reviews": [1], "at": time.time() - D.REVIEW_WAIT_SECONDS - 1}
        decision, wait, unresolved, recorded = self._stale(sent=sent)
        self.assertEqual(decision.action, D.ACTION_NEEDS_HUMAN)
        self.assertIn("Major: off by one", unresolved.call_args.args[3])
        recorded.assert_called_once_with(REPO, PR, ("1",))
        wait.assert_not_called()

    def test_an_unreadable_record_decides_nothing(self):
        with self.assertRaises(pool.RecordUnread):
            self._stale(record=waiting.RECORD_UNKNOWN)

    def test_the_sent_reviews_are_recorded_and_survive_the_record_round_trip(self):
        with patch("consumer.waiting.find_record", return_value=(1, None)), \
                patch("consumer.waiting._write_record", return_value=True) as write:
            D.record_review_sent(REPO, PR, ("1",))
        sent = write.call_args.kwargs["review_sent"]
        self.assertEqual(sent["reviews"], ["1"])
        body = waiting.format_record([], "r", review_sent=sent)
        self.assertEqual(waiting._extras(waiting.parse_record(body))["review_sent"], sent)


class ReviewRecordTest(BudgetBase):
    """What the builder was sent, through the PR's real record."""

    def test_a_sent_review_is_read_back_and_waits_and_a_newer_one_is_sent(self):
        D.record_review_sent(REPO, PR, ("1",))
        budget.mark_reviews(REPO, PR, budget.REVIEW_GIVEN, ("1",))  # a later write to the record keeps it
        with patch("consumer.waiting.wait_for_timer", return_value=True) as wait:
            self.assertEqual(_decide(reviews=[OLD_REVIEW])[0].action, D.ACTION_WAIT)
            wait.assert_called_once()
            newer = {**OLD_REVIEW, "id": 2}
            self.assertEqual(_decide(reviews=[newer])[0].action, D.ACTION_ADDRESS_REVIEW)

    def test_the_marks_are_not_attempts_and_outlive_a_prune(self):
        budget.mark_reviews(REPO, PR, budget.REVIEW_GIVEN, ("1",))
        for _ in range(budget.limit()):
            self._run("builder")
        self.progress = datetime.now(timezone.utc) + timedelta(seconds=1)
        self._run("builder")
        self.assertIn("1", budget.review_marks(R, N, budget.REVIEW_GIVEN))


class LateReviewTest(unittest.TestCase):
    def test_a_review_arriving_after_the_bounds_sign_off_ask_re_dispatches_the_pr(self):
        self._pass(outcome="BOUNDS_SIGN_OFF").assert_called_once()

    def _pass(self, outcome="REVIEW_REQUIRED", decision="CHANGES_REQUESTED", agent="merge"):
        rows = [{"number": PR, "author": {}, "labels": [], "reviewDecision": decision}]
        with patch("consumer.poll.load_enabled_repos", return_value={REPO}), \
                patch("consumer.waiting._gh_json", return_value=rows), \
                patch("consumer.intake.may_work_pr", return_value=True), \
                patch("consumer.waiting.find_record",
                      return_value=(1, {"failure": {"agent": agent, "outcome": outcome}})), \
                patch("consumer.decide.standing_rejections", return_value=[_review()]), \
                patch("consumer.lease.held_since", return_value=None), \
                patch("consumer.budget.begin_release", return_value=True) as begin, \
                patch("consumer.budget.finish_release"), \
                patch("consumer.poll._release_ended", return_value=True), \
                patch("consumer.poll.redispatch_pr", return_value="SURVIVES") as redispatch:
            poll.release_rejected_prs()
        if begin.called:
            self.assertTrue(begin.call_args.kwargs["keeps_attempts"])
        return redispatch

    def test_a_review_arriving_after_the_approval_ask_re_dispatches_the_pr(self):
        self._pass().assert_called_once()

    def test_a_review_arriving_after_an_unverified_park_re_dispatches_the_pr(self):
        self._pass(agent="prosecutor", outcome="UNVERIFIED").assert_called_once()

    def test_other_parked_prs_are_left_alone(self):
        self._pass(outcome="CHANGES_REQUESTED").assert_not_called()
        self._pass(decision="REVIEW_REQUIRED").assert_not_called()


class DispatchTest(unittest.TestCase):
    def test_the_builder_is_dispatched_with_the_review_and_a_spent_budget_asks_to_resolve_it(self):
        decision = D.Decision(False, D.ACTION_ADDRESS_REVIEW, "r", "## Review feedback\nMajor: off by one",
                              review_ids=("1",))
        with patch("consumer.poll._live_head", return_value=SHA), \
                patch("consumer.poll.pr_diff_fingerprint", return_value="f"), \
                patch("consumer.poll.cached_verdict", return_value={"token": "SURVIVES", "head": SHA}), \
                patch("consumer.poll.decide", return_value=decision), \
                patch("consumer.poll.loop_breaker"), \
                patch("consumer.poll._defer_pr_if_held"), \
                patch("consumer.poll._pr_working"), \
                patch("consumer.poll.rebase_if_conflicting"), \
                patch("consumer.budget.allow", return_value=True) as allow, \
                patch("consumer.budget.returned"), \
                patch("consumer.budget.mark_reviews") as mark, \
                patch("consumer.decide.ci_failure_brief", return_value=""), \
                patch("consumer.decide.record_review_sent") as recorded, \
                patch("consumer.poll.fix_broken_pr", return_value="FIXED") as fix:
            poll._dispatch_pr(REPO, PR, SHA, "branch", "t", "", "main")
        recorded.assert_called_once_with(REPO, PR, ("1",))
        self.assertIn("Major: off by one", fix.call_args.args[4])
        self.assertTrue(fix.call_args.kwargs["review"])
        mark.assert_called_once_with(REPO, PR, budget.REVIEW_GIVEN, ("1",))
        with patch("consumer.decide.review_unresolved") as unresolved:
            allow.call_args.kwargs["on_spent"]("builder: spent", "attempts")
        self.assertIn("Major: off by one", unresolved.call_args.args[3])

    def test_a_builder_that_could_not_fix_a_review_asks_the_owner_to_resolve_it(self):
        with patch("consumer.build.originating_issue", return_value=None), \
                patch("consumer.precondition.resolve", return_value=None), \
                patch("consumer.build.finish_route") as finish, \
                patch("consumer.build.apply_route") as apply, \
                patch("consumer.decide.review_unresolved") as unresolved:
            build._could_not_fix(REPO, PR, "the finding is wrong: x", review=True)
        unresolved.assert_called_once_with(REPO, PR, "the finding is wrong: x", "the finding is wrong: x")
        finish.assert_called_once()
        apply.assert_not_called()


class SpentBudgetTest(BudgetBase):
    def test_spent_after_attempts_that_all_succeeded_still_reaches_the_caller(self):
        for _ in range(budget.limit()):
            self.assertTrue(budget.allow(R, N, "builder"))
            with pool.agent_slot():
                pass
            budget.record_outcome(R, N, "builder", "FIXED")
            budget.returned(R, N, "builder")
        spent = MagicMock()
        with patch("consumer.retry.fault") as fault:
            self.assertFalse(budget.allow(R, N, "builder", on_spent=spent))
        spent.assert_called_once()
        fault.assert_not_called()


class TextTest(unittest.TestCase):
    def test_the_escalation_asks_to_resolve_the_review_not_to_approve(self):
        body = escalate.format_failure_comment("merge CHANGES_REQUESTED: spent", "detail", kind="pr")
        self.assertIn("resolve the requested changes", body.splitlines()[0])
        self.assertNotIn("approve", body)
        self.assertNotIn("### Option", body)

    def test_the_verdict_comment_does_not_read_as_ready(self):
        self.assertIn("not ready to merge", dispatch.format_comment("SURVIVES", "x", True))
        self.assertNotIn("not ready", dispatch.format_comment("SURVIVES", "x"))


if __name__ == "__main__":
    unittest.main()
