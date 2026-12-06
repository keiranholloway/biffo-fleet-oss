import json
import os
import unittest
from consumer import prosecutor_remaining_scope
from unittest.mock import MagicMock, patch

from consumer import prosecutor_defects

FAKE_ENV = {**os.environ, "GH_TOKEN": "fake-token-for-tests"}

SAMPLE_SINGLE = (
    "The change itself is sound.\n\n"
    "### Unrelated defect found\n"
    "Remove committed coverage.xml, add to .gitignore\n"
    "coverage.xml is tracked at the repo root, generated output CI regenerates every run.\n\n"
    "VERDICT: SURVIVES"
)

SAMPLE_MULTI = (
    "Found two separate things.\n\n"
    "### Unrelated defect found\n"
    "First defect title\n"
    "First defect body text.\n\n"
    "### Unrelated defect found\n"
    "Second defect title\n"
    "Second defect body text.\n\n"
    "VERDICT: SURVIVES"
)


def completed(returncode=0, stdout="", stderr=""):
    return MagicMock(returncode=returncode, stdout=stdout, stderr=stderr)


class ParseDefectBlocksTest(unittest.TestCase):
    def test_parses_a_single_block(self):
        blocks = prosecutor_defects.parse_defect_blocks(SAMPLE_SINGLE)
        self.assertEqual(len(blocks), 1)
        title, body = blocks[0]
        self.assertEqual(title, "Remove committed coverage.xml, add to .gitignore")
        self.assertIn("generated output", body)

    def test_strips_trailing_verdict_line(self):
        blocks = prosecutor_defects.parse_defect_blocks(SAMPLE_SINGLE)
        self.assertNotIn("VERDICT", blocks[0][1])

    def test_parses_multiple_blocks_in_order(self):
        blocks = prosecutor_defects.parse_defect_blocks(SAMPLE_MULTI)
        self.assertEqual(len(blocks), 2)
        self.assertEqual(blocks[0][0], "First defect title")
        self.assertEqual(blocks[1][0], "Second defect title")

    def test_no_blocks_returns_empty_list(self):
        self.assertEqual(prosecutor_defects.parse_defect_blocks("just reasoning, no headers\n\nVERDICT: SURVIVES"), [])

    def test_a_block_with_no_body_is_dropped(self):
        text = "### Unrelated defect found\n\n### Unrelated defect found\nreal title\nreal body here"
        blocks = prosecutor_defects.parse_defect_blocks(text)
        titles = [t for t, _ in blocks]
        self.assertNotIn("", titles)
        self.assertIn("real title", titles)

    def test_mixed_block_kinds_do_not_bleed(self):
        defect_first = "### Unrelated defect found\nD\ndbody\n\n### Remaining scope\nT1\nbody1\n\nVERDICT: SURVIVES"
        scope_first = "### Remaining scope\nT1\nbody1\n\n### Unrelated defect found\nD\ndbody\n\n### Confidence\nLOW\nwhy\n\nVERDICT: SURVIVES"
        for text in (defect_first, scope_first):
            self.assertEqual(prosecutor_defects.parse_defect_blocks(text), [("D", "dbody")])
            self.assertEqual(prosecutor_remaining_scope.parse_scope_blocks(text), [("T1", "body1")])


class AlreadyFiledTest(unittest.TestCase):
    @patch("consumer.owner_comments.env_for")
    @patch("consumer.owner_comments._run")
    def test_marker_present_returns_true(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(0, stdout='{"user": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": "<!-- prosecutor-defects:filed -->\\n\\nfiled..."}')
        self.assertTrue(prosecutor_defects.already_filed("owner/repo", 6))

    @patch("consumer.owner_comments.env_for")
    @patch("consumer.owner_comments._run")
    def test_marker_absent_returns_false(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(0, stdout='{"user": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": "just an ordinary comment"}')
        self.assertFalse(prosecutor_defects.already_filed("owner/repo", 6))

    @patch("consumer.owner_comments.env_for")
    @patch("consumer.owner_comments._run")
    def test_unreadable_comments_count_as_filed(self, mock_run, mock_env):
        # guards: biffo-fleet#1144 -- a failed read was "nothing filed yet", so a re-prosecution whose
        # comment read failed filed the same defects again. Refiling is worse than not filing.
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(1, stderr="HTTP 502")
        self.assertTrue(prosecutor_defects.already_filed("owner/repo", 6))


class FileDefectIssueTest(unittest.TestCase):
    @patch("consumer.prosecutor_defects.env_for")
    @patch("consumer.prosecutor_defects._run")
    def test_success_returns_issue_number_and_carries_provenance(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(0, stdout="https://github.com/owner/repo/issues/2149\n")
        number = prosecutor_defects.file_defect_issue("owner/repo", 6, "a title", "a body")
        self.assertEqual(number, 2149)
        call_args = mock_run.call_args[0][0]
        body_index = call_args.index("--body") + 1
        self.assertTrue(call_args[body_index].startswith("Found by the prosecutor while reviewing PR #6"))

    @patch("consumer.prosecutor_defects.env_for")
    @patch("consumer.prosecutor_defects._run")
    def test_gh_failure_returns_none(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(1, stderr="gh issue create failed")
        number = prosecutor_defects.file_defect_issue("owner/repo", 6, "a title", "a body")
        self.assertIsNone(number)


class DispatchProsecutorDefectsTest(unittest.TestCase):
    @patch("consumer.prosecutor_defects.already_filed")
    @patch("consumer.prosecutor_defects.post_filed_comment")
    @patch("consumer.prosecutor_defects.file_defect_issue")
    def test_no_blocks_never_checks_dedup_or_files(self, mock_file, mock_comment, mock_already):
        outcome = prosecutor_defects.dispatch_prosecutor_defects("owner/repo", 6, "no blocks here at all")
        mock_already.assert_not_called()
        mock_file.assert_not_called()
        mock_comment.assert_not_called()
        self.assertIn("no parseable", outcome)

    @patch("consumer.prosecutor_defects.already_filed")
    @patch("consumer.prosecutor_defects.post_filed_comment")
    @patch("consumer.prosecutor_defects.file_defect_issue")
    def test_already_filed_skips_without_refiling(self, mock_file, mock_comment, mock_already):
        # Fail-first target: a PR re-prosecuted after a push must not refile the same
        # defect every single time.
        mock_already.return_value = True
        outcome = prosecutor_defects.dispatch_prosecutor_defects("owner/repo", 6, SAMPLE_SINGLE)
        mock_file.assert_not_called()
        mock_comment.assert_not_called()
        self.assertIn("already filed", outcome)

    @patch("consumer.prosecutor_defects.already_filed")
    @patch("consumer.prosecutor_defects.post_filed_comment")
    @patch("consumer.prosecutor_defects.file_defect_issue")
    def test_successful_filing_comments_once(self, mock_file, mock_comment, mock_already):
        mock_already.return_value = False
        mock_file.return_value = 2149
        mock_comment.return_value = True

        outcome = prosecutor_defects.dispatch_prosecutor_defects("owner/repo", 6, SAMPLE_SINGLE)

        mock_file.assert_called_once_with(
            "owner/repo", 6,
            "Remove committed coverage.xml, add to .gitignore",
            "coverage.xml is tracked at the repo root, generated output CI regenerates every run.",
        )
        mock_comment.assert_called_once()
        self.assertIn("filed 1 defect(s)", outcome)

    @patch("consumer.prosecutor_defects.already_filed")
    @patch("consumer.prosecutor_defects.post_filed_comment")
    @patch("consumer.prosecutor_defects.file_defect_issue")
    def test_all_filings_failed_never_comments(self, mock_file, mock_comment, mock_already):
        mock_already.return_value = False
        mock_file.return_value = None
        outcome = prosecutor_defects.dispatch_prosecutor_defects("owner/repo", 6, SAMPLE_SINGLE)
        mock_comment.assert_not_called()
        self.assertIn("filing failed for every defect", outcome)


class BoundedFilingTest(unittest.TestCase):
    """biffo-fleet#1144: a finding whose cause an open issue covers is added there, and one prosecution
    files at most one new issue."""

    def setUp(self):
        patches = {
            "already": patch("consumer.prosecutor_defects.already_filed", return_value=False),
            "comment": patch("consumer.prosecutor_defects.post_filed_comment", return_value=True),
            "file": patch("consumer.prosecutor_defects.file_defect_issue", return_value=1200),
            "env": patch("consumer.prosecutor_defects.env_for", return_value=FAKE_ENV),
            "run": patch("consumer.prosecutor_defects._run"),
        }
        self.m = {k: p.start() for k, p in patches.items()}
        for p in patches.values():
            self.addCleanup(p.stop)

    @staticmethod
    def block(title, body):
        return f"### Unrelated defect found\n{title}\n{body}\n\n"

    def issue_read(self, state="open", body="Original body.", pr=False):
        return completed(0, stdout=json.dumps({"state": state, "body": body, "pr": pr}))

    def test_a_named_open_issue_gets_the_finding_and_nothing_is_filed(self):
        self.m["run"].side_effect = [self.issue_read(), completed(0)]
        text = self.block("Reader X treats a failed read as absent", "Same cause as #997\nDetails of X.") + "VERDICT: SURVIVES"
        outcome = prosecutor_defects.dispatch_prosecutor_defects("o/r", 6, text)
        self.m["file"].assert_not_called()
        patch_call = self.m["run"].call_args_list[1].args[0]
        self.assertEqual(patch_call[:4], ["gh", "api", "-X", "PATCH"])
        self.assertIn("repos/o/r/issues/997", patch_call)
        written = patch_call[-1]
        self.assertTrue(written.startswith("body=Original body."))
        self.assertIn("Details of X.", written)
        self.assertNotIn("Same cause as", written)
        self.m["comment"].assert_called_once_with("o/r", 6, [], [("Reader X treats a failed read as absent", 997)])
        self.assertIn("added 1", outcome)

    def test_a_named_closed_issue_or_unreadable_one_is_filed_as_before(self):
        for read in (self.issue_read(state="closed"), completed(1, stderr="HTTP 502"), self.issue_read(pr=True)):
            with self.subTest(read=read):
                self.m["file"].reset_mock()
                self.m["run"].side_effect = [read]
                text = self.block("T", "Same cause as #5\nBody.")
                prosecutor_defects.dispatch_prosecutor_defects("o/r", 6, text)
                self.m["file"].assert_called_once_with("o/r", 6, "T", "Body.")

    def test_several_new_causes_file_one_issue_holding_them_all(self):
        text = self.block("A", "Body A.") + self.block("B", "Body B.") + self.block("C", "Body C.")
        prosecutor_defects.dispatch_prosecutor_defects("o/r", 6, text)
        self.m["file"].assert_called_once()
        repo, pr, title, body = self.m["file"].call_args.args
        self.assertEqual(title, "A")
        for part in ("Body A.", "**B**", "Body B.", "**C**", "Body C."):
            self.assertIn(part, body)


if __name__ == "__main__":
    unittest.main()
