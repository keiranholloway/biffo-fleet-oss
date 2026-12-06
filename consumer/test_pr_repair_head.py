"""A verdict is bound to the head it judged; the builder is briefed with the reason it was sent;
one decider ask per failure; the one-time release of PRs parked by the old behaviour."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from consumer import decide as dec
from consumer import owner_comments, poll, routes
from consumer.decide import Decision

REPO = "o/r"
OLD, NEW = "0048fd5", "bc157e0"


def _fix(text=""):
    return Decision(merged=False, action=dec.ACTION_FIX, reason="BROKEN: fix", text=text)


class HeadBindingTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for target, kw in (
            ("consumer.poll._verdict_path", {"side_effect": lambda r, n: Path(tmp.name) / f"{n}.json"}),
            ("consumer.poll.pr_diff_fingerprint", {"return_value": "fp"}),
            ("consumer.poll.budget.allow", {"return_value": True}),
            ("consumer.poll._enter_working", {}),
            ("consumer.poll.rebase_if_conflicting", {}),
        ):
            p = patch(target, **kw)
            p.start()
            self.addCleanup(p.stop)
        self.head = [OLD]

    def _run(self, sha, prosecute, decide_mock, fix):
        with patch("consumer.decide.current_head_sha", side_effect=lambda *a: self.head[-1] if len(self.head) == 1 else self.head.pop(0)), \
                patch("consumer.poll.prosecute_pr", side_effect=prosecute), \
                patch("consumer.poll.decide", decide_mock), \
                patch("consumer.poll.fix_broken_pr", fix):
            return poll._dispatch_pr(REPO, 7, sha, "agent/1", "t", "b", "main")

    def test_an_event_for_a_superseded_head_is_not_judged(self):
        self.head = [NEW]
        with patch("consumer.poll.save_verdict") as save:
            from unittest.mock import MagicMock
            pros, decide_mock, fix = MagicMock(), MagicMock(), MagicMock()
            self.assertIsNone(self._run(OLD, pros, decide_mock, fix))
        pros.assert_not_called()
        decide_mock.assert_not_called()
        save.assert_not_called()
        fix.assert_not_called()

    def test_a_head_that_moves_during_prosecution_discards_the_verdict(self):
        from unittest.mock import MagicMock
        self.head = [OLD, NEW]  # read at start, then again after the prosecutor
        calls = []

        def pros(*a, **k):
            calls.append(a[2])
            k["result"]["full_text"] = "findings"
            return "BROKEN"
        decide_mock, fix = MagicMock(return_value=_fix()), MagicMock(return_value="FIXED")
        self.assertIsNone(self._run(OLD, pros, decide_mock, fix))
        decide_mock.assert_not_called()
        fix.assert_not_called()
        self.assertIsNone(poll.cached_verdict(REPO, 7, "fp"))
        # the next event, for the new head, is prosecuted rather than reused
        self.head = [NEW]
        self._run(NEW, pros, decide_mock, fix)
        self.assertEqual(calls, [OLD, NEW])

    def test_pr_sequence_prosecutes_the_second_head_once_and_runs_no_builder_on_the_first(self):
        from unittest.mock import MagicMock
        calls = []

        def pros(*a, **k):
            calls.append(a[2])
            k["result"]["full_text"] = "tests fail"
            return "SURVIVES" if a[2] == NEW else "BROKEN"
        decide_mock = MagicMock(return_value=Decision(merged=False, action=None, reason="waiting"))
        fix = MagicMock()
        self.head = [NEW]  # the builder already pushed: the replayed OLD event arrives late
        self._run(OLD, pros, decide_mock, fix)
        self._run(NEW, pros, decide_mock, fix)
        self.assertEqual(calls, [NEW])
        fix.assert_not_called()

    def test_the_builder_is_briefed_with_the_prosecutors_reasoning(self):
        from unittest.mock import MagicMock

        def pros(*a, **k):
            k["result"]["full_text"] = "the prosecutor's reasoning"
            return "BROKEN"
        fix = MagicMock(return_value="FIXED")
        self._run(OLD, pros, MagicMock(return_value=_fix()), fix)
        self.assertEqual(fix.call_args.args[4], "the prosecutor's reasoning")

    def test_the_builder_is_briefed_with_the_text_decide_posted(self):
        from unittest.mock import MagicMock
        fix = MagicMock(return_value="FIXED")
        self._run(OLD, lambda *a, **k: "SURVIVES", MagicMock(return_value=_fix("required check ci failed")), fix)
        self.assertEqual(fix.call_args.args[4], "required check ci failed")

    def test_the_builder_brief_carries_the_failed_ci(self):
        # The brief named the failed checks, never the test that failed.
        from unittest.mock import MagicMock
        fix = MagicMock(return_value="FIXED")
        with patch("consumer.decide.ci_failure_brief", return_value="\n\n## Failed CI on this head"):
            self._run(OLD, lambda *a, **k: "SURVIVES", MagicMock(return_value=_fix("required check ci failed")), fix)
        self.assertEqual(fix.call_args.args[4], "required check ci failed\n\n## Failed CI on this head")


class OneAskTest(unittest.TestCase):
    def test_could_not_fix_on_a_pr_with_an_issue_makes_the_issue_wait_not_ask(self):
        pr = {"body": "Refs #3", "headRefName": "fleet/issue-3"}
        with patch("consumer.poll.fetch_pr", return_value=pr), \
                patch("consumer.open_pr_dependency.depend_on_open_pr", return_value=True) as dep, \
                patch("consumer.waiting.awaits_merge", return_value=False), \
                patch("consumer.escalate.decide") as ask, \
                patch("consumer.poll.submit_background"):
            routes.finish_route("builder", "COULD_NOT_FIX", REPO, 10)
        dep.assert_called_once_with(REPO, 3, 10, references_issue=True)
        ask.assert_not_called()


class OwnerInputTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.owner_comments.fetch_raw_comments", return_value=[])
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.waiting.find_record", return_value=(None, None))
        p.start()
        self.addCleanup(p.stop)

    def test_an_answer_on_the_issue_reaches_the_prs_brief(self):
        answer = {"author": {"login": "owner"}, "createdAt": "2031-10-05T10:51:34Z", "body": "ship option B"}

        def fetch(repo, n, **_):
            return [answer] if n == 3 else []
        with patch("consumer.owner_comments._issue_of_pr", return_value=3), \
                patch("consumer.owner_comments.fetch_owner_comments", side_effect=fetch):
            from consumer.transition import Item
            text = owner_comments.owner_input(Item(REPO, 10, "pr")).section()
        self.assertIn("ship option B", text)


class SelfDeployDrainTest(unittest.TestCase):
    def test_a_self_deploy_waits_for_a_release_that_is_prosecuting(self):
        import threading
        from consumer.pool import Dispatcher
        d = Dispatcher(1)
        go, decided = threading.Event(), threading.Event()

        def release():
            go.wait(5)
            decided.set()
        thread = threading.Thread(target=release, daemon=True)
        d.startup_threads = [thread]
        thread.start()
        waiter = threading.Thread(target=poll._wait_idle, args=(d,))
        waiter.start()
        waiter.join(0.3)
        self.assertTrue(waiter.is_alive())  # the drain is still waiting
        go.set()
        waiter.join(5)
        self.assertFalse(waiter.is_alive())
        self.assertTrue(decided.is_set())


if __name__ == "__main__":
    unittest.main()
