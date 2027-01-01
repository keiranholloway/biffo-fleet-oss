"""A failed merge on a CLEAN, passing SURVIVES PR is retried once, never left stateless."""
import unittest
from unittest.mock import patch

from consumer import waiting
from consumer._testing import no_review_open_module
from consumer.decide import ACTION_WAIT, CLEAN_MERGE_FAILED, decide

REPO, PR, SHA = "owner/repo", 422, "abc1234"


def setUpModule():
    no_review_open_module()


class MergeRetryTest(unittest.TestCase):
    def setUp(self):
        self.state = "none"  # the PR's recorded state
        self.record = None
        self.merges = []
        self.holds = []
        self.merge_results = []

        def find_record(item):
            return (1, self.record) if self.record else (None, None)

        def write_record(item, cid, targets, reason, **extras):
            self.record = {"targets": targets, "reason": reason, **extras}
            return True

        def transition(item, state):
            self.state = state or "none"
            return True

        def merge(repo, pr, head, **kw):
            self.merges.append(1)
            return self.merge_results.pop(0)

        def redispatch(repo, number, context, force_prosecute=False):
            self.state = "none"  # _release_pr cleared it before re-dispatching
            decide(repo, number, "SURVIVES", SHA)
            return "ok"

        def hold(item, agent, outcome, cause, detail="", **kw):  # escalate.fail: needs-human
            self.holds.append((cause, agent, outcome))
            self.state = "stalled"
            return True

        self.patches = [
            patch("consumer.decide.pr_diff", return_value=""),
            patch("consumer.decide.current_head_sha", return_value=SHA),
            patch("consumer.decide.open_high_severity_codeql_alerts", return_value=None),
            patch("consumer.decide.squash_body_with_trailers", return_value=None),
            patch("consumer.decide.merge", side_effect=merge),
            patch("consumer.decide.merge_block_reason",
                  return_value=(ACTION_WAIT, CLEAN_MERGE_FAILED)),
            patch("consumer.escalate.fail", side_effect=hold),
            patch("consumer.decide.current_labels", side_effect=lambda r, n: ["waiting"] if self.state == "waiting" else []),
            patch("consumer.waiting.find_record", side_effect=find_record),
            patch("consumer.waiting._write_record", side_effect=write_record),
            patch("consumer.waiting._ensure_waiting_label"),
            patch("consumer.waiting.transition", side_effect=transition),
            patch("consumer.poll.redispatch_pr", side_effect=redispatch),
            patch("consumer.waiting.MERGE_RETRY_DELAY_SECONDS", 0),
            patch("time.sleep"),
            patch("consumer.transition.transition"),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def test_fails_once_then_merges(self):
        self.merge_results = [False, True]
        d = decide(REPO, PR, "SURVIVES", SHA)
        # inline pool: the retry already ran and merged
        self.assertEqual(len(self.merges), 2)
        self.assertEqual(self.holds, [])
        self.assertIsNotNone(self.record)
        self.assertEqual(d.action, ACTION_WAIT)

    def test_first_failure_is_recorded_waiting_on_check_suite(self):
        self.merge_results = [False]
        with patch("consumer.pool.submit_background") as bg:
            decide(REPO, PR, "SURVIVES", SHA)
        self.assertEqual(self.state, "waiting")
        self.assertEqual(self.record["events"], [("check_suite", SHA)])
        bg.assert_called_once_with(waiting.release_merge_retry, REPO, PR)

    def test_fails_twice_stalls_with_error(self):
        self.merge_results = [False, False]
        decide(REPO, PR, "SURVIVES", SHA)
        self.assertEqual(len(self.merges), 2)
        self.assertEqual(self.state, "stalled")
        self.assertEqual(len(self.holds), 1)
        self.assertIn("mergeStateStatus=CLEAN", self.holds[0][0])
        self.assertEqual(self.holds[0][1:], ("merge", "MERGE_FAILED"))


if __name__ == "__main__":
    unittest.main()
