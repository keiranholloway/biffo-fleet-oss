"""Path 4 follow-up: every judgement that is the owner's ends at needs-human with the decider's proposal and files
no gap issue; only a fleet-detected fault is a CAPABILITY; a step the fleet could not do is needs-human with its failure (never a decision).
What the closer, verifier or prosecutor could not verify is not the owner's either: test_verification_outcomes.py."""
import unittest
from pathlib import Path
from unittest.mock import patch

from consumer import run_item
from consumer import implement, issue_state, poll, triage
from consumer.owner_comments import OwnerInput
from consumer.test_decision import PROPOSAL
from consumer.test_implement import FAKE_ENV
from consumer.transition import Item

NEEDS_HUMAN = Item("o/r", 5)


class _Harness(unittest.TestCase):
    def setUp(self):
        self.posted, self.parked = [], []
        self.gap = patch("consumer.escalate.file_capability_gap").start()
        self.wait = patch("consumer.escalate.fail_on_fault").start()
        patch("consumer.decision.run_decider", return_value=PROPOSAL).start()
        patch("consumer.decision.owner_input", return_value=OwnerInput([], ""), create=True).start()
        patch("consumer.decision._post_comment", side_effect=lambda r, n, b: self.posted.append(b) or True).start()
        patch("consumer.escalate._default_branch", return_value="main").start()
        patch("consumer.decision.checkout_pr", return_value=Path("/tmp/w")).start()
        patch("consumer.decision.cleanup").start()
        patch("consumer.decision.transition", side_effect=lambda i, s: self.parked.append((i, s)) or True).start()
        patch("consumer.transition.transition", side_effect=lambda i, s: self.parked.append((i, s)) or True).start()
        patch("consumer.implement.env_for", return_value=FAKE_ENV).start()
        patch("consumer.implement.post_comment_on_issue").start()
        patch("consumer.implement.cleanup").start()
        patch("consumer.implement.owner_input", return_value=OwnerInput([], "")).start()
        patch("consumer.implement.route_to_open_pr", new=lambda *a, **k: None).start()
        patch("consumer.triage.route_to_open_pr", new=lambda *a, **k: None).start()
        patch("consumer.triage.owner_input", return_value=OwnerInput([], "")).start()
        patch("consumer.triage.epic_issue_labels", return_value=set()).start()  # unreadable labels now defer
        patch("consumer.escalate.post_issue_comment").start()
        self.addCleanup(patch.stopall)


class JudgementTest(_Harness):
    def setUp(self):
        super().setUp()
        p = patch("consumer.discard_pr.resolved_discards", return_value=[])  # its read: no resolved decision
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.closure_gaps.fetch_raw_comments", return_value=[])
        p.start()
        self.addCleanup(p.stop)

    def _implementer(self, token, pr=(None, "x")):
        with patch("consumer.implement.checkout_new_branch", return_value=(Path("/tmp/w"), "b")), \
                patch("consumer.implement.run_implement", return_value=(token, "text")), \
                patch("consumer.implement.commit_push_and_open_pr", return_value=pr):
            return implement.implement_issue("o/r", 5, "t", "b", "main")

    def _twice(self, token, pr=(None, "x")):
        """Two runs against one fleet record: the first failure is needs-human, the same one again is silent."""
        rec, comments = {}, []
        with patch("consumer.waiting.find_record", side_effect=lambda item: (1, dict(rec)) if rec else (None, None)), \
                patch("consumer.waiting.update_record", side_effect=lambda item, **ch: rec.update(ch) or True), \
                patch("consumer.escalate._post", side_effect=lambda item, body: comments.append(body) or True):
            self._implementer(token, pr)
            self._implementer(token, pr)
        return comments

    def assert_failed_not_decided(self, comments):
        self.assertEqual([s for _, s in self.parked], [issue_state.STATE_NEEDS_HUMAN] * 2)
        self.assertEqual(self.posted, [])  # no decider proposal
        self.assertEqual(len(comments), 1)
        self.gap.assert_not_called()
        self.wait.assert_not_called()

    def test_could_not_complete_is_needs_human(self):
        self.assert_failed_not_decided(self._twice("COULD_NOT_COMPLETE"))

    def test_pre_push_hook_rejection_is_needs_human_with_the_hook_output(self):
        comments = self._twice("DONE", (None, "git push failed: hook says: verify FAILED at step 3"))
        self.assert_failed_not_decided(comments)
        self.assertIn("hook says: verify FAILED at step 3", comments[0])

    def test_triage_looks_done_leaves_the_judgement_to_the_full_closer(self):
        # The full closer (check_issue_closure) routes its own UNVERIFIED/NOT_CLOSE outcomes; triage hands
        # over its findings and adds no second decision.
        for closer in ("UNVERIFIED: the closer could not verify the outcome; needs-human, left open",
                       "NOT_CLOSE: remaining work filed as o/other#9, waiting on it"):
            self.posted.clear()
            self.parked.clear()
            with self.subTest(closer=closer), \
                    patch("consumer.triage.checkout_pr", return_value=Path("/tmp/w")), patch("consumer.triage.cleanup"), \
                    patch("consumer.triage.run_triage_check", return_value=("LOOKS_DONE", "looks done")), \
                    patch("consumer.triage.check_issue_closure", return_value=closer) as full, \
                    patch("consumer.triage.post_issue_comment"):
                out = triage.check_ready_for_triage("o/r", 5, "t", "b", "main")
                full.assert_called_once_with("o/r", 5, "t", "b", "main", extra_evidence="looks done",
                                             trigger=run_item.LOOKS_DONE)
                self.assertEqual(self.posted, [])
                self.assertEqual(self.parked, [])
                self.assertEqual(out, f"LOOKS_DONE: {closer}")


class ExceptionRouteTest(unittest.TestCase):
    def test_a_raised_exception_is_needs_human_on_the_fault_with_its_detail(self):
        with patch("consumer.escalate.fail_on_fault", return_value=True) as wait, \
                patch("consumer.poll.current_issue_labels", return_value={issue_state.STATE_IN_PROGRESS}), \
                patch("consumer.poll.lease.hold") as hold, \
                patch("consumer.implement.post_comment_on_issue"):
            hold.return_value.__enter__.return_value = True
            with self.assertRaises(OSError):
                with poll._claimed_work("o/r", 5):
                    raise OSError("No space left on device")
        fault = wait.call_args[0][3]
        self.assertEqual(fault.kind, "exception")
        self.assertIn("No space left on device", fault.detail)


if __name__ == "__main__":
    unittest.main()
