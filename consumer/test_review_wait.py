"""A required review that has only not arrived yet is waited for; a person is asked after the timeout."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from consumer import config, poll, waiting
from consumer import decide as D
from consumer.test_review_rework import PR, REPO, SHA, _decide, _review

OLD_HEAD = "0" * 40


def _run(entry=None, minutes=None, written=True, **github):
    """decide() on a SURVIVES PR, with the record's `review_wait` entry; (decision, human, timer, update)."""
    cfg = config.Config(review_wait_minutes={} if minutes is None else {REPO: minutes})
    github.setdefault("review", "REVIEW_REQUIRED")
    with (
        patch("consumer.config.get", return_value=cfg),
        patch("consumer.waiting.find_record", return_value=(1, {"review_wait": entry} if entry else {})),
        patch("consumer.waiting.update_record", return_value=written) as update,
        patch("consumer.waiting.wait_for_timer", return_value=True) as timer,
    ):
        decision, _, human = _decide(**github)
    return decision, human, timer, update


class RecheckReusesVerdictTest(unittest.TestCase):
    """A re-check made only to look for a review runs no new prosecutor session, whatever the verdict."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.runs = 0
        self.head = SHA
        for target, kw in (
            ("consumer.poll._verdict_path", {"side_effect": lambda r, n: Path(tmp.name) / f"{n}.json"}),
            ("consumer.poll.pr_diff_fingerprint", {"return_value": "fp"}),
            ("consumer.poll._live_head", {"side_effect": lambda r, n: self.head}),
            ("consumer.poll.rebase_if_conflicting", {}),
            ("consumer.poll.loop_breaker.note_decision", {}),
            ("consumer.poll.prosecute_pr", {"side_effect": self._prosecute}),
        ):
            p = patch(target, **kw)
            p.start()
            self.addCleanup(p.stop)
        self.token = "UNVERIFIED"

    def _prosecute(self, *args, result, **kwargs):
        self.runs += 1
        result["full_text"] = "CONFIDENCE: HIGH -- the tests could not run here"
        return self.token

    def _dispatch(self, decision, **kwargs):
        with patch("consumer.poll.decide", return_value=decision) as decide_mock:
            poll._dispatch_pr(REPO, PR, self.head, "agent/1", "t", "Closes #1", "main", **kwargs)
        return decide_mock

    def _review_wait(self):
        """The decision decide() really makes for a mergeable PR with no review yet."""
        return _run()[0]

    def test_each_look_for_a_review_reuses_the_unverified_verdict(self):
        for token in ("UNVERIFIED", "SURVIVES"):
            with self.subTest(token=token):
                self.token, self.runs = token, 0
                poll.forget_verdict(REPO, PR)
                waiting_decision = self._review_wait()
                for _ in range(3):
                    decide_mock = self._dispatch(waiting_decision)
                self.assertEqual(self.runs, 1)
                self.assertEqual(decide_mock.call_args.args[2], token)

    def test_a_re_check_after_any_other_decision_prosecutes_again(self):
        other = D.Decision(merged=False, action=D.ACTION_WAIT, reason="waiting on its check suite")
        self._dispatch(self._review_wait())
        self._dispatch(other)  # reuses, then the PR waits on something the verdict depends on
        self.assertEqual(self.runs, 1)
        self._dispatch(other)
        self.assertEqual(self.runs, 2)

    def test_a_code_scanning_retry_keeps_the_unverified_verdict(self):
        for result in (D.COULD_NOT_READ, D.NOT_ANALYSED):
            for written in (True, False):
                with self.subTest(result=result, written=written):
                    self.runs = 0
                    poll.forget_verdict(REPO, PR)
                    review_wait = self._review_wait()
                    with patch("consumer.waiting.wait_for_code_scanning_retry", return_value=written):
                        scan_wait = D.wait_for_code_scanning(REPO, PR, D.code_scanning_hold(result))
                    for decision in (review_wait, scan_wait, review_wait):
                        decide_mock = self._dispatch(decision)
                    self.assertEqual(self.runs, 1)
                    self.assertEqual(decide_mock.call_args.args[2], "UNVERIFIED")

    def test_a_decision_deferred_before_it_was_made_reuses_the_verdict(self):
        for error in (poll.pool.RecordUnread, poll.pool.UsageLimited):
            with self.subTest(error=error.__name__):
                self.runs = 0
                poll.forget_verdict(REPO, PR)
                with patch("consumer.poll.decide", side_effect=error("unread")), self.assertRaises(error):
                    poll._dispatch_pr(REPO, PR, self.head, "agent/1", "t", "Closes #1", "main")
                self._dispatch(self._review_wait())
                self.assertEqual(self.runs, 1)

    def test_a_new_head_or_a_forced_run_prosecutes_again(self):
        self._dispatch(self._review_wait())
        self.head = "1" * 40  # the same diff after a base merge
        self._dispatch(self._review_wait())
        self.assertEqual(self.runs, 2)
        self._dispatch(self._review_wait(), force_prosecute=True)
        self.assertEqual(self.runs, 3)

    def test_the_other_waits_that_do_not_depend_on_the_verdict_keep_it(self):
        with patch("consumer.waiting.wait_for_timer", return_value=True):
            self.assertTrue(D.wait_for_reviewer(REPO, PR, SHA, "s").keep_verdict)
        with patch("consumer.waiting.wait_for_diff_retry", return_value=True):
            self.assertTrue(D.wait_for_diff(REPO, PR, "s").keep_verdict)
        with (
            patch("consumer.waiting.find_record", return_value=(None, None)),
            patch("consumer.waiting.wait_for_merge_retry", return_value=True),
            patch("consumer.pool.submit_background"),
        ):
            self.assertTrue(D.retry_clean_merge(REPO, PR, SHA, "UNVERIFIED", "s", "r").keep_verdict)
        with (
            patch("consumer.waiting.find_record", return_value=(None, None)),
            patch("consumer.waiting.wait_for_merge_retry", return_value=False),
        ):
            self.assertTrue(D.retry_clean_merge(REPO, PR, SHA, "UNVERIFIED", "s", "r").keep_verdict)


class ReviewWaitTest(unittest.TestCase):
    def assert_waits(self, human, timer, decision):
        human.assert_not_called()
        self.assertEqual(decision.action, D.ACTION_WAIT)
        self.assertLessEqual(timer.call_args.args[2], D.LATE_REVIEW_RECHECK_SECONDS)

    def test_no_review_yet_waits_and_records_when_the_wait_began(self):
        decision, human, timer, update = _run()
        self.assert_waits(human, timer, decision)
        entry = update.call_args.kwargs["review_wait"]
        self.assertEqual(entry["head"], SHA)
        self.assertAlmostEqual(entry["since"], time.time(), delta=60)

    def test_a_comment_or_a_dismissed_review_keeps_the_wait_and_its_start(self):
        for state in ("COMMENTED", "DISMISSED"):
            with self.subTest(state=state):
                decision, human, timer, update = _run(
                    {"head": SHA, "since": time.time() - 60}, reviews=[_review(state=state)]
                )
                self.assert_waits(human, timer, decision)
                update.assert_not_called()

    def test_the_approval_merges(self):
        decision, human, _, _ = _run(
            {"head": SHA, "since": time.time() - 240},
            status="CLEAN",
            merged=True,
            review="APPROVED",
            reviews=[_review(state="APPROVED")],
        )
        self.assertTrue(decision.merged)
        human.assert_not_called()

    def test_after_the_timeout_the_ask_says_no_review_has_arrived(self):
        decision, human, timer, update = _run({"head": SHA, "since": time.time() - 31 * 60})
        args = human.call_args.args
        self.assertEqual(args[3:5], ("merge", "REVIEW_REQUIRED"))
        for text in args[5:7]:
            self.assertIn("no approving review has arrived in 30 minutes", text)
            self.assertNotIn("a person has to review", text)
        timer.assert_not_called()
        self.assertEqual(update.call_args.kwargs, {"review_wait": None})

    def test_a_new_head_re_enters_the_wait(self):
        decision, human, timer, update = _run({"head": OLD_HEAD, "since": 1.0})
        self.assert_waits(human, timer, decision)
        self.assertEqual(update.call_args.kwargs["review_wait"]["head"], SHA)

    def test_the_timeout_is_configurable_and_zero_asks_at_once(self):
        decision, human, timer, _ = _run({"head": SHA, "since": time.time() - 31 * 60}, minutes=60)
        self.assert_waits(human, timer, decision)
        _, human, timer, _ = _run(minutes=0)
        self.assertEqual(human.call_args.args[3:5], ("merge", "REVIEW_REQUIRED"))
        timer.assert_not_called()

    def test_an_approval_that_is_not_enough_goes_to_a_person(self):
        _, human, timer, _ = _run(reviews=[_review(state="APPROVED")])
        self.assertEqual(human.call_args.args[3:5], ("merge", "REVIEW_REQUIRED"))
        timer.assert_not_called()

    def test_a_strangers_approval_does_not_end_the_wait(self):
        decision, human, timer, _ = _run(reviews=[_review(state="APPROVED", login="x", kind="User")])
        self.assert_waits(human, timer, decision)

    def test_a_start_time_that_cannot_be_recorded_is_deferred(self):
        with self.assertRaises(D.pool.RecordUnread):
            _run(written=False)

    def test_the_record_keeps_the_entry(self):
        entry = {"head": SHA, "since": 12.5}
        self.assertEqual(waiting.parse_record(waiting.format_record([], "r", review_wait=entry))["review_wait"], entry)

    def test_the_config_reads_the_table_and_refuses_a_negative(self):
        cfg = config.from_dict({"pr": {"review_wait_minutes": {REPO: 5}}})
        self.assertEqual((cfg.review_wait_minutes_for(REPO), cfg.review_wait_minutes_for("o/other")), (5, 30))
        with self.assertRaises(config.ConfigError):
            config.from_dict({"pr": {"review_wait_minutes": {REPO: -1}}})


if __name__ == "__main__":
    unittest.main()
