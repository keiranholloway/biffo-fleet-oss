import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from consumer import lease, poll
from consumer.issue_state import STATE_IN_PROGRESS

REPO = "o/r"
HOLDER = (
    "import sys, time\n"
    "from consumer import lease\n"
    "with lease.hold(lease.issue_lease('o/r', 5)) as held:\n"
    "    print('held' if held else 'not-held', flush=True)\n"
    "    time.sleep(60)\n"
)


class LeaseTestBase(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        p = patch.dict(os.environ, {"FLEET_STATE_DIR": d.name})
        p.start()
        self.addCleanup(p.stop)

    def spawn_holder(self):
        proc = subprocess.Popen([sys.executable, "-c", HOLDER], stdout=subprocess.PIPE, text=True,
                                cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        self.assertEqual(proc.stdout.readline().strip(), "held")
        return proc


class HoldTest(LeaseTestBase):
    def test_second_holder_is_refused_until_release(self):
        with lease.hold("x") as first:
            with lease.hold("x") as second:
                self.assertEqual((first, second), (True, False))
        with lease.hold("x") as again:
            self.assertTrue(again)


class ClaimedWorkErrorTest(LeaseTestBase):
    def setUp(self):
        super().setUp()
        p = patch("consumer.closure_gaps.fetch_raw_comments", return_value=[])
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.waiting.find_record", return_value=(None, None))  # a readable item with no record
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.waiting.update_record", return_value=True)  # ... whose record can be written
        p.start()
        self.addCleanup(p.stop)

    def test_raise_is_needs_human_with_one_comment_and_frees_the_lease(self):
        comments = []
        with patch.object(poll, "claim_ready_issue", return_value=True), \
             patch("consumer.live_done_when.needs_live_retriage", return_value=False), \
             patch.object(poll, "implement_issue", side_effect=RuntimeError("Disk quota exceeded\nmore")), \
             patch.object(poll, "current_issue_labels", return_value={STATE_IN_PROGRESS}), \
             patch("consumer.transition.transition") as transition, \
             patch("consumer.implement.post_comment_on_issue", side_effect=lambda r, n, b: comments.append(b)), \
             patch.object(poll, "log"):
            with self.assertRaisesRegex(RuntimeError, "Disk quota"):
                poll.dispatch_issue(REPO, 5, "t", "Fix the thing.", "main", handoff=False)
        item, state = transition.call_args.args
        self.assertEqual((item.repo, item.number, state), (REPO, 5, "needs-human"))
        self.assertEqual(comments, [])  # fail_on_fault() posts the one comment
        with lease.hold(lease.issue_lease(REPO, 5)) as held:
            self.assertTrue(held)


class RecoveryTest(LeaseTestBase):
    def recover(self):
        with patch.object(poll, "load_enabled_repos", return_value=frozenset({REPO})), \
             patch.object(poll, "env_for", return_value={}), \
             patch.object(poll, "in_progress_issue_numbers", return_value={5}), \
             patch.object(poll, "current_issue_labels", return_value={STATE_IN_PROGRESS}), \
             patch("consumer.transition.transition", return_value=True) as transition, \
             patch.object(poll, "log"):
            poll.recover_leaked_claims()
        return transition

    def test_killed_holder_is_released_to_ready(self):
        proc = self.spawn_holder()
        proc.kill()
        proc.wait()
        transition = self.recover()
        item, state = transition.call_args.args
        self.assertEqual((item.repo, item.number, state), (REPO, 5, "ready"))

    def test_live_holder_is_left_alone(self):
        self.spawn_holder()
        transition = self.recover()
        transition.assert_not_called()


if __name__ == "__main__":
    unittest.main()
