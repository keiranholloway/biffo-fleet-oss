"""A fleet CAPABILITY gap issue is never triaged, planned or implemented: the owner decides it."""
import unittest
from unittest.mock import patch

from consumer import no_verdict, poll, retry, triage
from consumer.capability_gap import FLEET_REPO

GAP_TITLES = {"retry.GAP_TITLE": retry.GAP_TITLE, "retry.FAULT_GAP_TITLE": retry.FAULT_GAP_TITLE,
              "no_verdict.GAP_TITLE": no_verdict.GAP_TITLE}


class CapabilityGapNotImplementedTest(unittest.TestCase):
    def _dispatch(self, repo, title):
        with patch("consumer.poll.claim_ready_issue", return_value=False) as claim, \
                patch("consumer.poll.implement_issue") as impl, \
                patch("consumer.poll.current_issue_labels") as labels, \
                patch("consumer.poll.retry.holds_wait", return_value=False), \
                patch("consumer.closure_gaps.fetch_requeued_gaps", return_value=[]), \
                patch("builtins.print") as printed:
            out = poll.dispatch_issue(repo, 7, title, "A body.\n\n### Done when\n- [ ] code", "main")
        return out, claim, impl, labels, [str(c.args[0]) for c in printed.call_args_list if c.args]

    def test_a_gap_issue_is_not_claimed_and_nothing_is_written(self):
        for name, title in GAP_TITLES.items():
            with self.subTest(name):
                out, claim, impl, labels, lines = self._dispatch(FLEET_REPO, title)
                self.assertTrue(out.startswith("SKIPPED"), out)
                claim.assert_not_called()
                impl.assert_not_called()
                labels.assert_not_called()
                self.assertEqual(sum(f"{FLEET_REPO}#7" in l and "SKIPPED" in l for l in lines), 1, lines)

    def test_a_gap_issue_is_not_triaged_or_planned(self):
        for name, title in GAP_TITLES.items():
            with self.subTest(name), patch("consumer.triage._check_ready_for_triage") as inner:
                out = triage.check_ready_for_triage(FLEET_REPO, 7, title, "body", "main")
                self.assertTrue(out.startswith("SKIPPED"), out)
                inner.assert_not_called()

    def test_an_ordinary_issue_still_is(self):
        out, claim, impl, labels, lines = self._dispatch(FLEET_REPO, "Fix the thing")
        self.assertEqual(out, "not claimed")  # reached the claim, which the fake declines
        claim.assert_called_once()

    def test_an_ordinary_issue_is_still_triaged(self):
        with patch("consumer.triage._check_ready_for_triage", return_value="NOT_READY: x") as inner:
            self.assertEqual(triage.check_ready_for_triage(FLEET_REPO, 7, "Fix the thing", "body", "main"),
                             "NOT_READY: x")
        inner.assert_called_once()


if __name__ == "__main__":
    unittest.main()
