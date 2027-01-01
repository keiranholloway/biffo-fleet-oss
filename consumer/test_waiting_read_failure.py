"""A failed fleet-record read is unknown, not absent: nothing is posted or overwritten."""

from __future__ import annotations

import json
import unittest
from typing import ClassVar
from unittest.mock import MagicMock, patch

from consumer import budget, escalate, no_verdict, owner_only, poll, pool, precondition, reads, retry, stall, waiting
from consumer.transition import Item

REPO = "o/r"
ITEM = Item(REPO, 1)
PR = Item(REPO, 2, "pr")
CHECK = ("issue_closed", ("o/r#5",))


def noted(item):
    """True while the retry path holds the item."""
    return retry.get(item) is not None


class Gh:
    """Stands in for waiting._gh: one stored record comment, reads that fail while `failing` (or for the first
    `fail_first` reads, each failing all its tries), and every write kept in `writes`."""

    @property
    def fail_first(self):
        return -(-self.tries_to_fail // reads.TRIES)

    @fail_first.setter
    def fail_first(self, count):
        self.tries_to_fail = max(count, 0) * reads.TRIES

    def __init__(self, failing=True, fail_first=0):
        self.failing, self.fail_first = failing, fail_first
        self.body = waiting.format_record(
            [("o/r", 3)],
            "orig",
            depends=["o/r#4"],
            checks=[CHECK],
            stall={"kept": 2, "released_blockers": ["o/r#9"]},
            no_verdict={"closer": {"input": "a", "runs": 1}},
        )
        self.writes: list[list[str]] = []

    def __call__(self, repo, args):
        if "--paginate" in args:
            if self.failing or self.tries_to_fail > 0:
                self.tries_to_fail -= 1
                return MagicMock(returncode=1, stdout="", stderr="HTTP 502")
            comment = {"id": 7, "body": self.body, "user": {"login": "biffo-fleet[bot]", "type": "Bot"}}
            return MagicMock(returncode=0, stdout=json.dumps(comment), stderr="")
        if any(a.startswith("body=") for a in args):
            self.writes.append(args)
            self.body = next(a for a in args if a.startswith("body="))[5:]
        return MagicMock(returncode=0, stdout="{}", stderr="")


class FailNth(Gh):
    """Gh whose comments reads numbered in `fail` (1-based, counting reads, not tries) fail every try."""

    def __init__(self, fail):
        super().__init__(failing=False)
        self.fail, self.reads, self.pending = set(fail), 0, 0

    def __call__(self, repo, args):
        if "--paginate" in args:
            if not self.pending:
                self.reads += 1
                self.pending = reads.TRIES if self.reads in self.fail else 0
            if self.pending:
                self.pending -= 1
                return MagicMock(returncode=1, stdout="", stderr="HTTP 502")
        return super().__call__(repo, args)


class Base(unittest.TestCase):
    def gh(self, **kw) -> Gh:
        fake = Gh(**kw)
        self.patched("consumer.waiting._gh", new=fake)
        return fake

    def patched(self, target, **kw):
        p = patch(target, **kw)
        mock = p.start()
        self.addCleanup(p.stop)
        return mock

    def setUp(self):
        retry.reset()
        self.addCleanup(retry.reset)
        self.patched("consumer.reads.sleep")


class FindRecordTest(Base):
    def test_a_failed_read_is_unknown_and_an_empty_one_is_absent(self):
        self.gh()
        self.assertEqual(waiting.find_record(ITEM), (waiting.COULD_NOT_READ, waiting.COULD_NOT_READ))
        self.patched("consumer.waiting._gh", return_value=MagicMock(returncode=0, stdout=""))
        self.assertEqual(waiting.find_record(ITEM), (None, None))

    def test_no_credentials_is_a_failed_read(self):
        self.patched("consumer.waiting._gh", return_value=None)
        self.assertIs(waiting.find_record(ITEM)[1], waiting.COULD_NOT_READ)


class WritersTest(Base):
    def test_update_record_posts_nothing_and_the_record_survives(self):
        fake = self.gh()
        self.assertFalse(waiting.update_record(ITEM, no_verdict={"closer": {"input": "b", "runs": 1}}))
        self.assertEqual(fake.writes, [])
        fake.failing = False
        rec = waiting.find_record(ITEM)[1]
        self.assertEqual((rec["targets"], rec["reason"], rec["depends"]), ([("o/r", 3)], "orig", ["o/r#4"]))

    def test_no_writer_posts_or_reports_success(self):
        fake = self.gh()
        self.patched("consumer.waiting.load_enabled_repos", return_value=[REPO])
        self.patched("consumer.waiting.read_target", return_value={"state": "open", "labels": [], "is_pr": False})
        transition = self.patched("consumer.waiting.transition", return_value=True)
        self.assertFalse(waiting.wait_on(ITEM, [8], "new"))
        self.assertFalse(waiting.wait_until(ITEM))
        self.assertFalse(waiting.wait_for_merge_retry(PR, "a" * 40, "x"))
        self.assertFalse(waiting.hold_spent_timed_wait(ITEM))
        self.assertFalse(waiting.clear_waits(ITEM))
        self.assertFalse(waiting.drop_target_wait(ITEM, ("o/r", 3), "x"))
        self.assertFalse(waiting.supersede_stall(ITEM))
        self.assertFalse(waiting.record_choice(ITEM, "a", "b"))
        self.assertFalse(stall.keep_waiting(ITEM))
        self.assertFalse(budget.begin_release(ITEM, "k"))
        with self.assertRaises(pool.RecordUnread):  # not charged, so not started
            budget._start(ITEM, "closer")
        pool.clear_deferred()
        waiting.restore_waits(ITEM, {"targets": [("o/r", 3)], "reason": "x"})
        waiting._clear(ITEM)
        self.assertEqual(fake.writes, [])
        transition.assert_not_called()

    def test_no_verdict_settle_runs_once_files_nothing_and_is_left_for_redelivery(self):
        fake = self.gh()
        file_gap = self.patched("consumer.no_verdict._file_gap")
        runs = []
        with self.assertRaises(pool.AgentDeferred):
            no_verdict.settle(ITEM, "closer", "key", lambda timeout, result: runs.append(1) or (None,))
        pool.clear_deferred()
        self.assertEqual((len(runs), fake.writes), (1, []))
        file_gap.assert_not_called()


class OneFailedReadBeforeAGoodOneTest(Base):
    """A caller that builds a field from its own read must not write it when that read failed."""

    def test_no_verdict_keeps_the_other_agents_entries(self):
        fake = self.gh(failing=False, fail_first=1)
        with self.assertRaises(pool.AgentDeferred):
            no_verdict.after_no_verdict(ITEM, "triage", no_verdict.TIMEOUT, "k", lambda: None)
        pool.clear_deferred()
        fake.fail_first = 1
        no_verdict._set_resume(ITEM, "triage", "triage", ended=900)
        fake.fail_first = 1
        self.assertFalse(no_verdict._drop_ended_gap(ITEM, ("o/r", 3)))
        self.assertEqual(fake.writes, [])

    def test_a_retired_closer_entry_is_left_when_unread(self):
        fake = self.gh(failing=False, fail_first=1)
        no_verdict._retire_closer(ITEM, "closed", ("o/r", 3))
        self.assertEqual(fake.writes, [])

    def test_an_owner_comment_does_not_clear_waits_it_could_not_put_back(self):
        fake = self.gh(failing=False)
        read = self.patched("consumer.waiting.find_record", return_value=(waiting.COULD_NOT_READ, waiting.COULD_NOT_READ))
        self.patched("consumer.poll.current_issue_labels", return_value=[waiting.STATE_NEEDS_HUMAN])
        self.patched("consumer.poll.current_issue_view", return_value=(False, set()))
        self.patched("consumer.poll._stalled_choice", return_value=None)
        self.patched("consumer.poll._issue_row", return_value={"title": "t", "body": "b", "default_branch": "main"})
        supersede = self.patched("consumer.poll._supersede_waits")
        self.patched("consumer.poll._resolved_choice", return_value=None)
        self.patched("consumer.poll.epic_decision_phase", return_value=None)
        self.patched("consumer.poll.retriage_parked_issue", return_value="READY")
        self.assertEqual(poll.owner_reply(ITEM, {"body": "go"}, context="t"), "READY")
        self.assertTrue(read.called)
        supersede.assert_not_called()
        self.assertEqual(fake.writes, [])

    def test_keep_waiting_keeps_the_stall_history(self):
        fake = self.gh(failing=False, fail_first=1)
        self.assertFalse(stall.keep_waiting(ITEM))
        self.assertEqual(fake.writes, [])

    def test_a_closed_blocker_does_not_release_on_an_unread_record(self):
        fake = self.gh(failing=False, fail_first=1)
        self.patched("consumer.precondition._named_blocker", return_value=("o/r", 4))
        self.patched("consumer.waiting.read_target", return_value={"state": "closed"})
        self.patched("consumer.waiting.is_met", return_value=True)
        transition = self.patched("consumer.transition.transition")
        self.assertIsNone(precondition.release_closed_blocker(ITEM, "why", None, "", ""))
        self.assertEqual(fake.writes, [])
        transition.assert_not_called()

    def test_an_owner_action_wait_keeps_the_recorded_checks(self):
        self.gh(failing=False, fail_first=1)
        self.patched("consumer.owner_only.open_dependencies", return_value=[("o/r", 6)])
        wait_on = self.patched("consumer.waiting.wait_on")
        self.assertIn("was not recorded", owner_only.wait_for_dependencies(ITEM, [("o/r", 6)]))
        wait_on.assert_not_called()

    def test_a_step_that_never_ran_gets_its_checks_back(self):
        fake = self.gh(failing=False)
        rec = waiting.find_record(ITEM)[1]

        def step():
            fake.failing = True  # the read before the restore fails
            raise pool.AgentDeferred("draining")

        waiting._next_step(ITEM, rec, step)
        self.assertEqual(len(fake.writes), 2)
        self.assertTrue(all("repos/o/r/issues/comments/7" in w for w in fake.writes))
        self.assertEqual(waiting.parse_record(fake.body)["checks"], [CHECK])

    def test_what_the_step_wrote_survives_a_restore_that_cannot_read(self):
        fake = self.gh(failing=False)
        rec = waiting.find_record(ITEM)[1]
        attempts = [{"agent": "closer", "outcome": "cut short", "fault": True}]

        def step():
            self.assertTrue(waiting.update_record(ITEM, attempts=attempts, depends=None))
            comment_id, now = waiting.find_record(ITEM)
            self.assertTrue(waiting._write_record(ITEM, comment_id, [("o/r", 8)], "set by the step",
                                                  **waiting._extras(now)))
            fake.failing = True
            raise pool.AgentDeferred("draining")

        self.assertIn("deferred", waiting._next_step(ITEM, rec, step))
        fake.failing = False
        after = waiting.find_record(ITEM)[1]
        self.assertEqual(after["attempts"], attempts)
        self.assertNotIn("depends", after)
        self.assertEqual((after["targets"], after["reason"]), ([("o/r", 8)], "set by the step"))
        self.assertEqual(after["checks"], [CHECK])
        self.assertEqual(waiting._step_writes, {})


class FailTest(Base):
    """escalate.fail() with a failed first read and good ones after it."""

    EARLIER: ClassVar[dict] = {"agent": "old", "outcome": "X", "cause": "it broke"}

    def setUp(self):
        super().setUp()
        self.decider = self.patched("consumer.escalate._decider_proposal", return_value=None)
        self.take = self.patched("consumer.precondition.take_recommended", side_effect=pool.UsageLimited("limit"))
        self.transition = self.patched("consumer.escalate.transition", return_value=True)
        self.post = self.patched("consumer.escalate._post", return_value=True)
        self.addCleanup(pool.clear_deferred)

    def assert_deferred(self, fake, agent, outcome, cause):
        with self.assertRaises(pool.AgentDeferred):
            escalate.fail(ITEM, agent, outcome, cause)
        self.assertEqual(fake.writes, [])
        for step in (self.decider, self.take, self.transition, self.post):
            step.assert_not_called()
        self.assertEqual(waiting.find_record(ITEM)[1]["failure"], self.EARLIER)

    def test_the_earlier_failure_is_not_erased(self):
        fake = self.gh(failing=False, fail_first=1)
        fake.body = waiting.format_record([("o/r", 3)], "orig", failure=self.EARLIER)
        self.assert_deferred(fake, "implementer", "ERROR", "new cause")

    def test_a_repeat_is_not_taken_for_a_new_failure(self):
        fake = self.gh(failing=False, fail_first=1)
        fake.body = waiting.format_record([("o/r", 3)], "orig", failure=self.EARLIER)
        self.assert_deferred(fake, "old", "X", "it broke")

    def test_a_usage_limit_after_a_good_read_asks_again_next_time(self):
        fake = self.gh(failing=False)
        fake.body = waiting.format_record([("o/r", 3)], "orig", failure=self.EARLIER)
        with self.assertRaises(pool.UsageLimited):
            escalate.fail(ITEM, "implementer", "ERROR", "new cause")
        self.transition.assert_not_called()
        self.assertIs(waiting.find_record(ITEM)[1]["failure"]["settled"], False)
        pool.clear_deferred()
        self.take.side_effect, self.take.return_value = None, None
        self.assertTrue(escalate.fail(ITEM, "implementer", "ERROR", "new cause"))
        self.assertEqual(self.decider.call_count, 2)  # not taken for a repeat: the question is asked
        self.post.assert_called_once()
        self.assertIs(waiting.find_record(ITEM)[1]["failure"]["settled"], True)

    def test_a_settled_failure_repeats_silently(self):
        fake = self.gh(failing=False)
        fake.body = waiting.format_record([("o/r", 3)], "orig", failure=self.EARLIER)
        self.take.side_effect, self.take.return_value = None, None
        self.assertTrue(escalate.fail(ITEM, "implementer", "ERROR", "new cause"))
        self.assertTrue(escalate.fail(ITEM, "implementer", "ERROR", "new cause"))
        self.assertEqual((self.decider.call_count, self.post.call_count, self.transition.call_count), (1, 1, 2))

    def test_a_failure_recorded_before_settled_existed_still_repeats(self):
        fake = self.gh(failing=False)
        fake.body = waiting.format_record([("o/r", 3)], "orig", failure=self.EARLIER)
        self.assertTrue(escalate.fail(ITEM, "old", "X", "it broke"))
        self.decider.assert_not_called()
        self.post.assert_not_called()

    def test_a_failed_read_inside_the_failure_write_defers_before_anything_is_posted(self):
        fake = FailNth(fail={2})  # the first read succeeds; the read inside update_record() fails
        fake.body = waiting.format_record([("o/r", 3)], "orig", failure=self.EARLIER)
        self.patched("consumer.waiting._gh", new=fake)
        self.take.side_effect, self.take.return_value = None, None
        with self.assertRaises(pool.RecordUnread):
            escalate.fail(ITEM, "implementer", "ERROR", "new cause")
        for step in (self.take, self.transition, self.post):
            step.assert_not_called()
        self.assertEqual(waiting.find_record(ITEM)[1]["failure"], self.EARLIER)

    def test_a_failed_settling_write_asks_again_rather_than_parking_silently(self):
        fake = FailNth(fail={3})  # reads 1-2 record the failure; the read inside the settling write fails
        fake.body = waiting.format_record([("o/r", 3)], "orig", failure=self.EARLIER)
        self.patched("consumer.waiting._gh", new=fake)
        self.take.side_effect, self.take.return_value = None, None
        self.assertTrue(escalate.fail(ITEM, "implementer", "ERROR", "new cause"))
        self.assertIs(waiting.find_record(ITEM)[1]["failure"]["settled"], False)
        self.assertTrue(escalate.fail(ITEM, "implementer", "ERROR", "new cause"))
        self.assertEqual((self.decider.call_count, self.post.call_count), (2, 2))

    def test_a_parked_item_records_its_failure_on_the_redelivery_once_reads_recover(self):
        fake = self.gh(failing=False, fail_first=1)
        fake.body = waiting.format_record([("o/r", 3)], "orig", failure=self.EARLIER)
        self.take.side_effect, self.take.return_value = None, None
        self.assert_deferred(fake, "implementer", "ERROR", "new cause")
        pool.clear_deferred()
        self.assertTrue(escalate.fail(ITEM, "implementer", "ERROR", "new cause"))
        rec = waiting.find_record(ITEM)[1]
        self.assertEqual((rec["failure"]["agent"], rec["targets"]), ("implementer", [("o/r", 3)]))

    def test_startup_revalidation_goes_on_past_a_deferred_failure(self):
        fake = self.gh(failing=False)
        fake.body = waiting.format_record([], "orig")

        def fail_the_next_read(item):
            fake.fail_first = 1
            return [waiting.STATE_WAITING]

        self.patched("consumer.transition._labels_of", side_effect=fail_the_next_read)
        # The refusal runs no decider (retry.fault()); the gap wait it tries finds the record unreadable and leaves
        # the item as it is.
        self.assertIn("refused", waiting._revalidate(ITEM))
        self.assertFalse(pool.deferred_on_this_thread())
        self.assertEqual(fake.writes, [])
        self.post.assert_not_called()


class DeferredFailureReleasesTheClaimTest(Base):
    """Through poll.dispatch_issue: a failure left unrecorded puts the claim back, so the redelivery runs it."""

    def setUp(self):
        super().setUp()
        self.fake = self.gh(failing=False)
        self.fake.body = waiting.format_record([], "orig")
        self.labels = {poll.STATE_READY}
        self.addCleanup(pool.clear_deferred)
        self.patched("consumer.liveness.is_liveness_issue", return_value=False)
        self.patched("consumer.owner_only.is_owner_only", return_value=False)
        self.patched("consumer.closure_gaps.fetch_requeued_gaps", return_value=[])
        self.patched("consumer.live_done_when.is_live_only", return_value=False)
        self.patched("consumer.live_done_when.needs_live_retriage", return_value=False)
        self.patched("consumer.poll.is_live_only_body", return_value=False)
        self.patched("consumer.poll.usage_limit.defer_if_held")
        self.patched("consumer.poll.claim_ready_issue", side_effect=self.claim)
        self.patched("consumer.poll.current_issue_labels", side_effect=lambda *a: list(self.labels))
        self.transition = self.patched("consumer.poll.transition", side_effect=self.move)
        self.patched("consumer.poll._loop_tripped", return_value=False)
        self.uncount = self.patched("consumer.poll.loop_breaker.uncount")
        self.patched("consumer.poll._wake_spent_waits")
        self.patched("consumer.poll.budget.returned")

    def claim(self, repo, number):
        if poll.STATE_READY not in self.labels:
            return False
        self.labels = {"fleet-in-progress"}
        return True

    def move(self, item, state, **kw):
        self.labels = {state}
        return True

    def fail_unread(self, *args, **kwargs):
        self.fake.fail_first = 1
        escalate.fail(ITEM, "implementer", "RETRIES_EXHAUSTED", "it broke")

    def assert_released_and_redelivered(self, work):
        implement = self.patched("consumer.poll.implement_issue", side_effect=work)
        for run in (1, 2):
            pool.clear_deferred()
            self.fake.fail_first = 0
            with self.assertRaises(pool.RecordUnread):
                poll.dispatch_issue(REPO, 1, "t", "b", "main", handoff=False)
            self.assertTrue(pool.deferred_on_this_thread())
            self.assertEqual(self.labels, {poll.STATE_READY})
            self.assertEqual((implement.call_count, self.uncount.call_count), (run, run))
        self.transition.assert_called_with(ITEM, poll.STATE_READY, handoff=False)
        self.assertEqual(self.fake.writes, [])

    def test_from_the_retries_exhausted_route(self):
        self.assert_released_and_redelivered(self.fail_unread)

    def test_from_the_error_route(self):
        self.patched("consumer.poll.apply_route", side_effect=self.fail_unread)
        self.assert_released_and_redelivered(RuntimeError("clone failed"))

    def test_from_the_loop_breaker_the_dispatch_is_uncounted_once(self):
        self.patched("consumer.poll._loop_tripped", side_effect=self.fail_unread)
        with self.assertRaises(pool.RecordUnread):
            poll.dispatch_issue(REPO, 1, "t", "b", "main", handoff=False)
        self.assertEqual((self.labels, self.uncount.call_count), ({poll.STATE_READY}, 1))


class DeferredStepKeepsItsWritesTest(Base):
    """Restoring a deferred step's waits merges them into the current record; what the step wrote stays."""

    def test_fields_the_step_wrote_survive_the_restore(self):
        fake = self.gh(failing=False)
        events = [("check_suite", "a" * 40)]
        unknown = {"since": 1, "error": "x"}
        fake.body = waiting.format_record([("o/r", 3)], "orig", checks=[CHECK], events=events, unknown=unknown,
                                          recheck_at=900.0, depends=["o/r#4"])
        rec = waiting.find_record(ITEM)[1]
        attempts = [{"agent": "closer", "outcome": "cut short", "fault": True}]

        def step():
            during = waiting.find_record(ITEM)[1]
            self.assertEqual([k for k in ("checks", "events", "unknown", "recheck_at") if k in during], [])
            self.assertTrue(waiting.update_record(ITEM, attempts=attempts, depends=None))
            comment_id, now = waiting.find_record(ITEM)
            self.assertTrue(waiting._write_record(ITEM, comment_id, [("o/r", 8)], "set by the step",
                                                  **waiting._extras(now)))
            raise pool.AgentDeferred("draining")

        self.assertIn("deferred", waiting._next_step(ITEM, rec, step))
        after = waiting.find_record(ITEM)[1]
        self.assertEqual(after["attempts"], attempts)
        self.assertNotIn("depends", after)  # a field the step removed is not brought back
        self.assertEqual((after["targets"], after["reason"]), ([("o/r", 8)], "set by the step"))
        self.assertEqual((after["checks"], after["events"], after["unknown"], after["recheck_at"]),
                         ([CHECK], events, unknown, 900.0))


class ReleasedPrKeepsItsWaitTest(Base):
    """Through waiting.recheck_check_suite: a failure left unrecorded inside the released PR's dispatch puts the wait
    back for the check pass, since no message redelivers it."""

    SHA = "a" * 40

    def setUp(self):
        super().setUp()
        self.fake = self.gh(failing=False)
        self.events = [("check_suite", self.SHA)]
        self.fake.body = waiting.format_record([], "orig", events=self.events)
        self.labels = {waiting.STATE_WAITING}
        pool.clear_deferred()
        self.addCleanup(pool.clear_deferred)
        self.patched("consumer.waiting.prs_waiting_on_check_suite", return_value=[(2, True)])
        self.patched("consumer.waiting.transition", side_effect=self.move)
        self.patched("consumer.lease.held_since", return_value=None)
        self.patched("consumer.poll.fetch_pr", return_value={"state": "OPEN", "headRefOid": self.SHA, "title": "t"})
        self.patched("consumer.poll.loop_breaker.tripped", return_value=9)
        self.dispatch = self.patched("consumer.poll._dispatch_pr")

    def move(self, item, state, **kw):
        self.labels = {state} if state else set()
        return True

    def release(self, failing_reads):
        real = escalate.fail

        def fail_unread(*args, **kwargs):
            self.fake.fail_first = failing_reads
            return real(*args, **kwargs)

        self.patched("consumer.escalate.fail", side_effect=fail_unread)
        return waiting.recheck_check_suite(REPO, self.SHA)

    def assert_kept_for_the_check_pass(self, outcomes):
        self.assertEqual(outcomes, ["o/r#2: release failed, retried by the check pass"])
        self.assertEqual(self.labels, {waiting.STATE_WAITING})
        self.assertTrue(noted(PR))
        self.assertFalse(pool.deferred_on_this_thread())
        self.dispatch.assert_not_called()

    def test_the_wait_is_restored_and_retried(self):
        self.assert_kept_for_the_check_pass(self.release(1))
        rec = waiting.find_record(PR)[1]
        self.assertEqual((rec["events"], rec["reason"]), (self.events, "orig"))
        self.assertNotIn("failure", rec)

    def test_the_label_and_retry_survive_a_restore_that_cannot_read(self):
        self.assert_kept_for_the_check_pass(self.release(2))


class ReleasedTimerWaitTest(Base):
    """A due wait holding only `recheck_at`, released into a run whose failure could not be recorded, through the real
    transition(): the PR ends `waiting` with its timer."""

    def setUp(self):
        super().setUp()
        self.fake = self.gh(failing=False)
        self.fake.body = waiting.format_record([], "diff unreadable", recheck_at=900.0)
        self.labels = {waiting.STATE_WAITING}
        self.addCleanup(pool.clear_deferred)
        self.patched("consumer.lease.held_since", return_value=None)
        self.patched("consumer.decide.current_labels", side_effect=lambda *a: list(self.labels))
        self.patched("consumer.transition._clear_state", side_effect=lambda *a: self.labels.clear() or True)
        self.patched("consumer.transition._write_issue", side_effect=lambda i, s: self.labels.add(s) or True)
        self.redispatch = self.patched("consumer.poll.redispatch_pr")

    def release(self, failing_reads):
        def run(*args, **kwargs):
            self.fake.fail_first = failing_reads
            raise pool.RecordUnread("unrecorded")

        self.redispatch.side_effect = run
        return waiting.recheck_pr(PR)

    def assert_waiting_with_its_timer(self):
        rec = waiting.find_record(PR)[1]
        self.assertEqual(self.labels, {waiting.STATE_WAITING})
        self.assertEqual((rec["recheck_at"], rec["reason"]), (900.0, "diff unreadable"))

    def test_the_timer_is_restored(self):
        self.assertIn("retried by the check pass", self.release(0))
        self.assert_waiting_with_its_timer()

    def test_a_record_still_unread_is_put_back_by_a_later_recheck(self):
        for failing_reads in (1, 2, 3):
            with self.subTest(failing_reads=failing_reads):
                self.fake.body = waiting.format_record([], "diff unreadable", recheck_at=900.0)
                self.labels = {waiting.STATE_WAITING}
                self.release(failing_reads)
                self.assertTrue(noted(PR))
                self.fake.fail_first = 0
                self.redispatch.reset_mock(side_effect=True)
                self.redispatch.side_effect = pool.UsageLimited("limit")  # keeps the wait, so it can be read back
                self.assertIn("wait restored", waiting.recheck_pr(PR))
                self.redispatch.assert_called_once()
                self.assert_waiting_with_its_timer()
                self.assertIsNone(retry.get(PR).lost_wait)
                retry.reset()

    def test_a_pr_parked_meanwhile_is_left_alone(self):
        self.release(2)
        self.fake.fail_first = 0
        self.labels = {waiting.STATE_NEEDS_HUMAN}
        self.assertEqual(waiting.recheck_pr(PR), "not waiting")
        self.assertEqual((self.labels, noted(PR)), ({waiting.STATE_NEEDS_HUMAN}, False))

    def test_a_newer_timer_is_not_overwritten(self):
        self.fake.body = waiting.format_record([], "newer", recheck_at=5000.0)
        waiting.restore_waits(PR, {"targets": [], "reason": "diff unreadable", "recheck_at": 900.0})
        waiting.restore_waits(PR, {"targets": [], "reason": "older", "events": [("check_suite", "a" * 40)],
                                   "recheck_at": 900.0})
        self.assertEqual(waiting.find_record(PR)[1]["recheck_at"], 5000.0)


class ReleasePrTest(Base):
    """_release_pr() whose first record read failed could not put the waits back, so it clears nothing."""

    def setUp(self):
        super().setUp()
        self.fake = self.gh(failing=False)
        self.events = [("check_suite", "a" * 40)]
        self.fake.body = waiting.format_record([("o/r", 3)], "orig", events=self.events)
        self.transition = self.patched("consumer.waiting.transition", return_value=True)
        self.redispatch = self.patched("consumer.poll.redispatch_pr", side_effect=pool.UsageLimited("limit"))

    def assert_waits_kept(self):
        rec = waiting.find_record(PR)[1]
        self.assertEqual((rec["targets"], rec["events"], rec["reason"]), ([("o/r", 3)], self.events, "orig"))

    def test_a_failed_first_read_leaves_the_wait_for_the_check_pass(self):
        self.fake.fail_first = 1
        outcome = waiting._release_pr(PR, "t")
        self.assertIn("could not be read", outcome)
        self.assertNotIn("restored", outcome)
        self.assertTrue(noted(PR))
        self.transition.assert_not_called()
        self.redispatch.assert_not_called()
        self.assertEqual(self.fake.writes, [])
        self.assert_waits_kept()

    def test_a_usage_limit_after_a_good_read_restores_the_wait(self):
        self.assertIn("wait restored", waiting._release_pr(PR, "t"))
        self.assertEqual(self.transition.call_args_list[-1].args, (PR, waiting.STATE_WAITING))
        self.assert_waits_kept()


class RecheckTest(Base):
    """A `waiting` item whose record cannot be read is neither released nor refused, and is checked again."""

    def setUp(self):
        super().setUp()
        self.fake = self.gh()
        self.transition = self.patched("consumer.waiting.transition", return_value=True)
        self.refuse = self.patched("consumer.waiting._refuse")
        self.patched("consumer.waiting.current_issue_view", return_value=(False, [waiting.STATE_WAITING]))
        self.patched("consumer.decide.current_labels", return_value=[waiting.STATE_WAITING])
        self.release = self.patched("consumer.waiting._release_pr")

    def assert_left_alone(self, item, outcome):
        self.assertIn("could not be read", outcome)
        self.assertTrue(noted(item))
        self.transition.assert_not_called()
        self.refuse.assert_not_called()
        self.release.assert_not_called()
        self.assertEqual(self.fake.writes, [])

    def test_recheck_of_an_issue(self):
        self.assert_left_alone(ITEM, waiting.recheck(ITEM))

    def test_recheck_of_a_pr(self):
        self.assert_left_alone(PR, waiting.recheck_pr(PR))

    def test_startup_revalidation(self):
        for item in (ITEM, PR):
            with self.subTest(item.kind):
                self.assert_left_alone(item, waiting._revalidate(item))

    def test_the_next_check_pass_rechecks_it(self):
        waiting.recheck(ITEM)
        self.patched("consumer.waiting.load_enabled_repos", return_value=[REPO])
        self.patched("consumer.extensions.biffo.core_wait.supersede_stuck_upgrade")
        self.patched("consumer.waiting.waiting_with_checks", return_value=[])
        self.patched("consumer.waiting._open_escalated", return_value=[])
        self.patched("consumer.owner_only.post_missing_checklists", return_value=[])
        self.patched("consumer.stall.escalate_stalled", return_value=[])
        recheck = self.patched("consumer.waiting.recheck", return_value="released")
        waiting.check_pass()
        recheck.assert_called_once_with(ITEM)


class WokenSpentWaitTest(Base):
    """waiting.wake_spent_waits(): a closer whose failure could not be recorded leaves the spent wait in place."""

    MARK: ClassVar[dict] = {"timed_exhausted": True, "shown_at": 1.0}

    def setUp(self):
        super().setUp()
        self.fake = self.gh(failing=False)
        self.fake.body = waiting.format_record([], waiting.CLOSER_PENDING_REASON, stall={**self.MARK, "kept": 2})
        self.addCleanup(pool.clear_deferred)
        self.patched("consumer.waiting._open_waiting", return_value=[(1, [])])
        self.labels = self.patched("consumer.waiting.current_issue_labels", return_value=[waiting.STATE_WAITING])
        self.patched("consumer.waiting.current_issue_view", return_value=(False, [waiting.STATE_WAITING]))
        self.closer = self.patched("consumer.closure.recheck_closure", side_effect=self.fail_unread)
        self.reads_failing_after = 1

    def fail_unread(self, *args, **kwargs):
        self.fake.fail_first = self.reads_failing_after
        escalate.fail(ITEM, "closer", "ERROR", "it broke")

    def check_pass(self):
        self.patched("consumer.waiting.load_enabled_repos", return_value=[REPO])
        self.patched("consumer.extensions.check_pass_repo")
        self.patched("consumer.waiting.waiting_with_checks", return_value=[])
        self.patched("consumer.waiting._open_escalated", return_value=[])
        self.patched("consumer.owner_only.post_missing_checklists", return_value=[])
        self.patched("consumer.stall.escalate_stalled", return_value=[])
        return waiting.check_pass()

    def assert_marked(self):
        rec = waiting.find_record(ITEM)[1]
        self.assertEqual(rec["stall"], {**self.MARK, "kept": 2})
        self.assertEqual(rec["reason"], waiting.CLOSER_PENDING_REASON)

    def test_the_marker_is_put_back_and_the_next_dispatch_wakes_it_again(self):
        self.assertIn("deferred", waiting.wake_spent_waits(REPO)[0])
        self.assert_marked()
        self.assertFalse(pool.deferred_on_this_thread())
        waiting.wake_spent_waits(REPO)
        self.assertEqual(self.closer.call_count, 2)

    def test_a_marker_that_cannot_be_put_back_is_retried_by_the_check_pass(self):
        self.reads_failing_after = 99
        waiting.wake_spent_waits(REPO)
        self.assertTrue(noted(ITEM))
        self.check_pass()  # reads still failing
        self.assertIsNotNone(retry.get(ITEM).spent_mark)
        self.fake.fail_first = 0
        self.check_pass()
        self.assert_marked()
        self.assertFalse(noted(ITEM))
        self.assertEqual(self.closer.call_count, 1)

    def test_an_item_no_longer_waiting_is_forgotten(self):
        self.reads_failing_after = 99
        waiting.wake_spent_waits(REPO)
        self.fake.fail_first = 0
        self.patched("consumer.waiting.current_issue_view", return_value=(False, []))
        self.assertEqual(waiting.recheck(ITEM), "not waiting")
        self.assertFalse(noted(ITEM))

    def test_an_epic_whose_closer_was_deferred_keeps_the_marker(self):
        from consumer import epic

        self.labels.return_value = [waiting.STATE_WAITING, waiting.STATE_EPIC]
        for outcome in (epic.CLOSURE_DEFERRED, epic.CLOSURE_UNRECORDED):
            with self.subTest(outcome):
                self.patched("consumer.epic.run_counted_epic_closure", return_value=outcome)
                waiting.wake_spent_waits(REPO)
                self.assert_marked()

    def test_a_closer_that_ran_does_not_get_the_marker_back(self):
        self.closer.side_effect = None
        self.closer.return_value = "CLOSE"
        waiting.wake_spent_waits(REPO)
        self.assertNotIn("timed_exhausted", waiting.find_record(ITEM)[1]["stall"])


class DeferredRecheckFailureIsRetriedTest(Base):
    """A fail() from a re-check that defers is run again by the next check_pass(), even for an item its listing
    does not return: no message redelivers a re-check."""

    def setUp(self):
        super().setUp()
        self.fake = self.gh(failing=False)
        self.addCleanup(pool.clear_deferred)
        pool.clear_deferred()
        self.patched("consumer.waiting.load_enabled_repos", return_value=[REPO])
        self.patched("consumer.extensions.check_pass_repo")
        self.patched("consumer.waiting.waiting_with_checks", return_value=[])
        self.patched("consumer.waiting._open_escalated", return_value=[])
        self.patched("consumer.owner_only.post_missing_checklists", return_value=[])
        self.patched("consumer.stall.escalate_stalled", return_value=[])
        self.patched("consumer.waiting.current_issue_view", return_value=(False, [waiting.STATE_WAITING]))
        self.patched("consumer.waiting.enter_stateless")
        self.patched("consumer.escalate._decider_proposal", return_value=None)
        self.patched("consumer.precondition.take_recommended", return_value=None)
        self.transition = self.patched("consumer.escalate.transition", return_value=True)
        self.post = self.patched("consumer.escalate._post", return_value=True)
        self.patched("consumer.waiting._clear")
        real = escalate.fail
        self.unread = 1  # how many fail() calls find the record unreadable

        def fail(*args, **kwargs):
            if self.unread:
                self.unread -= 1
                self.fake.fail_first = 1
            return real(*args, **kwargs)

        self.escalated = self.patched("consumer.escalate.fail", side_effect=fail)

    def assert_deferred_then_parked(self, outcome):
        with self.assertRaises(pool.RecordUnread):
            waiting.recheck(ITEM)
        pool.clear_deferred()
        self.assertTrue(noted(ITEM))
        self.assertEqual(self.fake.writes, [])
        self.transition.assert_not_called()
        self.unread = 1
        waiting.check_pass()  # deferred again: still registered
        self.assertTrue(noted(ITEM))
        self.transition.assert_not_called()
        waiting.check_pass()
        self.transition.assert_called_once_with(ITEM, waiting.STATE_NEEDS_HUMAN)
        self.post.assert_called_once()
        self.assertEqual(waiting.find_record(ITEM)[1]["failure"]["outcome"], outcome)
        self.assertEqual(self.escalated.call_count, 3)
        self.assertFalse(noted(ITEM))

    def test_a_failed_check(self):
        self.fake.body = waiting.format_record([], "orig", checks=[CHECK])
        self.patched("consumer.waiting.check_met", return_value=waiting.FAILED)
        self.assert_deferred_then_parked("CHECK_FAILED")

    def post_merge(self, pr):
        self.fake.body = waiting.format_record([("o/r", 3)], waiting.POST_MERGE_REASON)
        self.patched("consumer.waiting.is_met", return_value=True)
        issue = {"pull_request": {}}
        self.patched("consumer.waiting._gh_json", side_effect=lambda repo, args: pr if "/pulls/" in args[1] else issue)
        self.patched("consumer.waiting._is_staleness_item", return_value=False)

    def test_a_closed_unmerged_post_merge_wait(self):
        self.post_merge({"number": 3, "merged_at": None})
        self.assert_deferred_then_parked("PR_CLOSED")

    def test_an_unreadable_post_merge_pr_is_retried_not_parked(self):
        self.post_merge(None)
        self.assertIn("retried by the check pass", waiting.recheck(ITEM))
        self.assertEqual(retry.get(ITEM).failures, 1)
        self.escalated.assert_not_called()
        self.transition.assert_not_called()


class CheckPassClearsTheDeferralTest(Base):
    """waiting.check_pass(): an item deferred by its re-check leaves the timer thread undeferred."""

    def setUp(self):
        super().setUp()
        self.addCleanup(pool.clear_deferred)
        self.patched("consumer.waiting.load_enabled_repos", return_value=[REPO])
        self.patched("consumer.extensions.check_pass_repo")
        self.listed = self.patched("consumer.waiting.waiting_with_checks", return_value=[])
        self.patched("consumer.waiting._open_escalated", return_value=[])
        self.patched("consumer.owner_only.post_missing_checklists", return_value=[])
        self.patched("consumer.stall.escalate_stalled", return_value=[])
        self.patched("consumer.poll.fetch_pr", return_value={"state": "OPEN", "labels": [], "headRefOid": "a" * 40})
        self.seen: list[bool] = []
        self.patched("consumer.waiting.recheck", side_effect=self.recheck)

    def recheck(self, item):
        self.seen.append(pool.deferred_on_this_thread())
        pool.defer("failure not recorded", pool.RecordUnread)

    def assert_cleared(self, items):
        waiting.check_pass()
        self.assertEqual(self.seen, [False] * items)
        self.assertFalse(pool.deferred_on_this_thread())
        self.assertEqual(poll._stateless_head(REPO, 2), "a" * 40)

    def test_after_a_listed_item(self):
        self.listed.return_value = [ITEM, PR]
        self.assert_cleared(2)

    def test_after_an_item_in_the_retry_path(self):
        retry.schedule(ITEM, "x")
        retry.schedule(PR, "x")
        self.assert_cleared(2)


if __name__ == "__main__":
    unittest.main()


class BudgetReadFailureTest(Base):
    """budget.allow() and the attempt charge with a record that cannot be read (#1160, #1103, #1109)."""

    SPENT: ClassVar[list] = [{"at": "2026-12-05T10:00:00+00:00", "agent": "implementer", "outcome": "FAILED"}] * 9

    def setUp(self):
        super().setUp()
        self.escalate = self.patched("consumer.budget._escalate")
        self.patched("consumer.budget.latest_progress", return_value=None)
        self.addCleanup(pool.clear_deferred)

    def test_a_spent_budget_whose_record_cannot_be_read_is_not_dispatched(self):
        fake = self.gh(failing=True)
        fake.body = waiting.format_record([], "", attempts=self.SPENT)
        self.assertIs(budget.allow(REPO, 1, "implementer"), reads.COULD_NOT_READ)
        self.escalate.assert_not_called()
        self.assertEqual(fake.writes, [])
        fake.failing = False
        self.assertFalse(budget.allow(REPO, 1, "implementer"))  # readable again: spent, as recorded
        self.escalate.assert_called_once()

    def test_an_unparseable_record_is_not_taken_for_no_attempts(self):
        fake = self.gh(failing=False)
        fake.body = "<!-- fleet-record {broken -->"
        self.assertIs(budget.allow(REPO, 1, "implementer"), reads.COULD_NOT_READ)
        self.assertEqual(fake.writes, [])

    def test_an_attempt_that_cannot_be_charged_does_not_start(self):
        fake = FailNth(fail={2})  # allow() reads; the read inside the charge fails
        fake.body = waiting.format_record([], "")
        self.patched("consumer.waiting._gh", new=fake)
        self.assertTrue(budget.allow(REPO, 1, "implementer"))
        started = []
        with self.assertRaises(pool.RecordUnread):
            with pool.agent_slot():
                started.append(True)
        self.assertEqual(started, [])
        self.assertEqual(fake.writes, [])

    def test_a_charge_that_cannot_be_written_does_not_start(self):
        fake = self.gh(failing=False)
        fake.body = waiting.format_record([], "")
        self.assertTrue(budget.allow(REPO, 1, "implementer"))
        self.patched("consumer.waiting._write_record", return_value=False)
        with self.assertRaises(pool.RecordUnread), pool.agent_slot():
            self.fail("the agent started uncharged")

    def test_a_claim_with_an_unreadable_record_is_skipped_and_the_issue_stays_ready(self):
        from consumer import issue_state

        self.gh(failing=True)
        self.patched("consumer.issue_state.current_issue_view", return_value=(False, {issue_state.STATE_READY}))
        self.patched("consumer.issue_state.repo_at_capacity", return_value=False)
        transition = self.patched("consumer.transition.transition")
        self.assertFalse(issue_state.claim_ready_issue(REPO, 1))
        transition.assert_not_called()


class SweptReadersTest(unittest.TestCase):
    """#1164: each reader the sweep fixed gives "could not read" (COULD_NOT_READ, or the step deferred for
    redelivery) when its gh call fails, never "absent" or "no"."""

    def setUp(self):
        for target, kw in (("consumer.reads.sleep", {}),
                           ("consumer.owner_comments.fetch_raw_comments", {"return_value": None}),
                           ("consumer.epic.fetch_raw_comments", {"return_value": None}),
                           ("consumer.epic_state.current_issue_labels", {"return_value": None}),
                           ("consumer.triage.epic_issue_labels", {"return_value": None}),
                           ("consumer.waiting._gh", {"return_value": MagicMock(returncode=1, stdout="",
                                                                               stderr="HTTP 502")})):
            p = patch(target, **kw)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(pool.clear_deferred)

    def test_table(self):
        from consumer import budget, closure, epic, live_instances, loop_breaker, owner_comments, triage
        from consumer.live_instances import DEPLOY_PASSES, LiveInstance

        def unread(value):
            return value is reads.COULD_NOT_READ

        def deferred(call):
            try:
                call()
            except pool.RecordUnread:
                return True
            return False

        failing_run = MagicMock(returncode=1, stdout="", stderr="HTTP 502")
        rec = {"reason": waiting.OPEN_PR_REASON, "targets": [(ITEM.repo, 9)]}
        cases = {
            "waiting._own_prs": lambda: unread(waiting._own_prs(ITEM, rec)),
            "closure.owner_blocks_close": lambda: unread(closure.owner_blocks_close("o/r", 1)),
            "closure._is_epic_or_defer": lambda: deferred(lambda: closure._is_epic_or_defer("o/r", 1)),
            "triage._existing_labels": lambda: deferred(lambda: triage._existing_labels("o/r", 1)),
            "epic.find_latest_plan_comment": lambda: deferred(lambda: epic.find_latest_plan_comment("o/r", 1)),
            "epic.has_milestones": lambda: deferred(lambda: epic.has_milestones("o/r", 1)),
            "budget.latest_progress": lambda: unread(budget.latest_progress("o/r", 1)),
            "owner_comments.owner_input": lambda: deferred(lambda: owner_comments.owner_input(ITEM)),
        }
        for name, check in cases.items():
            with self.subTest(reader=name):
                self.assertTrue(check())
        with patch("consumer.live_instances._run", return_value=failing_run), \
                patch("consumer.live_instances.env_for", return_value={}):
            result = live_instances.check_instance(LiveInstance("o/r", 1, DEPLOY_PASSES))
        self.assertTrue(result.unread)
        with patch("consumer.loop_breaker._progress_since", return_value=reads.COULD_NOT_READ):
            for _ in range(loop_breaker.MAX_DISPATCHES):
                loop_breaker.count("o/r", 77, "issue", "abc")
            self.assertTrue(deferred(lambda: loop_breaker.tripped("o/r", 77, "issue", "abc")))

    def test_a_spent_budget_whose_progress_cannot_be_read_is_not_escalated(self):
        from consumer import budget

        with patch("consumer.budget._load", return_value=(1, {}, [{"at": "2026-12-01T00:00:00+00:00",
                                                                     "agent": "implementer", "outcome": "x"}] * 9)), \
                patch("consumer.budget.latest_progress", return_value=reads.COULD_NOT_READ), \
                patch("consumer.budget._escalate") as escalated, patch("consumer.budget._save"):
            self.assertIs(budget.allow("o/r", 1, "implementer"), reads.COULD_NOT_READ)
        escalated.assert_not_called()

    # ---------------------------------------------------------------- part two

    def _unreadable_everything(self):
        """Every read the part-two readers make fails: their comment fetches, their `gh` runs, the record read."""
        failing_run = MagicMock(returncode=1, stdout="", stderr="HTTP 502")
        for target, kw in (("consumer.closure_gaps.fetch_raw_comments", {"return_value": None}),
                           ("consumer.closure.fetch_raw_comments", {"return_value": None}),
                           ("consumer.prosecutor_remaining_scope.fetch_raw_comments", {"return_value": None}),
                           ("consumer.closure._run", {"return_value": failing_run}),
                           ("consumer.closure.env_for", {"return_value": {}}),
                           ("consumer.cross_repo._run", {"return_value": failing_run}),
                           ("consumer.cross_repo.env_for", {"return_value": {}}),
                           ("consumer.prosecutor_remaining_scope._run", {"return_value": failing_run}),
                           ("consumer.prosecutor_remaining_scope.env_for", {"return_value": {}}),
                           ("consumer.epic.load_enabled_repos", {"return_value": {"o/r"}})):
            p = patch(target, **kw)
            p.start()
            self.addCleanup(p.stop)

    def test_part_two_table(self):
        from consumer import (closure, closure_gaps, cross_repo, decision, epic, owner_only, paid_gate, stall, triage,
                              verify)
        from consumer import prosecutor_remaining_scope as scope

        self._unreadable_everything()

        def unread(value):
            return value is reads.COULD_NOT_READ

        def deferred(call):
            try:
                call()
            except pool.RecordUnread:
                return True
            return False

        def raises(call):
            try:
                call()
            except RuntimeError:
                return True
            return False

        def _with_labels_unread(call):  # current_issue_labels' unreadable answer
            with patch("consumer.issue_state.current_issue_labels", return_value=None):
                return call()

        nodes = {("o/r", 1): {"rec": {"targets": [("o/r", 2)]}}}
        cases = {
            # a read that failed is COULD_NOT_READ
            "closure_gaps.fetch_last_marker": lambda: unread(closure_gaps.fetch_last_marker("o/r", 1)),
            "closure_gaps.fetch_requeued_gaps": lambda: unread(closure_gaps.fetch_requeued_gaps("o/r", 1)),
            "closure_gaps.fetch_gaps_section": lambda: unread(closure_gaps.fetch_gaps_section("o/r", 1)),
            "closure.unverified_at_merge": lambda: unread(closure.unverified_at_merge("o/r", 5)),
            "closure.fetch_issue(strict)": lambda: unread(closure.fetch_issue("o/r", 1, strict=True)),
            "triage._blocked_outcome": lambda: deferred(lambda: _with_labels_unread(lambda: triage._blocked_outcome(
                "o/r", 1, "t", "b", ["o/r#2"], [False], "", None))),
            "closure.fetch_pending_items": lambda: unread(closure.fetch_pending_items("o/r", 1)),
            "closure._covering_item": lambda: unread(closure._covering_item("o/r", 1, "staging database connection string")),
            "closure._wait_on_covering_item": lambda: deferred(lambda: closure._wait_on_covering_item(
                "o/r", 1, "UNVERIFIED", type("M", (), {"name": "db", "observe": "staging database connection string"})(),
                "closer text")),
            "waiting._is_staleness_item": lambda: unread(waiting._is_staleness_item(ITEM)),
            "waiting.unacted_answer": lambda: unread(waiting.unacted_answer(ITEM)),
            "waiting.open_waits": lambda: unread(waiting.open_waits(ITEM)),
            "waiting._merged_referencing_pr_commits": lambda: unread(waiting._merged_referencing_pr_commits("o/r", 1)),
            "precondition._suite_running": lambda: unread(precondition._suite_running("o/r", "a" * 40)),
            "precondition.checks_conclusion": lambda: unread(precondition.checks_conclusion(PR, "a" * 40)),
            "epic.open_referenced_issues": lambda: unread(epic.open_referenced_issues("o/r", "see #5")),
            "epic._issue_text": lambda: unread(epic._issue_text("o/r", 1)),
            "cross_repo.filed_elsewhere": lambda: unread(cross_repo.filed_elsewhere("o/r", 1)),
            "scope.find_existing_fork": lambda: unread(scope.find_existing_fork("o/r", "t", "d")),
            "scope.filed_comment_body": lambda: unread(scope.filed_comment_body("o/r", 2)),
            "scope.already_filed": lambda: unread(scope.already_filed("o/r", 2)),
            "scope.filed_issue_links": lambda: unread(scope.filed_issue_links("o/r", 2)),
            "scope.record_pending": lambda: unread(scope.record_pending("o/r", 1, "owner-only", "t", "b", "d")),
            # a caller defers
            "closure.check_closure_from_merged_pr": lambda: deferred(
                lambda: closure.check_closure_from_merged_pr("o/r", "Refs #7", "main")),
            "closure._tracked_blockers": lambda: deferred(
                lambda: closure._tracked_blockers("o/r", 1, ["blocked on #5"])),
            "owner_only.dependencies": lambda: deferred(lambda: owner_only.dependencies(ITEM, "Depends-on: #4")),
            "triage._held_wait": lambda: deferred(lambda: triage._held_wait("o/r", 1)),
            "decision.post_decision_proposal": lambda: deferred(
                lambda: decision.post_decision_proposal("o/r", 1, "ctx", "ask")),
            "decision._newer_owner_comment": lambda: deferred(
                lambda: decision._newer_owner_comment("o/r", 1, "2026-01-01T00:00:00Z")),
            "epic.process_plan_approval (issue text)": lambda: deferred(self._approve_with_unreadable_epic),
            "precondition._read_blocker": lambda: deferred(lambda: precondition._read_blocker(ITEM, ("o/r", 5))),
            # the documented safe outcome
            "precondition._owner_answered": lambda: precondition._owner_answered(ITEM) is True,
            "verify.delivery_gate": lambda: deferred(lambda: verify.delivery_gate("o/r", 1)),
            "paid_gate.fingerprint": lambda: raises(lambda: paid_gate.fingerprint("o/r", 1)),
            "stall._parked_targets": lambda: ("o/r", 2) in stall._parked_targets(nodes),
            "waiting._open_waiting": lambda: waiting._open_waiting("o/r") == [],
            "waiting.waiting_with_checks": lambda: waiting.waiting_with_checks("o/r") == [],
        }
        for name, check in cases.items():
            with self.subTest(reader=name):
                self.assertTrue(check())

    def _approve_with_unreadable_epic(self):
        from consumer import epic

        plan = "### Milestone 1: first\nBody\n"
        with patch("consumer.epic.current_issue_labels", return_value={waiting.STATE_NEEDS_HUMAN}), \
                patch("consumer.epic.epic_decision_phase", return_value=epic.PHASE_PLAN), \
                patch("consumer.epic.find_latest_plan_comment", return_value=plan), \
                patch("consumer.epic.parse_plan_comment", return_value=[("first", "body")]), \
                patch("consumer.epic.create_milestone_issues") as created:
            try:
                epic.process_plan_approval("o/r", 1)
            finally:
                created.assert_not_called()  # no milestone is filed without the duplicate filter

    def test_a_duplicate_filer_files_nothing_when_its_existence_check_cannot_be_read(self):
        from consumer import cross_repo
        from consumer import prosecutor_remaining_scope as scope

        self._unreadable_everything()
        blocks = [("o/other", "Fix the thing", "evidence\nproposed fix")]
        with patch("consumer.cross_repo.file_cross_repo_issue") as filed, \
                patch("consumer.cross_repo.post_issue_comment") as commented:
            with self.assertRaises(pool.RecordUnread):
                cross_repo.file_elsewhere("o/r", 1, blocks)
            pool.clear_deferred()
            with self.assertRaises(pool.RecordUnread):
                cross_repo.file_followups("o/r", 1, [("o/r", "Fix", "body text")])
            pool.clear_deferred()
            # a caller past redelivery gets the title back as failed, and still files nothing
            self.assertEqual(cross_repo.file_followups("o/r", 1, [("o/r", "Fix", "body text")], defer_unread=False),
                             ([], ["Fix"]))
        filed.assert_not_called()
        commented.assert_not_called()
        with patch("consumer.prosecutor_remaining_scope.file_scope_issue") as forked, \
                patch("consumer.prosecutor_remaining_scope.post_filed_comment") as marked:
            outcome = scope.dispatch_prosecutor_remaining_scope(
                "o/r", 2, "### Remaining scope\nTitle\nA body of the remainder\n")
        self.assertIn("nothing filed", outcome)
        forked.assert_not_called()
        marked.assert_not_called()
        with patch("consumer.prosecutor_remaining_scope.already_filed", return_value=False), \
                patch("consumer.prosecutor_remaining_scope.file_scope_issue") as forked, \
                patch("consumer.prosecutor_remaining_scope.post_filed_comment") as marked:
            outcome = scope.dispatch_prosecutor_remaining_scope(
                "o/r", 2, "### Remaining scope\nTitle\nA body of the remainder\n")
        self.assertIn("could not be read", outcome)  # the search for an existing fork failed: nothing is forked
        forked.assert_not_called()
        marked.assert_not_called()

    def test_a_label_list_that_cannot_be_read_posts_no_missing_label_comment(self):
        from consumer import transition

        runs = []

        def run(args, env=None):
            runs.append(args)
            return MagicMock(returncode=0, stdout="", stderr="")

        with patch("consumer.bounds.enforce", return_value=True), patch("consumer.transition.env_for", return_value={}), \
                patch("consumer.transition._labels_of", return_value=set()), \
                patch("consumer.transition._repo_has_label", return_value=None), \
                patch("consumer.issue_state._run", side_effect=run):
            self.assertFalse(transition._write_issue_locked(ITEM, waiting.STATE_WAITING))
        self.assertFalse([a for a in runs if "comment" in a])

    def test_a_spent_budget_whose_labels_cannot_be_read_is_not_escalated(self):
        with patch("consumer.issue_state.current_issue_labels", return_value=None), \
                patch("consumer.routes.apply_route") as routed, patch("consumer.retry.fault") as faulted:
            budget._escalate("o/r", 1, [{"at": "2026-12-01T00:00:00+00:00", "agent": "implementer", "outcome": "x"}], 3)
        routed.assert_not_called()
        faulted.assert_not_called()
