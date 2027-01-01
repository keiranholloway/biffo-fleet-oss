"""A stall marker is only good until something newer parks the item (consumer/waiting.py _release_escalated).

The GitHub side is an in-memory issue (comments and labels), so the real record writer, transition(),
_stall_is_current() and the stall escalation all run."""
from __future__ import annotations

import json
import subprocess
import unittest
from unittest.mock import patch

from consumer import run_item
from consumer._testing import no_decider
from consumer import closure, epic, escalate, lease, no_verdict, pool, stall, waiting
from consumer.transition import Item, transition

ITEM = Item("o/r", 5)
BOT = {"login": "fleet[bot]", "type": "Bot", "id": 1}
TARGET = ("o/r", 1)


def done(stdout="", code=0):
    return subprocess.CompletedProcess([], code, stdout, "")


class FakeIssue:
    """One open issue: its comments (fleet-authored) and labels."""

    def __init__(self, labels=("waiting",)):
        self.comments: list[dict] = []
        self.labels = set(labels)
        self._add(waiting.format_record([TARGET], "waiting on #1"))

    def _add(self, body):
        self.comments.append({"id": len(self.comments) + 1, "body": body, "user": BOT})

    def record(self):
        return waiting.find_record(ITEM)[1]

    def gh(self, repo, args):
        if "--paginate" in args:  # the comments read
            return done(json.dumps(self.comments))
        body = args[-1].removeprefix("body=")
        if "PATCH" in args:
            cid = int(args[3].rsplit("/", 1)[1])
            next(c for c in self.comments if c["id"] == cid)["body"] = body
        else:
            self._add(body)
        return done()

    def run(self, args, env=None):  # waiting._run: `gh issue comment`
        if args[1:3] == ["issue", "comment"]:
            self._add(args[args.index("--body") + 1])
        return done()

    def write_label(self, item, label):
        self.labels = (self.labels - {"ready", "waiting", "needs-human"}) | {label}
        return True

    def post(self, repo, number, body):
        self._add(body)
        return True


class Case(unittest.TestCase):
    labels = ("waiting",)

    def setUp(self):
        self.issue = FakeIssue(self.labels)
        self.met = True
        self.dispatched: list = []
        patches = [
            patch("consumer.waiting._gh", self.issue.gh),
            patch("consumer.waiting._run", self.issue.run),
            patch("consumer.waiting.env_for", lambda r: {}),
            patch("consumer.waiting.trusted_comments", lambda cs: list(cs)),
            patch("consumer.waiting.is_met", lambda t, w=None: self.met),
            patch("consumer.waiting._ensure_waiting_label", lambda r: None),
            patch("consumer.transition._write_issue", self.issue.write_label),
            patch("consumer.issue_state.current_issue_labels", lambda r, n: set(self.issue.labels)),
            patch("consumer.epic_state.current_issue_labels", lambda r, n: set(self.issue.labels)),
            patch("consumer.waiting.current_issue_view", lambda r, n: (False, set(self.issue.labels))),
            patch("consumer.poll.dispatch_ready", lambda r, n: self.dispatched.append(n)),
            patch("consumer.escalate.post_issue_comment", self.issue.post),
            patch("consumer.escalate._default_branch", lambda r: None),
            patch("consumer.escalate.item_context", lambda i: "context"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def escalate_stall(self):
        """The real stall pass finds the wait impossible and parks the item."""
        nodes = {("o/r", 5): {"repo": "o/r", "number": 5, "labels": set(self.issue.labels),
                              "rec": self.issue.record()}}
        with patch("consumer.stall._load", lambda repos: nodes), \
                patch("consumer.stall._parked_targets", lambda n: set()), \
                patch("consumer.stall._state_changed_at", lambda r, n: 0.0), \
                patch("consumer.stall.assess", lambda node: ("impossible", "o/r#1 was closed as not planned")):
            self.assertEqual(len(stall.escalate_stalled(["o/r"])), 1)
        self.assertTrue(stall.escalated(self.issue.record()))
        self.assertIn("needs-human", self.issue.labels)

    def release(self):
        return waiting.recheck(ITEM)

    def assert_decision_kept(self):
        before = [c["body"] for c in self.issue.comments]
        with patch("consumer.epic.run_epic_closure") as closer:
            out = self.release()
        self.assertEqual(out, "not waiting")
        closer.assert_not_called()
        self.assertIn("needs-human", self.issue.labels)
        self.assertNotIn("ready", self.issue.labels)
        self.assertEqual([c["body"] for c in self.issue.comments], before)
        self.assertEqual(self.dispatched, [])


@no_decider
class LaterDecisionTest(Case):
    def reserved_choice(self):
        with patch("consumer.decision.post_decision_proposal", lambda *a, **k: None):
            self.assertTrue(escalate.decide(ITEM, reserved="the owner's choice",
                                            fallback_comment="Closure check: **UNVERIFIED** -- approve or decline"))

    def test_true_stall_escalation_is_released(self):
        self.escalate_stall()
        self.assertEqual(self.release(), "released to ready (stalled decision withdrawn)")
        self.assertIn("ready", self.issue.labels)

    def test_unmarked_later_decision_is_kept(self):
        self.escalate_stall()
        self.reserved_choice()
        self.assert_decision_kept()

    def test_silent_repeat_failure_is_kept(self):
        with patch("consumer.escalate._decider_proposal", lambda *a: None), \
                patch("consumer.precondition.take_recommended", lambda *a: None):
            escalate.fail(ITEM, "closer", "UNVERIFIED", "cannot verify")
            self.issue.write_label(ITEM, "waiting")
            self.escalate_stall()
            count = len(self.issue.comments)
            escalate.fail(ITEM, "closer", "UNVERIFIED", "cannot verify")
        self.assertEqual(len(self.issue.comments), count)  # silent: the stall comment is still the newest
        self.assert_decision_kept()

    def test_old_marker_with_later_marked_closer_decision_is_kept(self):
        self.escalate_stall()
        from consumer.decision import DECISION_COMMENT_MARKER

        self.issue._add(f"{DECISION_COMMENT_MARKER} -- the closer asks: which option?")
        self.assert_decision_kept()
        self.assertTrue(stall.escalated(self.issue.record()))  # the record still carried the old marker


@no_decider
class LaterDecisionOnEpicTest(LaterDecisionTest):
    labels = ("waiting", "epic")

    def setUp(self):
        super().setUp()
        inputs = patch("consumer.epic.closer_inputs", return_value="inputs")
        inputs.start()
        self.addCleanup(inputs.stop)

    def test_true_stall_escalation_is_released(self):
        self.escalate_stall()
        with patch("consumer.epic.run_epic_closure", return_value="CLOSE: closed") as closer:
            out = self.release()
        closer.assert_called_once_with("o/r", 5, trigger=run_item.MET_WAIT)
        self.assertTrue(out.startswith("released to the epic closer"), out)
        self.assertNotIn("ready", self.issue.labels)
        self.assertFalse(stall.escalated(self.issue.record()))
        self.assertEqual(self.issue.record()["targets"], [TARGET])


class EpicCloserNotRunTest(Case):
    labels = ("waiting", "epic")

    def setUp(self):
        super().setUp()
        no_verdict.reset()  # runs counted in memory by one test would count against the next one's
        self.addCleanup(no_verdict.reset)
        inputs = patch("consumer.epic.closer_inputs", return_value="inputs")
        inputs.start()
        self.addCleanup(inputs.stop)

    def assert_retried(self, first):
        self.assertFalse(first.startswith("released"), first)
        self.assertTrue(stall.escalated(self.issue.record()))
        self.assertNotIn("ready", self.issue.labels)
        with patch("consumer.closure.recheck_closure", return_value="CLOSE: closed") as closer:
            out = self.release()
        closer.assert_called_once_with("o/r", 5, trigger=run_item.MET_WAIT)
        self.assertTrue(out.startswith("released to the epic closer"), out)
        self.assertFalse(stall.escalated(self.issue.record()))

    def test_deferred(self):
        self.escalate_stall()
        with patch("consumer.closure.recheck_closure", side_effect=pool.AgentDeferred("draining")):
            first = self.release()
        self.assert_retried(first)

    def test_lease_held(self):
        self.escalate_stall()
        with lease.hold(lease.closure_lease("o/r", 5)) as held:
            self.assertTrue(held)
            first = self.release()
        self.assert_retried(first)

    def test_issue_unreadable(self):
        self.escalate_stall()
        with patch("consumer.closure.recheck_closure", return_value=closure.CLOSURE_NOT_READ):
            first = self.release()
        self.assert_retried(first)

    def test_closer_raises(self):
        self.escalate_stall()
        with patch("consumer.closure.recheck_closure", side_effect=RuntimeError("clone failed")):
            first = self.release()
        self.assert_retried(first)

    def test_closer_ended_without_a_verdict(self):
        self.escalate_stall()
        with patch("consumer.closure.recheck_closure", return_value="NONE: left open"):
            first = self.release()
        self.assert_retried(first)

    def closer_runs(self, *outcomes):
        """recheck_closure() answering each run in turn; an outcome starting `NONE:` is a run with no verdict line."""
        left = list(outcomes)

        def run(repo, number, **_):
            out = left.pop(0)
            closure._WATCHED.get().cause = no_verdict.NO_VERDICT_LINE if out.startswith("NONE:") else None
            return out

        return patch("consumer.closure.recheck_closure", side_effect=run)

    def test_first_run_without_a_verdict_and_a_retry_that_judged(self):
        for retry in ("NOT_CLOSE: 1 gap(s), re-queued as ready, left open", "CLOSE: closed"):
            with self.subTest(retry=retry):
                self.setUp()
                self.escalate_stall()
                with self.closer_runs("NONE: left open", retry) as closer:
                    first = self.release()
                    self.assertEqual(closer.call_count, 2, first)
                    self.assertTrue(first.startswith("released to the epic closer"), first)
                    self.assertFalse(stall.escalated(self.issue.record()))
                    self.assertEqual(self.release(), "not waiting")  # the next check pass: no third closer run
                    self.assertEqual(closer.call_count, 2)

    def test_both_runs_without_a_verdict_wait_on_the_gap_and_judge(self):
        self.escalate_stall()
        with self.closer_runs("NONE: left open", "NONE: left open") as closer, \
                patch("consumer.no_verdict._wait_on_gap", return_value="o/r#9"):
            first = self.release()
        self.assertEqual(closer.call_count, 2, first)
        self.assertIn("waiting on fleet gap", first)
        self.assertTrue(first.startswith("released to the epic closer"), first)

    def test_closer_judged(self):
        gap = "NONE: left open; waiting on fleet gap o/r#9"
        retried = f"NONE: left open; {no_verdict.RETRIED}, "
        for outcome, judged in [
            ("CLOSE: closed", True),
            ("NOT_CLOSE: 1 gap(s), re-queued as ready, left open", True),
            ("NONE: left open", False),
            ("UNVERIFIED: no cause; needs-human, left open", True),
            ("the closer ended without a verdict on these inputs: not run again until one changes", False),
            (gap, True),
            (retried + "CLOSE: closed", True),
            (retried + "NOT_CLOSE: 1 gap(s), re-queued as ready, left open", True),
            (retried + gap, True),
            (retried + "NONE: left open", False),  # the retry never ended in a verdict or a wait
            (epic.CLOSURE_UNRECORDED, False),
        ]:
            with self.subTest(outcome=outcome):
                self.assertIs(epic.closer_judged(outcome), judged)

    def test_unreadable_labels_never_release_to_ready(self):
        self.escalate_stall()
        with patch("consumer.epic_state.current_issue_labels", lambda r, n: None):
            out = self.release()
        self.assertFalse(out.startswith("released"), out)
        self.assertNotIn("ready", self.issue.labels)
        self.assertTrue(stall.escalated(self.issue.record()))


class SupersedeTest(Case):
    def test_other_states_keep_the_marker_and_other_stall_fields_survive(self):
        waiting.update_record(ITEM, stall={"escalated_at": 1.0, "kept": 2})
        transition(ITEM, "waiting")
        self.assertTrue(stall.escalated(self.issue.record()))
        transition(ITEM, "needs-human")
        self.assertEqual(self.issue.record()["stall"], {"kept": 2})
        self.assertEqual(self.issue.record()["targets"], [TARGET])


if __name__ == "__main__":
    unittest.main()
