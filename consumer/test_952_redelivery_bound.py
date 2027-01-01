"""A failed read (pool.RecordUnread) is redelivered every 20 minutes only DELIVERIES_BEFORE_DELAY times; from then
on it is hidden for UNREAD_DELAY_SECONDS, and never dropped (#952)."""
from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout
from unittest import mock

from consumer import closure, epic, event_source, no_verdict, poll, pool
from consumer.test_poll import SECRET, attrs, sign
from consumer.test_poll_owner_comment import comment_body

REPO = "example-owner/biffo-platform"
ISSUE = json.dumps({"repository": {"full_name": REPO}, "issue": {"number": 7}})


class Source:
    secret = "s"

    def __init__(self, fail=False):
        self.deleted, self.delayed, self.fail = [], [], fail

    def delete(self, message):
        self.deleted.append(message)

    def extend(self, message):
        pass

    def delay(self, message, seconds):
        if self.fail:
            raise OSError("visibility")
        self.delayed.append(seconds)


def message(count: int | None) -> dict:
    out = {"Body": ISSUE, "MessageAttributes": {}, "MessageId": "m1", "ReceiptHandle": "r1"}
    if count is not None:
        out["Attributes"] = {"ApproximateReceiveCount": str(count)}
    return out


class Bound(unittest.TestCase):
    def setUp(self):
        self.out = io.StringIO()
        quiet = redirect_stdout(self.out)
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)
        self.addCleanup(pool.clear_deferred)
        pool.clear_deferred()
        self.kept = []
        dispatcher = mock.Mock(keep_deferred=lambda source, m: self.kept.append(m))
        patcher = mock.patch.object(poll, "get_dispatcher", return_value=dispatcher)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_handle(self, count, error, source=None):
        source, msg = source or Source(), message(count)
        self.kept.clear()
        with mock.patch.object(poll, "route_message", side_effect=lambda *a: pool.defer("record unread", error)):
            poll._handle(source, msg)
        self.assertFalse(pool.deferred_on_this_thread())
        return source, msg

    def test_table(self):
        day = poll.UNREAD_DELAY_SECONDS
        for error, count, delayed in (
            (pool.RecordUnread, None, []),
            (pool.RecordUnread, 1, []),
            (pool.RecordUnread, 2, []),
            (pool.RecordUnread, 3, [day]),
            (pool.RecordUnread, 11, [day]),
            (pool.AgentDeferred, 9, []),  # a drain: released at once for the restarted poller, as before
            (pool.UsageLimited, 9, []),  # a usage-limit pause: released on resume, as before
        ):
            with self.subTest(error=error.__name__, count=count):
                source, msg = self.run_handle(count, error)
                self.assertEqual(source.delayed, delayed)
                # never dropped; a delayed one is not kept, so no drain or resume releases it early
                self.assertEqual((source.deleted, self.kept), ([], [] if delayed else [msg]))

    def test_delay_is_logged_with_the_count_and_the_reason(self):
        self.run_handle(3, pool.RecordUnread)
        self.assertIn("delivered 3 times (record unread): next delivery within 12 hours", self.out.getvalue())

    def test_a_failed_delay_still_keeps_the_event(self):
        source, msg = self.run_handle(4, pool.RecordUnread, Source(fail=True))
        self.assertEqual((source.deleted, self.kept), ([], [msg]))
        self.assertIn("could not be delayed", self.out.getvalue())

    def test_pool_deferral(self):
        self.assertIsNone(pool.deferral())
        with self.assertRaises(pool.RecordUnread):
            pool.defer("why", pool.RecordUnread)
        self.assertEqual(pool.deferral(), (pool.RecordUnread, "why"))
        pool.clear_deferred()
        self.assertIsNone(pool.deferral())


class OwnerCommentOnAnEpic(unittest.TestCase):
    """The real owner-comment path (route_message to the epic's closer): a failed read keeps its RecordUnread type."""

    def setUp(self):
        quiet = redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)
        self.addCleanup(pool.clear_deferred)
        pool.clear_deferred()
        self.kept = []
        self.patch("consumer.poll.get_dispatcher",
                   return_value=mock.Mock(keep_deferred=lambda source, m: self.kept.append(m)))
        self.patch("consumer.poll.load_enabled_repos", return_value=["owner/repo"])
        self.patch("consumer.poll.fleet_bot_login", return_value="fleet-bot")
        self.patch("consumer.poll.current_issue_view", return_value=(False, {"epic", "needs-human"}))
        self.patch("consumer.poll.has_milestones", return_value=True)
        self.patch("consumer.waiting.unacted_answer", return_value=None)
        self.patch("consumer.waiting.find_record", return_value=(1, {"targets": [("owner/repo", 7)]}))
        self.patch("consumer.waiting.is_met", return_value=True)
        self.patch("consumer.waiting.drop_target_wait", return_value=True)
        self.patch("consumer.stall.escalated", return_value=False)
        self.patch("consumer.poll._resolved_choice", return_value=None)

    def patch(self, target, **kw):
        patcher = mock.patch(target, **kw)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def deliver(self):
        body = comment_body(labels=("epic", "needs-human"))
        source = Source()
        source.secret = SECRET
        msg = message(poll.DELIVERIES_BEFORE_DELAY)
        msg.update(Body=body, MessageAttributes=attrs("issue_comment", sign(body)))
        self.kept.clear()
        poll._handle(source, msg)
        return source, msg

    def assert_delayed(self):
        source, _ = self.deliver()
        self.assertEqual((source.delayed, source.deleted, self.kept), ([poll.UNREAD_DELAY_SECONDS], [], []))

    def test_closer_inputs_unreadable(self):
        self.patch("consumer.waiting._gh_json", return_value=None)
        self.patch("consumer.epic.fetch_raw_comments", side_effect=RuntimeError("gh"))
        self.assert_delayed()

    def test_issue_unreadable(self):
        self.patch("consumer.epic.closer_inputs", return_value="key")
        self.patch("consumer.closure.fetch_issue", return_value=None)
        self.patch("consumer.escalate._default_branch", return_value="main")
        self.assert_delayed()

    def test_closer_run_defers_on_a_failed_read(self):
        self.patch("consumer.epic.closer_inputs", return_value="key")
        self.patch("consumer.closure.recheck_closure",
                   side_effect=lambda *a, **k: pool.defer("comments unread", pool.RecordUnread))
        self.assert_delayed()

    def test_a_drain_is_still_released_for_the_restarted_poller(self):
        self.patch("consumer.epic.closer_inputs", return_value="key")
        self.patch("consumer.closure.recheck_closure", side_effect=lambda *a, **k: pool.defer("draining"))
        source, msg = self.deliver()
        self.assertEqual((source.delayed, source.deleted, self.kept), ([], [], [msg]))

    def test_no_verdict_run_that_could_not_be_recorded(self):
        self.patch("consumer.epic.closer_inputs", return_value="key")
        self.patch("consumer.no_verdict.runs_on", return_value=2)  # counted, the wait never recorded
        self.patch("consumer.no_verdict._counted", return_value=(None, {}, None))
        self.assert_delayed()

    def test_no_verdict_record_unread_deferrals(self):
        item = epic.Item("owner/repo", 5, epic.KIND_EPIC)
        self.addCleanup(no_verdict._SEEN.clear)
        self.addCleanup(no_verdict._CAUSE.clear)
        for name, entry, run in (
            ("held_without_a_run", {"runs": 2},
             lambda: no_verdict.held_without_a_run(item, "closer", "key")),
            ("after_no_verdict", {},
             lambda: no_verdict.after_no_verdict(item, "closer", no_verdict.NO_VERDICT_LINE, "key", lambda: None)),
        ):
            unread = mock.patch.object(no_verdict, "_counted", return_value=(None, entry, None))
            with self.subTest(name), unread, self.assertRaises(pool.RecordUnread):
                run()

    def test_the_closer_did_not_run(self):
        self.assertFalse(epic.closure_ran(epic.CLOSURE_UNREAD))
        self.assertFalse(epic.closure_ran(closure.CLOSURE_NOT_READ))


class ReceiveCount(unittest.TestCase):
    def test_receive_count(self):
        self.assertEqual(event_source.receive_count({"Attributes": {"ApproximateReceiveCount": "4"}}), 4)
        for bad in ({}, {"Attributes": {}}, {"Attributes": {"ApproximateReceiveCount": "x"}}, {"Attributes": None}):
            self.assertEqual(event_source.receive_count(bad), 1)

    def test_sqs_asks_for_the_count_and_delays_by_visibility(self):
        seen = {}

        class Client:
            def receive_message(self, **kw):
                seen.update(kw)
                return {"Messages": []}

            def change_message_visibility(self, **kw):
                seen["visibility"] = kw

        source = event_source.SqsSource(Client(), "q", "s")
        source.receive()
        self.assertIn("ApproximateReceiveCount", seen["MessageSystemAttributeNames"])
        source.delay({"ReceiptHandle": "r"}, 600)
        self.assertEqual(seen["visibility"], {"QueueUrl": "q", "ReceiptHandle": "r", "VisibilityTimeout": 600})

    def test_sqs_delay_fits_in_the_time_left_since_receipt(self):
        now, asked = [1000.0], []

        class Client:
            def receive_message(self, **kw):
                return {"Messages": [{"ReceiptHandle": "r"}]}

            def change_message_visibility(self, VisibilityTimeout, **kw):
                if now[0] - 1000.0 + VisibilityTimeout > 43200:  # as SQS: refused, not shortened
                    raise ValueError("Total VisibilityTimeout for the message is beyond the limit")
                asked.append(VisibilityTimeout)

        source = event_source.SqsSource(Client(), "q", "s")
        with mock.patch.object(event_source.time, "monotonic", lambda: now[0]):
            for ran in (0.05, 1.2, 3600, 11 * 3600):
                with self.subTest(ran=ran):
                    now[0] = 1000.0
                    (m,) = source.receive()
                    now[0] += ran
                    source.delay(m, poll.UNREAD_DELAY_SECONDS)
                    self.assertAlmostEqual(asked[-1], 43200 - 60 - ran, delta=1)

    def test_delivery_log_stamps_the_count(self):
        from consumer import test_event_source as t

        case = unittest.TestCase()
        with redirect_stdout(io.StringIO()):
            world = t.LogWorld(case)
            self.addCleanup(case.doCleanups)
            world.publish("issues", t.labeled())
            counts = []
            for _ in range(2):
                (m,) = world.receive()
                counts.append(event_source.receive_count(m))
                world.clock.advance(event_source.VISIBILITY_TIMEOUT + 1)
        self.assertEqual(counts, [1, 2])

    def test_delivery_log_delay_hides_the_message_for_that_long(self):
        from consumer import test_event_source as t

        case = unittest.TestCase()
        with redirect_stdout(io.StringIO()):
            world = t.LogWorld(case)
            self.addCleanup(case.doCleanups)
            world.publish("issues", t.labeled())
            (m,) = world.receive()
            world.source.delay(m, 5000)
            world.clock.advance(event_source.VISIBILITY_TIMEOUT + 1)
            self.assertEqual(world.receive(), [])
            world.clock.advance(5000)
            self.assertEqual(len(world.receive()), 1)


if __name__ == "__main__":
    unittest.main()
