import signal
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from consumer import implement, poll, self_deploy


# guards: a SIGTERM handler that prints re-enters stdout (PR #937 CI, Python 3.11-3.14)
class RestartDuringPushTests(unittest.TestCase):
    def test_killed_push_is_reported_as_interrupted(self):
        killed = CompletedProcess([], -15, "", "")
        ok = CompletedProcess([], 0, "1", "")
        with patch.object(implement, "_run", side_effect=[ok, CompletedProcess([], 0, '', ''), CompletedProcess([], 0, '3', ''), CompletedProcess([], 1, '', ''), killed]), \
             patch.object(implement, "push_env", return_value=({}, None)), \
             patch.object(implement, "env_for", return_value={}):
            url, reason = implement.commit_push_and_open_pr(
                Path("/tmp"), "b", "o/r", 1, "t", "main", "body")
        self.assertIsNone(url)
        self.assertTrue(reason.startswith(f"git push {implement.INTERRUPTED_PREFIX}"))

    def test_interruption_requeues_ready_with_comment(self):
        with patch("consumer.issue_state.current_issue_labels", return_value=["fleet-in-progress"]), \
             patch.object(implement, "post_comment_on_issue") as comment, \
             patch("consumer.transition.transition") as tr:
            out = implement.requeue_interrupted("o/r", 5, "the push")
        self.assertIn("re-queued as ready", out)
        self.assertIn("interrupted", comment.call_args[0][2])
        self.assertEqual(tr.call_args[0][1], "ready")

    def test_a_failed_ready_write_says_nothing_was_requeued(self):
        with patch("consumer.issue_state.current_issue_labels", return_value=["fleet-in-progress"]), \
             patch.object(implement, "post_comment_on_issue") as comment, \
             patch("consumer.transition.transition", return_value=False):
            out = implement.requeue_interrupted("o/r", 5, "the push")
        comment.assert_not_called()
        self.assertIn("not re-queued", out)

    def test_sigterm_handler_requests_drain(self):
        self_deploy._stop.clear()
        self.addCleanup(self_deploy._stop.clear)
        old = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGTERM, old)
        self.addCleanup(setattr, poll, "_signal_unreported", None)
        with patch.object(poll, "log") as log:
            poll._install_drain_signal_handlers()
            signal.raise_signal(signal.SIGTERM)
            self.assertTrue(self_deploy.restart_requested())
            # The handler itself writes nothing: a print there can re-enter a print the main thread is part-way
            # through and raise "reentrant call inside <_io.BufferedWriter>" (PR #937's container job).
            log.assert_not_called()
            poll._report_signal()
            poll._report_signal()
        log.assert_called_once()
        self.assertIn("signal 15 received", log.call_args[0][0])


if __name__ == "__main__":
    unittest.main()
