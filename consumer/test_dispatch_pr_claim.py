import tempfile
import threading
import unittest
from unittest.mock import patch

from consumer import poll


class DispatchPrClaimTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        p = patch.dict("os.environ", {"FLEET_STATE_DIR": d.name})
        p.start()
        self.addCleanup(p.stop)

    def _run_two(self, pr_a, pr_b):
        entered = threading.Barrier(2, timeout=5) if pr_a != pr_b else None
        release = threading.Event()
        started = threading.Event()
        calls = []

        def fake(repo, pr, *a):
            calls.append(pr)
            started.set()
            if entered:
                entered.wait()
            else:
                release.wait(5)
            return "OK"

        results = {}
        logs = []
        with patch.object(poll, "_dispatch_pr", side_effect=fake), patch.object(poll, "log", logs.append):
            def call(key, pr):
                results[key] = poll.dispatch_pr("o/r", pr, "sha", "h", "t", None, "main")

            t1 = threading.Thread(target=call, args=("a", pr_a))
            t1.start()
            self.assertTrue(started.wait(5))
            t2 = threading.Thread(target=call, args=("b", pr_b))
            t2.start()
            if not entered:
                t2.join(5)  # second must no-op while first still holds the claim
                release.set()
            t1.join(5)
            t2.join(5)
        return results, calls, logs

    def test_same_pr_second_call_noops(self):
        results, calls, logs = self._run_two(1, 1)
        self.assertEqual(results, {"a": "OK", "b": None})
        self.assertEqual(calls, [1])
        self.assertTrue(any("already being processed" in m for m in logs))

    def _hold_and_deliver(self, second_sha):
        """Holder runs at sha 'old'; a second delivery at second_sha arrives mid-run."""
        calls = []

        def fake(repo, pr, sha, *a):
            calls.append(sha)
            if len(calls) == 1:
                self.assertIsNone(poll.dispatch_pr("o/r", pr, second_sha, "h", "t", None, "main"))
            return "OK"

        with patch.object(poll, "_dispatch_pr", side_effect=fake), patch.object(poll, "log", lambda m: None):
            poll.dispatch_pr("o/r", 1, "old", "h", "t", None, "main")
        return calls

    def test_synchronize_for_new_head_during_lease_is_replayed_once(self):
        self.assertEqual(self._hold_and_deliver("new"), ["old", "new"])

    def test_duplicate_event_for_same_head_during_lease_dispatches_nothing_extra(self):
        self.assertEqual(self._hold_and_deliver("old"), ["old"])

    def test_different_prs_both_proceed(self):
        results, calls, logs = self._run_two(1, 2)
        self.assertEqual(results, {"a": "OK", "b": "OK"})
        self.assertEqual(sorted(calls), [1, 2])

    def test_released_on_error(self):
        with patch.object(poll, "_dispatch_pr", side_effect=RuntimeError("x")):
            with self.assertRaises(RuntimeError):
                poll.dispatch_pr("o/r", 1, "s", "h", "t", None, "m")
        with patch.object(poll, "_dispatch_pr", return_value="OK"):
            self.assertEqual(poll.dispatch_pr("o/r", 1, "s", "h", "t", None, "m"), "OK")


if __name__ == "__main__":
    unittest.main()


class OwnerDecisionClaimTest(unittest.TestCase):
    """Fixture: the owner dropped the push path in a comment and asked for an addition."""

    COMMENTS = [{
        "author": {"login": "example-owner"}, "authorAssociation": "OWNER",
        "createdAt": "2031-10-01T05:15:00Z", "url": "https://github.com/o/r/issues/4#issuecomment-1",
        "body": "Drop the push path and add widget to catalog.json.",
    }]

    def test_prosecutor_brief_includes_owner_comments_and_contradiction_rule(self):
        from unittest.mock import patch
        from pathlib import Path
        from consumer import dispatch
        from consumer.owner_comments import OwnerInput
        with patch("consumer.dispatch.owner_input", return_value=OwnerInput(self.COMMENTS, "")):
            text = dispatch.pr_owner_input_section("o/r", 9)
        brief = dispatch.build_brief("t", Path("/x"), "", "Set REGISTRY_PUBLISH_TOKEN", "o/r", text)
        self.assertIn("Owner decisions / corrections (newest last)", brief)
        self.assertIn("Drop the push path", brief)
        self.assertIn("BROKEN", text)

    def test_no_owner_comments_leaves_brief_unchanged(self):
        from unittest.mock import patch
        from consumer import dispatch
        from consumer.owner_comments import OwnerInput
        with patch("consumer.dispatch.owner_input", return_value=OwnerInput([], "")):
            self.assertEqual(dispatch.pr_owner_input_section("o/r", 9), "")

    def test_pr_title_and_body_state_decided_scope(self):
        from consumer.implement import build_pr_title_and_body
        title, body = build_pr_title_and_body(
            4, "Set REGISTRY_PUBLISH_TOKEN", "stale token text", "", self.COMMENTS, "add widget to catalog.json"
        )
        self.assertEqual(title, "feat: add widget to catalog.json")
        self.assertIn("Decided scope (from owner comment https://github.com/o/r/issues/4#issuecomment-1)", body)
        self.assertIn("> Drop the push path", body)
        self.assertNotIn("REGISTRY_PUBLISH_TOKEN", title)

    def test_pr_title_and_body_without_owner_comments_copies_issue(self):
        from consumer.implement import build_pr_title_and_body
        title, body = build_pr_title_and_body(4, "T", "B")
        self.assertEqual(title, "feat: T")
        self.assertIn("B", body)
        self.assertNotIn("Decided scope", body)
