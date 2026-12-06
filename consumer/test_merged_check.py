import json
import unittest
from unittest.mock import MagicMock, patch

from consumer import merged_check
from consumer.decide import split_failed_checks
from consumer.poll import handle_check_suite_message, handle_message
from consumer.test_poll import SECRET, attrs, sign


class Base(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.merged_check.env_for", return_value={})
        p.start()
        self.addCleanup(p.stop)


RED = {"name": "Dependency Audit", "detail": "conclusion: FAILURE"}


def ok(stdout=""):
    return MagicMock(returncode=0, stdout=stdout, stderr="")


def closed_body(merged=True):
    return json.dumps({
        "action": "closed",
        "repository": {"full_name": "owner/repo"},
        "pull_request": {"number": 7, "merged": merged, "title": "t", "head": {"sha": "abc", "ref": "h"},
                         "base": {"ref": "main"}},
    })


class PureTest(Base):
    def test_split(self):
        self.assertEqual(split_failed_checks(["a", "b", "c"], {"a"}), (["a"], ["b", "c"]))

    def test_non_required(self):
        failed = [RED, {"name": "build", "detail": "x"}]
        self.assertEqual(merged_check.non_required_failures(failed, {"build"}), [RED])
        self.assertEqual(len(merged_check.non_required_failures(failed, None)), 2)


class DedupTest(Base):
    def issues(self, items):
        return patch("consumer.merged_check._run", return_value=ok(json.dumps(items)))

    def test_hit(self):
        m = merged_check.marker_for("owner/repo", "Dependency Audit")
        with self.issues([{"number": 1, "body": f"x {m}", "author": {"login": "app/biffo-fleet"}}]):
            self.assertTrue(merged_check.find_open_tracking_issue("owner/repo", "Dependency Audit"))

    def test_miss(self):
        with self.issues([{"number": 1, "body": "unrelated"}]):
            self.assertFalse(merged_check.find_open_tracking_issue("owner/repo", "Dependency Audit"))


@patch("consumer.merged_check.required_check_contexts", return_value={"build"})
@patch("consumer.merged_check.log")
class CheckMergedPrTest(Base):
    @patch("consumer.merged_check.file_red_check_issue", return_value=True)
    @patch("consumer.merged_check.find_open_tracking_issue", return_value=False)
    @patch("consumer.merged_check.failed_check_details", return_value=[RED])
    def test_files_once(self, _f, _d, mock_file, _e, _r):
        merged_check.check_merged_pr("owner/repo", 7, "abc", "main")
        mock_file.assert_called_once()

    @patch("consumer.merged_check.file_red_check_issue")
    @patch("consumer.merged_check.find_open_tracking_issue", return_value=True)
    @patch("consumer.merged_check.failed_check_details", return_value=[RED])
    def test_dedup_hit_skips(self, _f, _d, mock_file, _e, _r):
        merged_check.check_merged_pr("owner/repo", 7, "abc", "main")
        mock_file.assert_not_called()

    @patch("consumer.merged_check.file_red_check_issue")
    @patch("consumer.merged_check.failed_check_details", return_value=[])
    def test_in_progress_check_yields_nothing(self, _f, mock_file, _e, _r):
        merged_check.check_merged_pr("owner/repo", 7, "abc", "main")
        mock_file.assert_not_called()


class FilingTest(Base):
    def test_files_ready_labelled_with_marker(self):
        with patch("consumer.merged_check._run", return_value=ok()) as run:
            self.assertTrue(merged_check.file_red_check_issue("owner/repo", RED, 7, "abc"))
        args = run.call_args[0][0]
        self.assertIn("ready", args)
        self.assertIn(merged_check.marker_for("owner/repo", "Dependency Audit"), args[args.index("--body") + 1])


class HandlersTest(Base):
    @patch("consumer.poll.after_merge")
    @patch("consumer.poll.load_enabled_repos", return_value={"owner/repo"})
    @patch("consumer.poll.check_merged_pr", return_value="x")
    def test_closed_merged(self, mock_check, _r, _am):
        b = closed_body()
        handle_message(SECRET, b, attrs(signature=sign(b)))
        mock_check.assert_called_once_with("owner/repo", 7, "abc", "main", context="delivery d1")

    @patch("consumer.merge_order.advance", return_value=None)  # the order's own open-PR read is not the subject
    @patch("consumer.poll.load_enabled_repos", return_value={"owner/repo"})
    @patch("consumer.poll.check_merged_pr")
    @patch("consumer.poll.dispatch_pr")
    def test_closed_unmerged_noop(self, mock_dispatch, mock_check, _r, _advance):
        b = closed_body(merged=False)
        self.assertIsNone(handle_message(SECRET, b, attrs(signature=sign(b))))
        mock_check.assert_not_called()
        mock_dispatch.assert_not_called()

    def suite(self, prs):
        return json.dumps({"action": "completed", "repository": {"full_name": "owner/repo"},
                           "check_suite": {"head_sha": "abc", "pull_requests": prs}})

    @patch("consumer.poll.load_enabled_repos", return_value={"owner/repo"})
    @patch("consumer.poll.check_merged_pr", return_value="x")
    @patch("consumer.poll.find_merged_pr_by_sha", return_value={"number": 7, "baseRefName": "main"})
    def test_late_check_suite_empty_pull_requests(self, _find, mock_check, _r):
        b = self.suite([])
        handle_check_suite_message(SECRET, b, attrs(event_type="check_suite", signature=sign(b)))
        mock_check.assert_called_once_with("owner/repo", 7, "abc", "main", context="delivery d1")

    @patch("consumer.poll.load_enabled_repos", return_value={"owner/repo"})
    @patch("consumer.poll.check_merged_pr")
    @patch("consumer.poll.find_merged_pr_by_sha")
    @patch("consumer.waiting.recheck_check_suite", return_value=["owner/repo#7: re-dispatched: SURVIVES"])
    def test_recheck_path_unaffected(self, mock_recheck, mock_find, mock_check, _r):
        b = self.suite([{"number": 7}])
        res = handle_check_suite_message(SECRET, b, attrs(event_type="check_suite", signature=sign(b)))
        self.assertEqual(res, ["owner/repo#7: re-dispatched: SURVIVES"])
        mock_find.assert_not_called()
        mock_check.assert_not_called()

    @patch("consumer.merged_check.file_red_check_issue", return_value=True)
    @patch("consumer.merged_check.required_check_contexts", return_value={"build"})
    @patch("consumer.merged_check.failed_check_details", return_value=[RED])
    @patch("consumer.poll.load_enabled_repos", return_value={"owner/repo"})
    @patch("consumer.poll.after_merge")
    def test_dedup_across_both_triggers(self, _am, _r, _f, _req, mock_file):
        open_issues = []
        def fake_file(repo, check, n, sha):
            open_issues.append({"number": 1, "body": merged_check.marker_for(repo, check["name"]),
                                "author": {"login": "app/biffo-fleet"}})
            return True
        mock_file.side_effect = fake_file
        with patch("consumer.merged_check._run", side_effect=lambda *a, **k: ok(json.dumps(open_issues))), \
             patch("consumer.poll.find_merged_pr_by_sha", return_value={"number": 7, "baseRefName": "main"}):
            b = closed_body()
            handle_message(SECRET, b, attrs(signature=sign(b)))
            s = self.suite([])
            handle_check_suite_message(SECRET, s, attrs(event_type="check_suite", signature=sign(s)))
        self.assertEqual(mock_file.call_count, 1)


if __name__ == "__main__":
    unittest.main()
