"""transition() writing `ready` dispatches that very issue, in the poller's one shared pool."""
import runpy
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from consumer import pool, poll
from consumer.transition import Item, transition


# A write to `ready` reads the labels first (a no-op write dispatches nothing), and the pre-claim
# re-triage reads them and spends the budget: none of that reaches gh or the record in these tests.
_LABEL_PATCHES = [patch("consumer.transition._labels_of", return_value=set()),
                  patch("consumer.poll.current_issue_labels", return_value={"ready"}),
                  patch("consumer.budget.allow", return_value=True)]


def _start_label_patches():
    for p in _LABEL_PATCHES:
        p.start()
        globals().setdefault("_started", []).append(p)


def _stop_label_patches():
    for p in globals().pop("_started", []):
        p.stop()


POLL_PATH = str(Path(poll.__file__))


def setUpModule():
    _start_label_patches()


def tearDownModule():
    _stop_label_patches()


class ReadyHandoffTest(unittest.TestCase):
    def test_script_started_poller_shares_the_pool(self):
        # `python consumer/poll.py`: the code is a module copy distinct from consumer.poll.
        script = runpy.run_path(POLL_PATH, run_name="__main__copy__")
        self.assertIsNot(script["main"], poll.main)
        self.assertIs(script["submit_background"], pool.submit_background)
        dispatcher = MagicMock()
        script["set_dispatcher"](dispatcher)
        try:
            with patch("consumer.transition._write_issue", return_value=True):
                transition(Item("o/r", 42), "ready")
        finally:
            script["set_dispatcher"](None)
        self.assertEqual(dispatcher.submit.call_count, 1)
        guarded = dispatcher.submit.call_args[0][0]
        with patch.object(poll, "_dispatch_one_ready") as task:
            guarded()
        task.assert_called_once_with("o/r", 42, "transition")

    def test_dispatches_with_label_search_returning_nothing(self):
        d = pool.Dispatcher(1)
        with patch("consumer.pool._DISPATCHER", d), \
             patch("consumer.transition._write_issue", return_value=True), \
             patch.object(poll, "_ready_issues_oldest_first", return_value=[]), \
             patch("consumer.escalate._view", return_value={"title": "T", "body": "B"}), \
             patch.object(poll, "_default_branch", return_value="main"), \
             patch.object(poll, "dispatch_issue", return_value="PR opened") as di:
            transition(Item("o/r", 7), "ready")
            d.drain()
        di.assert_called_once()
        self.assertEqual(di.call_args[0][:5], ("o/r", 7, "T", "B", "main"))

    def test_no_pool_means_no_dispatch(self):
        with patch("consumer.pool._DISPATCHER", None), \
             patch("consumer.transition._write_issue", return_value=True), \
             patch.object(poll, "_dispatch_one_ready") as task:
            transition(Item("o/r", 7), "ready")
        task.assert_not_called()


class ClaimNextReadyLogsTest(unittest.TestCase):
    def _run(self, **patches):
        logs = []
        with patch.object(poll, "log", side_effect=logs.append), \
             patch.object(poll, "_ready_issues_oldest_first", return_value=patches["issues"]), \
             patch.object(poll, "repo_at_capacity", return_value=patches.get("cap", False)), \
             patch.object(poll, "_default_branch", return_value="main"), \
             patch("consumer.issue_state.in_progress_count", return_value=3), \
             patch.object(poll, "dispatch_issue", return_value="not claimed"):
            poll.claim_next_ready("o/r", exclude=patches.get("exclude"))
        return logs

    def test_no_ready_issues(self):
        logs = self._run(issues=[])
        self.assertEqual(len(logs), 1)
        self.assertIn("no ready issues", logs[0])

    def test_repo_at_cap(self):
        logs = self._run(issues=[{"number": 1, "title": "t"}], cap=True)
        self.assertEqual(len(logs), 1)
        self.assertIn("cap", logs[0])

    def test_all_already_tried(self):
        logs = self._run(issues=[{"number": 1, "title": "t"}], exclude={1})
        self.assertEqual(len(logs), 1)
        self.assertIn("already tried", logs[0])


class StuckPrReleaseTest(unittest.TestCase):
    def test_release_records_a_wait_on_the_pr_and_asks_nothing(self):
        with patch("consumer.open_pr_dependency.depend_on_open_pr", return_value=True) as dep, \
             patch("consumer.waiting.awaits_merge", return_value=False), \
             patch("consumer.escalate.decide") as ask, \
             patch.object(poll, "submit_background") as bg:
            poll.release_issue("o/r", 9, "builder COULD_NOT_FIX o/r#10", 10)
        dep.assert_called_once_with("o/r", 9, 10, references_issue=True)
        ask.assert_not_called()
        bg.assert_called_once()

    def test_an_issue_already_waiting_on_the_pr_keeps_its_post_merge_wait(self):
        with patch("consumer.open_pr_dependency.depend_on_open_pr") as dep, \
             patch("consumer.waiting.awaits_merge", return_value=True), \
             patch.object(poll, "submit_background") as bg:
            poll.release_issue("o/r", 9, "builder COULD_NOT_FIX o/r#10", 10)
        dep.assert_not_called()
        bg.assert_called_once()


if __name__ == "__main__":
    unittest.main()
