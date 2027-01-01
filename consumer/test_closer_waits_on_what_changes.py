"""An UNVERIFIED closer whose only unmet item is not yet observable waits; it never reaches `needs-human`."""
import time
import unittest
from unittest.mock import patch

from consumer import run_item
from consumer._testing import no_decider
from consumer import waiting
from consumer.test_needs_human import R
from consumer.test_verification_outcomes import CloserBase
from consumer.transition import Item

BLOCKER = "example-owner/biffo-template#32"


@no_decider
class WaitsTest(CloserBase):
    def setUp(self):
        super().setUp()
        self.stored: dict = {}
        self.waiting_writes: list = []
        for target, kw in (
            ("consumer.waiting._write_record", {"side_effect": lambda item, cid, targets, reason, **ex:
                                                self.waiting_writes.append((targets, reason, ex)) or True}),
            ("consumer.waiting._ensure_waiting_label", {}),
            ("consumer.waiting.transition", {"side_effect": lambda item, state: self.write(item, state)}),
        ):
            patch(target, **kw).start()

    def test_the_only_unmet_item_names_an_open_issue_as_its_blocker(self):
        text = ("Code and tests are met.\n\n### Pending\n- Scout works on dev -- waits on: Scout is broken on dev\n"
                f"Verifier: [fail] Scout run 500s on dev; tracked in {BLOCKER}\nVERDICT: UNVERIFIED")
        with patch("consumer.waiting.read_target", return_value={"state": "open", "labels": [], "is_pr": False}), \
                patch("consumer.waiting.is_met", return_value=False), \
                patch("consumer.waiting.reaches", return_value=False), \
                patch("consumer.waiting.load_enabled_repos", return_value={R, "example-owner/biffo-template"}), \
                patch("consumer.waiting.wait_on", return_value=True) as wait:
            out = self.close(text)
        self.assertEqual(wait.call_args.args[:3], (Item(R, 5), [BLOCKER], waiting.CLOSER_PENDING_REASON))
        self.assertNotIn("needs-human", self.states(Item(R, 5)))
        self.assertIn("waiting on", out)
        self.assertEqual(self.comments, [])

    def test_a_refused_blocker_wait_falls_back_to_a_timed_recheck(self):
        text = ("### Pending\n- Scout works on dev -- waits on: Scout is broken on dev\n"
                f"Verifier: [fail] Scout run 500s on dev; tracked in {BLOCKER}\nVERDICT: UNVERIFIED")

        def refuse(item, targets, reason, on_refusal=None, **kw):
            on_refusal("x does not exist (or cannot be read)")
            return False

        with patch("consumer.waiting.read_target", return_value={"state": "open", "labels": [], "is_pr": False}), \
                patch("consumer.waiting.is_met", return_value=False), \
                patch("consumer.waiting.reaches", return_value=False), \
                patch("consumer.waiting.load_enabled_repos", return_value={R, "example-owner/biffo-template"}), \
                patch("consumer.waiting.wait_on", side_effect=refuse):
            out = self.close(text)
        (targets, reason, extras), = self.waiting_writes
        self.assertEqual((targets, reason), ([], waiting.CLOSER_PENDING_REASON))
        self.assertEqual(extras["timed_rechecks"], 1)
        self.assertNotIn("needs-human", self.states(Item(R, 5)))
        self.assertIn("timed re-check", out)

    def test_a_pending_item_naming_a_post_deploy_event_waits_for_it(self):
        text = ("### Pending\n- #1676 releases after deploy -- waits on: "
                "workflow_succeeded(o/r, deploy.yml, 0123456789abcdef0123456789abcdef01234567)\nVERDICT: UNVERIFIED")
        with patch("consumer.waiting.wait_on", return_value=True) as wait:
            out = self.close(text)
        self.assertEqual(wait.call_args.args[:3], (Item(R, 5), [], waiting.CLOSER_PENDING_REASON))
        self.assertEqual(wait.call_args.kwargs["checks"][0][0], "workflow_succeeded")
        self.assertNotIn("needs-human", out)
        self.assertEqual(self.states(Item(R, 5)), [])

    def test_no_observable_condition_is_a_time_recheck(self):
        text = "### Pending\n- the fleet's post-merge dev verification run -- waits on: the next verification run\nVERDICT: UNVERIFIED"
        before = time.time()
        with patch("consumer.waiting.wait_on") as wait:
            out = self.close(text)
        wait.assert_not_called()
        (targets, reason, extras), = self.waiting_writes
        self.assertEqual((targets, reason), ([], waiting.CLOSER_PENDING_REASON))
        self.assertGreater(extras["recheck_at"], before)
        self.assertEqual(extras["timed_rechecks"], 1)
        self.assertEqual(self.states(Item(R, 5)), ["waiting"])
        self.assertNotIn("needs-human", out)

    def test_the_timed_wait_is_bounded(self):
        rec = {"targets": [], "reason": waiting.CLOSER_PENDING_REASON, "timed_rechecks": waiting.MAX_TIMED_RECHECKS}
        with patch("consumer.waiting.find_record", return_value=(1, rec)):
            self.assertFalse(waiting.wait_until(Item(R, 5)))
        self.assertEqual(self.waiting_writes, [])

    def test_a_question_for_the_owner_stays_needs_human(self):
        text = "### Pending\n- x -- waits on: soon\n### Decision\nShould this ship?\nVERDICT: UNVERIFIED"
        self.close(text)
        self.assertEqual(self.states(Item(R, 5)), ["needs-human"])


class TimedRecheckTest(unittest.TestCase):
    def rec(self, due):
        return {"targets": [], "reason": waiting.CLOSER_PENDING_REASON, "recheck_at": due}

    def _run(self, due):
        with patch("consumer.waiting.current_issue_view", return_value=(False, {"waiting"})), \
                patch("consumer.waiting.find_record", return_value=(1, self.rec(due))), \
                patch("consumer.waiting._next_step", side_effect=lambda i, r, step: step()), \
                patch("consumer.closure.recheck_closure", return_value="UNVERIFIED: x") as rerun:
            return waiting.recheck(Item(R, 5)), rerun

    def test_not_due_keeps_waiting(self):
        out, rerun = self._run(time.time() + 3600)
        self.assertIn("still waiting", out)
        rerun.assert_not_called()

    def test_due_runs_the_closer_again(self):
        _, rerun = self._run(time.time() - 1)
        rerun.assert_called_once_with(R, 5, trigger=run_item.TIMED_RECHECK)

    def test_the_record_round_trips(self):
        body = waiting.format_record([], waiting.CLOSER_PENDING_REASON, recheck_at=1.8e9, timed_rechecks=2)
        rec = waiting.parse_record(body)
        self.assertEqual((rec["recheck_at"], rec["timed_rechecks"]), (1.8e9, 2))


if __name__ == "__main__":
    unittest.main()
