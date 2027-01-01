"""A failed PR diff read is logged and retried, and a read that keeps failing leaves the PR `waiting` on a timed
re-check: never `needs-human`, never merged unread. Reviewed, green PRs were parked on a transient `gh` failure."""

import contextlib
import io
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from consumer import decide as decide_module
from consumer import poll, waiting
from consumer._testing import no_review_open_module
from consumer.decide import ACTION_WAIT, decide
from consumer.transition import Item

REPO, PR, SHA = "owner/repo", 1077, "abc1234"
ITEM = Item(REPO, PR, "pr")
STDERR = "HTTP 502: Bad Gateway (https://api.github.com/graphql)"


def _proc(rc=0, out="", err=""):
    return MagicMock(returncode=rc, stdout=out, stderr=err)


def setUpModule():
    no_review_open_module()


class DiffUnreadableTest(unittest.TestCase):
    def setUp(self):
        self.state = None  # the PR's state label
        self.states = []  # every state written
        self.record = None
        self.reads = []
        self.results = []  # the diff reads' results, in order; the last repeats

        def run(args, env=None):
            self.assertEqual(args[:3], ["gh", "pr", "diff"])
            self.reads.append(args)
            return self.results.pop(0) if len(self.results) > 1 else self.results[0]

        def write_record(item, cid, targets, reason, **extras):
            self.record = {"targets": targets, "reason": reason, **extras}
            return True

        def transition(item, state, *a, **kw):
            self.state = state
            self.states.append(state)
            return True

        def fail(item, *a, **kw):  # escalate.fail: needs-human
            transition(item, "needs-human")
            return True

        self.merge = self.patched("consumer.decide.merge", return_value=True)
        self.patched("consumer.decide._run", side_effect=run)
        self.patched("consumer.decide.env_for", return_value={})
        self.patched("consumer.decide.current_head_sha", return_value=SHA)
        self.patched("consumer.decide.open_high_severity_codeql_alerts", return_value=[])
        self.patched("consumer.decide.squash_body_with_trailers", return_value=None)
        self.fail_to_human = self.patched("consumer.escalate.fail", side_effect=fail)
        self.patched(
            "consumer.waiting.find_record", side_effect=lambda item: (1, self.record) if self.record else (None, None)
        )
        self.patched("consumer.waiting._write_record", side_effect=write_record)
        self.patched("consumer.waiting._ensure_waiting_label")
        self.patched("consumer.waiting.transition", side_effect=transition)
        self.patched("consumer.transition.transition", side_effect=transition)
        self.patched("consumer.decide.current_labels", side_effect=lambda r, n: {self.state} if self.state else set())
        self.sleep = self.patched("time.sleep")

    def patched(self, target, **kw):
        p = patch(target, **kw)
        mock = p.start()
        self.addCleanup(p.stop)
        return mock

    def decide(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            decision = decide(REPO, PR, "SURVIVES", SHA)
        return decision, out.getvalue()

    def test_a_read_that_fails_once_then_succeeds_merges(self):
        self.results = [_proc(1, err=STDERR), _proc(0, "")]
        decision, out = self.decide()
        self.assertTrue(decision.merged)
        self.merge.assert_called_once()
        self.assertNotIn("needs-human", self.states)
        self.fail_to_human.assert_not_called()
        self.assertEqual(len(self.reads), 2)
        self.sleep.assert_called_once()
        self.assertIn(STDERR, out)

    def test_a_read_that_keeps_failing_waits_and_logs_the_stderr(self):
        self.results = [_proc(1, err=STDERR)]
        decision, out = self.decide()
        self.assertFalse(decision.merged)
        self.assertEqual(decision.action, ACTION_WAIT)
        self.merge.assert_not_called()
        self.fail_to_human.assert_not_called()
        self.assertEqual(self.states, ["waiting"])
        self.assertEqual(len(self.reads), 3)
        self.assertIn(f"exit 1: {STDERR}", out)
        self.assertIn("recheck_at", self.record)

    def test_the_timed_wait_holds_until_due_then_reads_again(self):
        self.results = [_proc(1, err=STDERR)]
        self.decide()
        redispatch = self.patched("consumer.poll.redispatch_pr", return_value="SURVIVES")
        self.assertIn("timed re-check", waiting.recheck_pr(ITEM))
        redispatch.assert_not_called()
        self.assertEqual(self.state, "waiting")
        self.record["recheck_at"] = 1.0  # due
        self.results = [_proc(0, "")]
        waiting.recheck_pr(ITEM)
        redispatch.assert_called_once()
        self.assertIsNone(self.state)

    def test_a_due_wait_whose_diff_still_fails_is_left_untouched(self):
        self.results = [_proc(1, err=STDERR)]
        self.decide()
        redispatch = self.patched("consumer.poll.redispatch_pr")
        self.record["recheck_at"] = 1.0  # due
        before, written = dict(self.record), list(self.states)
        for _ in range(3):
            self.assertIn("still cannot be read", waiting.recheck_pr(ITEM))
        redispatch.assert_not_called()
        self.assertEqual(self.record, before)  # no write: the dashboard ages the wait from its start
        self.assertEqual(self.states, written)

    def test_repeated_failures_are_never_a_persons_to_decide(self):
        self.results = [_proc(1, err=STDERR)]
        for _ in range(waiting.MAX_TIMED_RECHECKS + 2):
            self.decide()
        self.assertEqual(set(self.states), {"waiting"})
        self.fail_to_human.assert_not_called()
        self.merge.assert_not_called()


class PersistentlyUnreadableDiffTest(unittest.TestCase):
    """The whole loop, through poll.dispatch_pr() and the timed re-check: a diff that stays unreadable spends no
    prosecutor run, and one GitHub can never serve goes to a person instead of being retried for ever."""

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.record, self.state = None, None
        self.listed = None  # None: `gh pr diff` fails transiently; else the files list behind a too-large diff

        def run(args, env=None):
            if self.listed is None:
                return _proc(1, err=STDERR)
            return _proc(1, err="HTTP 406: PullRequest.diff too_large") if args[1] == "pr" else _proc(0, self.listed)

        def write_record(item, cid, targets, reason, **extras):
            self.record = {"targets": targets, "reason": reason, **extras}
            return True

        def transition(item, state, *a, **kw):
            self.state = state
            return True

        self.patched("os.environ", new={**os.environ, "FLEET_STATE_DIR": d.name})
        self.patched("consumer.decide._run", side_effect=run)
        self.patched("consumer.decide.env_for", return_value={})
        self.patched("consumer.decide.current_head_sha", return_value=SHA)
        self.patched("consumer.decide.current_labels", side_effect=lambda r, n: {self.state} if self.state else set())
        self.patched("consumer.waiting.find_record",
                     side_effect=lambda item: (1, self.record) if self.record else (None, None))
        self.patched("consumer.waiting._write_record", side_effect=write_record)
        self.patched("consumer.waiting._ensure_waiting_label")
        self.patched("consumer.waiting.transition", side_effect=transition)
        self.patched("consumer.transition.transition", side_effect=transition)
        self.patched("time.sleep")
        self.prosecute = self.patched("consumer.poll.prosecute_pr")
        self.merge = self.patched("consumer.decide.merge")
        self.fail = self.patched("consumer.escalate.fail",
                                 side_effect=lambda item, *a: transition(item, "needs-human"))
        self.rebase = self.patched("consumer.poll.rebase_if_conflicting")
        self.redispatch = self.patched("consumer.poll.redispatch_pr",
                                       side_effect=lambda *a, **k: self.dispatch())
        self.patched("consumer.poll.log")

    def patched(self, target, **kw):
        p = patch(target, **kw)
        mock = p.start()
        self.addCleanup(p.stop)
        return mock

    def dispatch(self):
        return poll._dispatch_pr(REPO, PR, SHA, "agent/1", "t", None, "main")

    def test_due_rechecks_of_an_unreadable_diff_never_run_the_prosecutor(self):
        self.dispatch()
        self.assertEqual(self.state, "waiting")
        for _ in range(15):
            self.record["recheck_at"] = 1.0  # due
            waiting.recheck_pr(ITEM)
        self.prosecute.assert_not_called()
        self.redispatch.assert_not_called()
        self.merge.assert_not_called()
        self.fail.assert_not_called()
        self.assertEqual(self.state, "waiting")
        self.rebase.assert_called_once()

    def test_a_diff_github_can_never_serve_goes_to_needs_human_without_a_prosecution(self):
        capped = "".join(f'{{"filename": "f{i}"}}\n' for i in range(decide_module.FILES_API_CAP))
        for name, listed, why in (("empty list", "", "empty"), ("file cap", capped, "3000-file cap")):
            with self.subTest(name):
                self.listed, self.record, self.state = listed, None, None
                self.fail.reset_mock()
                self.dispatch()
                self.assertEqual(self.state, "needs-human")
                self.assertEqual(self.fail.call_args.args[1:3], ("merge", "DIFF_UNSERVABLE"))
                self.assertIn(why, self.fail.call_args.args[3])
                self.assertIsNone(self.record)
        self.prosecute.assert_not_called()
        self.merge.assert_not_called()

    def test_a_waiting_pr_whose_diff_turns_out_unservable_is_released_to_needs_human(self):
        self.dispatch()
        self.record["recheck_at"] = 1.0  # due
        self.listed = ""
        waiting.recheck_pr(ITEM)
        self.assertEqual(self.state, "needs-human")
        self.prosecute.assert_not_called()


if __name__ == "__main__":
    unittest.main()
