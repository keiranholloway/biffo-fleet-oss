"""A re-check of an unchanged PR diff reuses the last verdict instead of running a new
prosecutor session (many prosecutions in a short time)."""
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from consumer import loop_breaker, poll

REPO = "owner/repo"
PR = 7
DIFF = "diff --git a/x.py b/x.py\nindex 1111111..2222222 100644\n--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+b\n"


class VerdictReuseTest(unittest.TestCase):
    def setUp(self):
        loop_breaker.reset()  # its dispatch counts are per process, and every test dispatches the same head
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        for p in (
            patch.dict("os.environ", {"FLEET_STATE_DIR": d.name}),
            patch.object(poll, "decide", return_value=MagicMock(label=None, merged=False, reason="r")),
            patch.object(poll, "rebase_if_conflicting"),
            patch.object(poll, "log"),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.diff = DIFF
        p = patch.object(poll, "pr_diff", side_effect=lambda *_: self.diff)
        p.start()
        self.addCleanup(p.stop)
        self.prosecute = patch.object(poll, "prosecute_pr", side_effect=self._fake_prosecute)
        self.mock_prosecute = self.prosecute.start()
        self.addCleanup(self.prosecute.stop)
        self.token = "SURVIVES"

    def _fake_prosecute(self, *_a, result=None, **_k):
        if result is not None:
            result["full_text"] = f"VERDICT: {self.token}"
        return self.token

    def _dispatch(self, head, force=False):
        return poll.dispatch_pr(REPO, PR, head, "agent/1", "t", None, "main", force_prosecute=force)

    def test_same_diff_reuses_the_verdict_without_a_new_prosecution(self):
        self.assertEqual(self._dispatch("aaa"), "SURVIVES")
        self.assertEqual(self._dispatch("aaa"), "SURVIVES")
        self.assertEqual(self.mock_prosecute.call_count, 1)
        self.assertEqual(poll.decide.call_count, 2)
        self.assertEqual(poll.decide.call_args[0][2], "SURVIVES")

    def test_base_merge_that_leaves_the_diff_unchanged_is_not_reprosecuted(self):
        self._dispatch("aaa")
        self.diff = DIFF.replace("index 1111111..2222222", "index 3333333..2222222")
        self._dispatch("bbb")  # new head: a merge of the base branch
        self.assertEqual(self.mock_prosecute.call_count, 1)

    def test_changed_diff_is_prosecuted_again(self):
        self._dispatch("aaa")
        self.diff = DIFF.replace("+b", "+c")
        self.token = "BROKEN"
        self.assertEqual(self._dispatch("bbb"), "BROKEN")
        self.assertEqual(self.mock_prosecute.call_count, 2)

    def test_owner_comment_forces_a_fresh_prosecution(self):
        self._dispatch("aaa")
        self._dispatch("aaa", force=True)
        self.assertEqual(self.mock_prosecute.call_count, 2)

    def test_unreadable_diff_waits_without_prosecuting(self):
        self.diff = None
        with patch("consumer.waiting.wait_for_diff_retry", return_value=True) as waited:
            self.assertIsNone(self._dispatch("aaa"))
        waited.assert_called_once()
        self.mock_prosecute.assert_not_called()
        poll.decide.assert_not_called()

    def test_the_stored_verdict_is_reused_once_the_diff_reads_again(self):
        self._dispatch("aaa")
        self.diff = None
        with patch("consumer.waiting.wait_for_diff_retry", return_value=True):
            self._dispatch("aaa")
        self.diff = DIFF
        self.assertEqual(self._dispatch("aaa"), "SURVIVES")
        self.assertEqual(self.mock_prosecute.call_count, 1)

    def test_a_forced_run_on_an_unreadable_diff_is_still_prosecuted_afresh_later(self):
        self._dispatch("aaa")
        self.diff = None
        with patch("consumer.waiting.wait_for_diff_retry", return_value=True):
            self._dispatch("aaa", force=True)
        self.diff = DIFF
        self._dispatch("aaa")
        self.assertEqual(self.mock_prosecute.call_count, 2)

    def test_no_progress_verdict_is_not_reused(self):
        self.token = None
        self._dispatch("aaa")
        self._dispatch("aaa")
        self.assertEqual(self.mock_prosecute.call_count, 2)

    def test_unverified_verdict_is_never_reused(self):
        # UNVERIFIED while CI was queued; a base merge left the diff unchanged,
        # the verdict was reused and the PR re-parked though CI had since finished. New evidence needs a new look.
        self.token = "UNVERIFIED"
        self._dispatch("aaa")
        self.diff = DIFF.replace("index 1111111..2222222", "index 3333333..2222222")
        self.token = "BROKEN"
        self.assertEqual(self._dispatch("bbb"), "BROKEN")  # same diff at a new head: prosecuted again
        self.assertEqual(self.mock_prosecute.call_count, 2)
        self._dispatch("bbb")  # a BROKEN verdict on the unchanged diff is still reused
        self.assertEqual(self.mock_prosecute.call_count, 2)


class OwnerCommentForcesTest(unittest.TestCase):
    def test_owner_comment_on_held_pr_dispatches_with_force(self):
        import inspect
        src = inspect.getsource(poll.owner_reply)
        self.assertIn("force_prosecute=True", src)


if __name__ == "__main__":
    unittest.main()
