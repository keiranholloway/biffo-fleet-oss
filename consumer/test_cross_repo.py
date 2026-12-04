import os
import unittest
from unittest.mock import MagicMock, patch

from consumer import cross_repo
from consumer.transition import Item

FAKE_ENV = {**os.environ, "GH_TOKEN": "fake-token-for-tests"}

SAMPLE_SINGLE = (
    "The gap is in biffo-platform, which hasn't adopted the shipped channel.\n\n"
    "### File in: example-owner/biffo-platform\n"
    "Adopt the shipped channel for core-api-environment\n"
    "The instance-adoption report found this instance has not consumed a shipped channel. "
    "Adopt it per the report's own remedy.\n\n"
    "VERDICT: CROSS_REPO"
)

SAMPLE_MULTI = (
    "Two instances are affected.\n\n"
    "### File in: example-owner/biffo-platform\n"
    "Adopt the shipped channel (biffo-platform)\n"
    "This instance has not consumed the shipped channel.\n\n"
    "### File in: example-org/example-platform\n"
    "Adopt the shipped channel (example-platform)\n"
    "This instance has not consumed the shipped channel either.\n\n"
    "VERDICT: CROSS_REPO"
)


def completed(returncode=0, stdout="", stderr=""):
    return MagicMock(returncode=returncode, stdout=stdout, stderr=stderr)


class ParseCrossRepoBlocksTest(unittest.TestCase):
    def test_parses_a_single_block(self):
        blocks = cross_repo.parse_cross_repo_blocks(SAMPLE_SINGLE)
        self.assertEqual(len(blocks), 1)
        target, title, body = blocks[0]
        self.assertEqual(target, "example-owner/biffo-platform")
        self.assertEqual(title, "Adopt the shipped channel for core-api-environment")
        self.assertIn("instance-adoption report", body)

    def test_strips_trailing_verdict_line(self):
        blocks = cross_repo.parse_cross_repo_blocks(SAMPLE_SINGLE)
        self.assertNotIn("VERDICT", blocks[0][2])

    def test_parses_multiple_blocks_in_order(self):
        blocks = cross_repo.parse_cross_repo_blocks(SAMPLE_MULTI)
        self.assertEqual(len(blocks), 2)
        self.assertEqual(blocks[0][0], "example-owner/biffo-platform")
        self.assertEqual(blocks[1][0], "example-org/example-platform")

    def test_no_blocks_returns_empty_list(self):
        # Fail-first target: a malformed response must never invent a filing target.
        self.assertEqual(cross_repo.parse_cross_repo_blocks("just prose, no headers\n\nVERDICT: CROSS_REPO"), [])

    def test_a_block_with_no_body_is_dropped(self):
        text = "### File in: owner/repo\n\n### File in: owner/other\nreal title\nreal body here"
        blocks = cross_repo.parse_cross_repo_blocks(text)
        targets = [t for t, _, _ in blocks]
        self.assertNotIn("owner/repo", targets)
        self.assertIn("owner/other", targets)


class IsKnownOwnerTest(unittest.TestCase):
    def test_known_owners_are_recognised(self):
        self.assertTrue(cross_repo.is_known_owner("example-owner/biffo-platform"))
        self.assertTrue(cross_repo.is_known_owner("example-org/example-platform"))

    def test_unknown_owner_is_refused(self):
        # Fail-first target: a hallucinated or malformed repo name must never pass.
        self.assertFalse(cross_repo.is_known_owner("some-random-org/some-repo"))

    def test_malformed_string_is_refused(self):
        self.assertFalse(cross_repo.is_known_owner("not-a-repo-shape-at-all"))


class FileCrossRepoIssueTest(unittest.TestCase):
    @patch("consumer.cross_repo.env_for")
    @patch("consumer.cross_repo._run")
    def test_success_returns_issue_number_and_carries_provenance(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(0, stdout="https://github.com/example-owner/biffo-platform/issues/183\n")
        number = cross_repo.file_cross_repo_issue(
            "example-owner/biffo-template", 38, "example-owner/biffo-platform", "a title", "a body"
        )
        self.assertEqual(number, 183)
        call_args = mock_run.call_args[0][0]
        body_index = call_args.index("--body") + 1
        self.assertTrue(call_args[body_index].startswith("Filed from example-owner/biffo-template#38"))

    @patch("consumer.cross_repo.env_for")
    @patch("consumer.cross_repo._run")
    def test_unknown_owner_refuses_before_any_gh_call(self, mock_run, mock_env):
        number = cross_repo.file_cross_repo_issue(
            "example-owner/biffo-template", 38, "some-random-org/some-repo", "a title", "a body"
        )
        self.assertIsNone(number)
        mock_run.assert_not_called()

    @patch("consumer.cross_repo.env_for")
    @patch("consumer.cross_repo._run")
    def test_gh_failure_returns_none(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(1, stderr="gh issue create failed")
        number = cross_repo.file_cross_repo_issue(
            "example-owner/biffo-template", 38, "example-owner/biffo-platform", "a title", "a body"
        )
        self.assertIsNone(number)


class DispatchCrossRepoTest(unittest.TestCase):
    @patch("consumer.transition._close_issue")
    @patch("consumer.cross_repo.post_issue_comment")
    @patch("consumer.cross_repo.file_cross_repo_issue")
    def test_no_blocks_leaves_source_untouched(self, mock_file, mock_comment, mock_close):
        outcome = cross_repo.dispatch_cross_repo("example-owner/biffo-template", 38, "no blocks here at all")
        mock_file.assert_not_called()
        mock_comment.assert_not_called()
        mock_close.assert_not_called()
        self.assertIn("no parseable", outcome)

    @patch("consumer.transition._close_issue")
    @patch("consumer.cross_repo.post_issue_comment")
    @patch("consumer.cross_repo.file_cross_repo_issue")
    def test_all_filings_failed_leaves_source_untouched(self, mock_file, mock_comment, mock_close):
        # Fail-first target: if nothing was actually filed, the source issue must not be
        # closed as if the problem were handled.
        mock_file.return_value = None
        outcome = cross_repo.dispatch_cross_repo("example-owner/biffo-template", 38, SAMPLE_SINGLE)
        mock_comment.assert_not_called()
        mock_close.assert_not_called()
        self.assertIn("filing failed for every target", outcome)

    @patch("consumer.transition._close_issue")
    @patch("consumer.cross_repo.post_issue_comment")
    @patch("consumer.cross_repo.file_cross_repo_issue")
    def test_successful_filing_comments_and_closes_the_source(self, mock_file, mock_comment, mock_close):
        mock_file.return_value = 183
        mock_comment.return_value = True
        mock_close.return_value = True

        outcome = cross_repo.dispatch_cross_repo("example-owner/biffo-template", 38, SAMPLE_SINGLE)

        mock_file.assert_called_once_with(
            "example-owner/biffo-template", 38, "example-owner/biffo-platform",
            "Adopt the shipped channel for core-api-environment",
            "The instance-adoption report found this instance has not consumed a shipped channel. "
            "Adopt it per the report's own remedy.",
        )
        mock_comment.assert_called_once()
        self.assertIn("example-owner/biffo-platform#183", mock_comment.call_args[0][2])
        mock_close.assert_called_once_with(Item("example-owner/biffo-template", 38), "closed")
        self.assertIn("filed 1 issue(s)", outcome)
        self.assertIn("closed", outcome)

    @patch("consumer.transition._close_issue")
    @patch("consumer.cross_repo.post_issue_comment")
    @patch("consumer.cross_repo.file_cross_repo_issue")
    def test_partial_success_still_comments_and_closes(self, mock_file, mock_comment, mock_close):
        # One target succeeding is enough to act -- a real filing exists and must be
        # linked, even if a second target in the same response failed.
        mock_file.side_effect = [183, None]
        mock_comment.return_value = True
        mock_close.return_value = True

        outcome = cross_repo.dispatch_cross_repo("example-owner/biffo-template", 38, SAMPLE_MULTI)

        self.assertEqual(mock_file.call_count, 2)
        mock_comment.assert_called_once()
        mock_close.assert_called_once()
        self.assertIn("filed 1 issue(s)", outcome)


if __name__ == "__main__":
    unittest.main()
