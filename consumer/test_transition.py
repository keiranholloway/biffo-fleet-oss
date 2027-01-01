import os
import unittest
import unittest.mock
from unittest.mock import MagicMock, patch

from consumer._testing import LabelRecorder, labels_written
from consumer.issue_state import ALL_ISSUE_STATE_LABELS, STATE_IN_PROGRESS
from consumer.routes import CLOSED
from consumer.transition import Item, transition


def setUpModule():
    # These tests are about which labels a write adds and removes; the `waiting` record guard has its own tests.
    patcher = patch("consumer.transition._has_condition", return_value=True)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)

R = "o/r"
REPO, PR = R, 7


class TransitionTest(unittest.TestCase):
    def test_issue_state_replaces_every_other_state_label(self):
        for state in ALL_ISSUE_STATE_LABELS:
            for start in ({"ready"}, {"needs-human", "epic"}, set()):
                w = labels_written(lambda: transition(Item(R, 1), state), {(R, 1): start})
                stale = tuple(sorted((start & ALL_ISSUE_STATE_LABELS) - {state}))
                self.assertEqual(w, [("issue", R, 1, (state,), stale)])

    def test_closing_an_issue_clears_its_state_labels(self):
        with LabelRecorder({(R, 1): {"needs-human", "epic", "closed-by-fleet"}}) as rec:
            self.assertTrue(transition(Item(R, 1), CLOSED))
        self.assertEqual(rec.labels[(R, 1)], {"epic", "closed-by-fleet"})
        self.assertIn(["gh", "issue", "close", "1", "--repo", R], rec.other_calls)
        self.assertEqual(rec.writes, [("issue", R, 1, (), ("needs-human",))])

    def test_closing_an_issue_without_state_labels_writes_nothing_more(self):
        self.assertEqual(labels_written(lambda: transition(Item(R, 1), CLOSED), {(R, 1): {"epic"}}), [])

    def test_failed_close_leaves_labels_alone(self):
        with LabelRecorder({(R, 1): {"needs-human"}}) as rec, \
                unittest.mock.patch("consumer.issue_state.current_issue_labels") as read, \
                unittest.mock.patch("consumer.issue_state._run", return_value=unittest.mock.Mock(returncode=1)):
            self.assertFalse(transition(Item(R, 1), CLOSED))
        read.assert_not_called()
        self.assertEqual(rec.writes, [])

    def test_pr_writes_its_state_removes_the_other_and_keeps_one(self):
        for state in ("waiting", "needs-human"):
            other = ({"waiting", "needs-human"} - {state}).pop()
            seed = {(R, 2): {other, "unrelated"}}
            (entity, repo, num, added, removed), = labels_written(lambda: transition(Item(R, 2, "pr"), state), seed)
            self.assertEqual((entity, repo, num, added, removed), ("pr", R, 2, (state,), (other,)))
            with LabelRecorder(seed) as rec:
                self.assertTrue(transition(Item(R, 2, "pr"), state))
            self.assertEqual(rec.labels[(R, 2)] & {"waiting", "needs-human"}, {state})
            self.assertIn("unrelated", rec.labels[(R, 2)])

    def test_pr_refuses_a_retired_hold_label(self):
        for state in ("blocked", "checks-failed", "blocked-checks", "no-progress", "ready"):
            with self.assertRaises(ValueError):
                transition(Item(R, 2, "pr"), state)

    def test_epic_keeps_one_state_label_and_the_epic_flag(self):
        for state in ALL_ISSUE_STATE_LABELS:
            seed = {(R, 3): {"epic", "needs-human", "waiting"}}
            with LabelRecorder(seed) as rec:
                self.assertTrue(transition(Item(R, 3, "epic"), state))
            self.assertEqual(rec.labels[(R, 3)] & ALL_ISSUE_STATE_LABELS, {state})
            self.assertIn("epic", rec.labels[(R, 3)])

    def test_epic_needs_human_and_waiting_never_coexist(self):
        with LabelRecorder({(R, 3): {"epic", "needs-human"}}) as rec:
            transition(Item(R, 3, "epic"), "waiting")
        self.assertEqual(rec.labels[(R, 3)], {"epic", "waiting"})
        self.assertEqual(rec.writes, [("issue", R, 3, ("waiting",), ("needs-human",))])

    def test_epic_accepted_clears_every_state_label(self):
        with LabelRecorder({(R, 3): {"epic", "needs-human"}}) as rec:
            self.assertTrue(transition(Item(R, 3, "epic"), None))
        self.assertEqual(rec.labels[(R, 3)], {"epic"})

    def test_issue_write_shape(self):
        w = labels_written(lambda: transition(Item(R, 1), STATE_IN_PROGRESS), {(R, 1): {"ready"}})
        self.assertEqual(w, [("issue", R, 1, (STATE_IN_PROGRESS,), ("ready",))])

    def test_unknown_state_or_kind_writes_nothing(self):
        with LabelRecorder() as rec:
            with self.assertRaises(ValueError):
                transition(Item(R, 1), "epic-active")  # a retired phase label, not an issue state
            with self.assertRaises(ValueError):
                transition(Item(R, 2, "pr"), "ready")
            with self.assertRaises(ValueError):
                transition(Item(R, 3, "bogus"), "ready")
            with self.assertRaises(ValueError):
                transition(Item(R, 3, "epic"), "invented-label")
        self.assertEqual(rec.writes, [])

    def test_record_called_once(self):
        got = []
        with LabelRecorder():
            transition(Item(R, 1), "ready", got.append)
        self.assertEqual(got, [{"repo": R, "number": 1, "kind": "issue", "state": "ready", "ok": True}])

    def test_two_state_labels_collapse_to_one(self):
        with LabelRecorder({(R, 2): {"waiting", "needs-human"}}) as rec:
            transition(Item(R, 2, "pr"), "needs-human")
        self.assertEqual(rec.labels[(R, 2)], {"needs-human"})

    def test_pr_state_none_clears_every_state_and_nothing_else(self):
        seed = {(R, 2): {"waiting", "needs-human", "unrelated"}}
        with LabelRecorder(seed) as rec:
            self.assertTrue(transition(Item(R, 2, "pr"), None))
        self.assertEqual(rec.labels[(R, 2)], {"unrelated"})

    def test_pr_state_none_without_a_state_writes_nothing(self):
        with LabelRecorder({(R, 2): {"unrelated"}}) as rec:
            self.assertTrue(transition(Item(R, 2, "pr"), None))
        self.assertEqual(rec.writes, [])

    def test_state_none_clears_an_issues_state_labels(self):
        # (None on an epic clears its phase labels -- epic_validation ACCEPTED -- on a PR its hold, and on
        # an issue its state labels: a closed waiter's `waiting`.)
        with unittest.mock.patch("consumer.issue_state.current_issue_labels", return_value={"waiting", "bug"}), \
                unittest.mock.patch("consumer.transition.env_for", return_value={}), \
                unittest.mock.patch("consumer.issue_state._run", return_value=unittest.mock.Mock(returncode=0)) as run:
            self.assertTrue(transition(Item(R, 1, "issue"), None))
        args = run.call_args[0][0]
        self.assertEqual(args[:3], ["gh", "issue", "edit"])
        self.assertIn("waiting", args)
        self.assertNotIn("bug", args)


class PrStateWriteTest(unittest.TestCase):
    @patch("consumer.transition.current_labels")
    @patch("consumer.transition.env_for")
    @patch("consumer.issue_state._run")
    def test_removes_the_other_state_label_and_never_touches_unrelated_ones(self, mock_run, mock_env, mock_current):
        mock_env.return_value = {**os.environ, "GH_TOKEN": "fake"}
        mock_current.side_effect = [{"needs-human", "some-unrelated-label"}, {"waiting"}]
        mock_run.return_value = MagicMock(returncode=0)
        self.assertTrue(transition(Item(REPO, PR, "pr"), "waiting"))
        args = mock_run.call_args_list[0][0][0]
        self.assertEqual(args[:3], ["gh", "pr", "edit"])
        self.assertIn("--add-label", args)
        self.assertIn("waiting", args)
        self.assertIn("needs-human", args)
        self.assertNotIn("some-unrelated-label", args)

    @patch("consumer.transition.current_labels")
    @patch("consumer.transition.env_for")
    @patch("consumer.issue_state._run")
    def test_unreadable_current_labels_skips_cleanup_but_still_adds(self, mock_run, mock_env, mock_current):
        mock_env.return_value = {**os.environ, "GH_TOKEN": "fake"}
        mock_current.return_value = None
        mock_run.return_value = MagicMock(returncode=0)
        self.assertTrue(transition(Item(REPO, PR, "pr"), "needs-human"))
        args = mock_run.call_args_list[0][0][0]
        self.assertNotIn("--remove-label", args)
        self.assertIn("needs-human", args)

    @patch("consumer.transition._warned_missing_label", return_value=False)
    @patch("consumer.transition._repo_has_label", return_value=False)
    @patch("consumer.transition.current_labels")
    @patch("consumer.transition.env_for")
    @patch("consumer.issue_state._run")
    def test_label_missing_after_edit_posts_loud_comment_and_returns_false(self, mock_run, mock_env, mock_current, _has, _warned):
        mock_env.return_value = {**os.environ, "GH_TOKEN": "fake"}
        mock_current.side_effect = [{"needs-human"}, set()]
        mock_run.return_value = MagicMock(returncode=0)
        self.assertFalse(transition(Item(REPO, PR, "pr"), "waiting"))
        comments = [c[0][0] for c in mock_run.call_args_list if c[0][0][:3] == ["gh", "pr", "comment"]]
        self.assertEqual(len(comments), 1)



class WaitingNeedsARecordTest(unittest.TestCase):
    def test_waiting_with_no_condition_is_refused_and_nothing_is_written(self):
        for kind in ("issue", "pr", "epic"):
            with self.subTest(kind=kind), patch("consumer.transition._has_condition", return_value=False), \
                    patch("consumer.transition._write_issue") as write:
                self.assertFalse(transition(Item("o/r", 5, kind), "waiting"))
                write.assert_not_called()

    def test_a_record_with_any_condition_allows_waiting(self):
        for rec in ({"targets": [("o/r", 9)]}, {"events": [("check_suite", "abc")]}, {"checks": [("issue_closed", ("o/r#9",))]}, {"recheck_at": 1.8e9}):
            with self.subTest(rec=rec), patch("consumer.waiting.find_record", return_value=(1, rec)), \
                    patch("consumer.transition._write_issue", return_value=True) as write:
                from consumer import transition as T
                self.assertTrue(T._has_condition(Item("o/r", 5)))


if __name__ == "__main__":
    unittest.main()


# A copy of example-org/example-service's label list as the fleet needs it (includes `waiting`); the full list was
# unreadable to the author's token, the state labels are the ones that matter here.
SERVICE_LABELS = ["bug", "enhancement", "waiting", "needs-human", "in-progress", "ready"]


class ReleaseRacesWriteTest(unittest.TestCase):
    def test_a_label_cleared_between_write_and_read_back_is_not_reported_as_missing(self):
        import json
        import subprocess

        labels = {"x"}
        edits, comments = [], []
        reads = {"n": 0}

        def run(args, *a, **k):
            args = list(args)
            out = ""
            if args[1:3] == ["label", "list"]:
                out = json.dumps([{"name": n} for n in SERVICE_LABELS])
            elif args[1:3] == ["pr", "view"]:
                reads["n"] += 1
                out = json.dumps(sorted(labels))
            elif args[1:3] == ["pr", "edit"]:
                edits.append(args)
                labels.add("waiting")
                if len(edits) == 1:  # another handler's release clears it right after the write
                    labels.discard("waiting")
            elif args[1:3] == ["pr", "comment"]:
                comments.append(args)
            return subprocess.CompletedProcess(args, 0, out, "")

        with patch("subprocess.run", side_effect=run), patch("consumer.credentials.gh_token_for", return_value="t"):
            ok = transition(Item(R, 5, "pr"), "waiting")
        self.assertTrue(ok)
        self.assertIn("waiting", labels)
        self.assertEqual(comments, [])

    def test_a_label_the_repo_lacks_is_still_reported(self):
        import json
        import subprocess

        comments = []

        def run(args, *a, **k):
            args = list(args)
            out = ""
            if args[1:3] == ["label", "list"]:
                out = json.dumps([{"name": "bug"}])
            elif args[1:3] == ["pr", "view"]:
                out = "[]"
            elif args[1:3] == ["pr", "comment"]:
                comments.append(args)
            elif args[1] == "api":
                out = "[]"
            return subprocess.CompletedProcess(args, 0, out, "")

        with patch("subprocess.run", side_effect=run), patch("consumer.credentials.gh_token_for", return_value="t"):
            self.assertFalse(transition(Item(R, 5, "pr"), "waiting"))
        self.assertEqual(len(comments), 1)


class MissingLabelWarnedOnceTest(unittest.TestCase):
    def _retry(self, kind: str, labels: list[str], *, readable: bool = True, author: str | None = None):
        """Writes each of `labels` in turn to a repo lacking it; the comments posted are kept and read back."""
        import json
        import subprocess

        from consumer import gh_app
        from consumer.transition import _write_issue_locked

        posted = []
        sub = "pr" if kind == "pr" else "issue"

        def run(args, *a, **k):
            args = list(args)
            if args[1:3] == [sub, "comment"]:
                posted.append(args[args.index("--body") + 1])
                return subprocess.CompletedProcess(args, 0, "", "")
            if args[1:3] == [sub, "edit"]:
                return subprocess.CompletedProcess(args, 1, "", "label not found")
            if args[1] == "api":
                rows = [{"body": b, "user": {"login": author or gh_app.BOT_LOGIN, "type": "Bot"}} for b in posted]
                return subprocess.CompletedProcess(args, 0 if readable else 1, json.dumps(rows), "")
            out = json.dumps([{"name": "bug"}]) if args[1:3] == ["label", "list"] else "[]"
            return subprocess.CompletedProcess(args, 0, out, "")

        with patch("subprocess.run", side_effect=run), patch("consumer.credentials.gh_token_for", return_value="t"), \
                patch("consumer.transition._labels_of", return_value=set()):
            for label in labels:
                self.assertFalse(_write_issue_locked(Item(R, 5, kind), label))
        return posted

    def test_retries_post_one_warning_per_label(self):
        for kind in ("issue", "pr"):
            with self.subTest(kind=kind):
                posted = self._retry(kind, ["needs-human"] * 4 + ["waiting"] * 4)
                self.assertEqual(len(posted), 2)
                self.assertIn("`needs-human`", posted[0])
                self.assertIn("`waiting`", posted[1])

    def test_someone_elses_copy_of_the_warning_does_not_count(self):
        self.assertEqual(len(self._retry("issue", ["ready"] * 2, author="stranger")), 2)

    def test_unreadable_comments_post_nothing(self):
        self.assertEqual(self._retry("issue", ["ready"] * 2, readable=False), [])


class FailedWritePostsNoCommentTest(unittest.TestCase):
    def test_a_park_whose_label_write_fails_posts_no_question(self):
        from consumer import waiting

        with patch("consumer.waiting.transition", return_value=False), patch("consumer.waiting._run") as run:
            self.assertFalse(waiting._park(Item("o/r", 4), "why"))
        run.assert_not_called()

    def test_an_owner_ask_whose_label_write_fails_is_not_posted(self):
        from consumer import owner_only

        with patch("consumer.owner_only.current_issue_labels", return_value=set()), \
                patch("consumer.owner_only.owner_steps.work_out", return_value="steps"), \
                patch("consumer.owner_only.apply_route", return_value=False), \
                patch("consumer.owner_only.post_issue_comment") as post:
            outcome = owner_only._ask(Item("o/r", 4), "t", "b", "main", [], "closed", False)
        self.assertIn("label FAILED", outcome)
        post.assert_not_called()
