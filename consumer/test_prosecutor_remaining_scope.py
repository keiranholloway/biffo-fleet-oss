import os
import unittest
from consumer import prosecutor_defects
from unittest.mock import MagicMock, patch

from consumer import prosecutor_remaining_scope

FAKE_ENV = {**os.environ, "GH_TOKEN": "fake-token-for-tests"}

SAMPLE_SINGLE = (
    "Three of five problems fixed.\n\n"
    "### Remaining scope\n"
    "Fix the two unaddressed problems\n"
    "Problems 4 and 5 from the original issue are still present.\n\n"
    "VERDICT: SURVIVES-INCOMPLETE"
)

SAMPLE_MULTI = (
    "Found two separate things.\n\n"
    "### Remaining scope\n"
    "First defect title\n"
    "First defect body text.\n\n"
    "### Remaining scope\n"
    "Second defect title\n"
    "Second defect body text.\n\n"
    "VERDICT: SURVIVES-INCOMPLETE"
)


def completed(returncode=0, stdout="", stderr=""):
    return MagicMock(returncode=returncode, stdout=stdout, stderr=stderr)


class ParseDefectBlocksTest(unittest.TestCase):
    def test_parses_a_single_block(self):
        blocks = prosecutor_remaining_scope.parse_scope_blocks(SAMPLE_SINGLE)
        self.assertEqual(len(blocks), 1)
        title, body = blocks[0]
        self.assertEqual(title, "Fix the two unaddressed problems")
        self.assertIn("Problems 4 and 5", body)

    def test_strips_trailing_verdict_line(self):
        blocks = prosecutor_remaining_scope.parse_scope_blocks(SAMPLE_SINGLE)
        self.assertNotIn("VERDICT", blocks[0][1])

    def test_parses_multiple_blocks_in_order(self):
        blocks = prosecutor_remaining_scope.parse_scope_blocks(SAMPLE_MULTI)
        self.assertEqual(len(blocks), 2)
        self.assertEqual(blocks[0][0], "First defect title")
        self.assertEqual(blocks[1][0], "Second defect title")

    def test_no_blocks_returns_empty_list(self):
        self.assertEqual(prosecutor_remaining_scope.parse_scope_blocks("just reasoning, no headers\n\nVERDICT: SURVIVES-INCOMPLETE"), [])

    def test_a_block_with_no_body_is_dropped(self):
        text = "### Remaining scope\n\n### Remaining scope\nreal title\nreal body here"
        blocks = prosecutor_remaining_scope.parse_scope_blocks(text)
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
        mock_run.return_value = completed(0, stdout='{"user": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": "<!-- prosecutor-remaining-scope:filed -->\\n\\nfiled..."}')
        self.assertTrue(prosecutor_remaining_scope.already_filed("owner/repo", 6))

    @patch("consumer.owner_comments.env_for")
    @patch("consumer.owner_comments._run")
    def test_marker_absent_returns_false(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(0, stdout='{"user": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": "just an ordinary comment"}')
        self.assertFalse(prosecutor_remaining_scope.already_filed("owner/repo", 6))

    @patch("consumer.owner_comments.env_for")
    @patch("consumer.owner_comments._run")
    def test_gh_failure_is_neither_filed_nor_not_filed(self, mock_run, mock_env):
        # A broken `gh` call must never look like "already filed" (silently suppressing a real filing), nor like
        # "not filed" (filing a duplicate): it is COULD_NOT_READ, and the caller files nothing now (#1164).
        from consumer.reads import COULD_NOT_READ

        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(1, stderr="not found")
        self.assertIs(prosecutor_remaining_scope.already_filed("owner/repo", 6), COULD_NOT_READ)


class FileDefectIssueTest(unittest.TestCase):
    @patch("consumer.prosecutor_remaining_scope.env_for")
    @patch("consumer.prosecutor_remaining_scope._run")
    def test_success_returns_issue_number_and_carries_provenance(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(0, stdout="https://github.com/owner/repo/issues/2149\n")
        number = prosecutor_remaining_scope.file_scope_issue("owner/repo", 6, "a title", "a body")
        self.assertEqual(number, 2149)
        call_args = mock_run.call_args[0][0]
        body_index = call_args.index("--body") + 1
        self.assertTrue(call_args[body_index].startswith("Follow-up for the remaining scope the prosecutor found unaddressed while reviewing PR #6"))

    @patch("consumer.prosecutor_remaining_scope.env_for")
    @patch("consumer.prosecutor_remaining_scope._run")
    def test_claim_is_quoted_into_body_when_given(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(0, stdout="https://github.com/owner/repo/issues/9\n")
        prosecutor_remaining_scope.file_scope_issue("owner/repo", 6, "t", "b", "the original claim")
        call_args = mock_run.call_args[0][0]
        self.assertIn("> the original claim", call_args[call_args.index("--body") + 1])

    @patch("consumer.prosecutor_remaining_scope.preserve_failed_filing")
    @patch("consumer.prosecutor_remaining_scope.env_for")
    @patch("consumer.prosecutor_remaining_scope._run")
    def test_gh_failure_returns_none_and_preserves_filing(self, mock_run, mock_env, mock_preserve):
        mock_env.return_value = FAKE_ENV
        failed = completed(1, stderr="gh issue create failed")
        mock_run.return_value = failed
        number = prosecutor_remaining_scope.file_scope_issue("owner/repo", 6, "a title", "a body")
        self.assertIsNone(number)
        mock_preserve.assert_called_once()
        args = mock_preserve.call_args[0]
        self.assertEqual(args[0], "prosecutor_remaining_scope")
        self.assertEqual(args[1], "owner/repo")
        self.assertEqual(args[2], "a title")
        self.assertIn("a body", args[3])
        self.assertIs(args[4], failed)


class DispatchProsecutorRemainingScopeTest(unittest.TestCase):
    @patch("consumer.prosecutor_remaining_scope.already_filed")
    @patch("consumer.prosecutor_remaining_scope.post_filed_comment")
    @patch("consumer.prosecutor_remaining_scope.file_scope_issue")
    def test_no_blocks_never_checks_dedup_or_files(self, mock_file, mock_comment, mock_already):
        outcome = prosecutor_remaining_scope.dispatch_prosecutor_remaining_scope("owner/repo", 6, "no blocks here at all")
        mock_already.assert_not_called()
        mock_file.assert_not_called()
        mock_comment.assert_not_called()
        self.assertIn("no parseable", outcome)

    @patch("consumer.prosecutor_remaining_scope.already_filed")
    @patch("consumer.prosecutor_remaining_scope.post_filed_comment")
    @patch("consumer.prosecutor_remaining_scope.file_scope_issue")
    def test_already_filed_skips_without_refiling(self, mock_file, mock_comment, mock_already):
        # Fail-first target: a PR re-prosecuted after a push must not refile the same
        # defect every single time.
        mock_already.return_value = True
        outcome = prosecutor_remaining_scope.dispatch_prosecutor_remaining_scope("owner/repo", 6, SAMPLE_SINGLE)
        mock_file.assert_not_called()
        mock_comment.assert_not_called()
        self.assertIn("already filed", outcome)

    @patch("consumer.prosecutor_remaining_scope.find_existing_fork", return_value=None)
    @patch("consumer.prosecutor_remaining_scope.already_filed")
    @patch("consumer.prosecutor_remaining_scope.post_filed_comment")
    @patch("consumer.prosecutor_remaining_scope.file_scope_issue")
    def test_successful_filing_comments_once(self, mock_file, mock_comment, mock_already, _find):
        mock_already.return_value = False
        mock_file.return_value = 2149
        mock_comment.return_value = True

        outcome = prosecutor_remaining_scope.dispatch_prosecutor_remaining_scope("owner/repo", 6, SAMPLE_SINGLE)

        mock_file.assert_called_once_with(
            "owner/repo", 6,
            "Fix the two unaddressed problems",
            "Problems 4 and 5 from the original issue are still present.",
            "",
            None,
        )
        mock_comment.assert_called_once()
        self.assertIn("filed 1 issue(s)", outcome)

    @patch("consumer.prosecutor_remaining_scope.find_existing_fork", return_value=None)
    @patch("consumer.prosecutor_remaining_scope.already_filed")
    @patch("consumer.prosecutor_remaining_scope.post_filed_comment")
    @patch("consumer.prosecutor_remaining_scope.file_scope_issue")
    def test_all_filings_failed_never_comments(self, mock_file, mock_comment, mock_already, _find):
        mock_already.return_value = False
        mock_file.return_value = None
        outcome = prosecutor_remaining_scope.dispatch_prosecutor_remaining_scope("owner/repo", 6, SAMPLE_SINGLE)
        mock_comment.assert_not_called()
        self.assertIn("filing failed for every remaining-scope block", outcome)


OWNER_ONLY = (
    "### Remaining scope\nSubscribe the fleet webhooks to push\n"
    "The owner must add push to all webhooks with admin credentials.\n\nVERDICT: SURVIVES-INCOMPLETE"
)
LIVE_ONLY = (
    "### Remaining scope\nConfirm delivery live after merge\n"
    "Verify in the poll logs that the push event is delivered.\n\nVERDICT: SURVIVES-INCOMPLETE"
)
CODE = (
    "### Remaining scope\nHandle empty payloads\n"
    "Implement a guard in handler.py for empty payloads and add a test.\n\nVERDICT: SURVIVES-INCOMPLETE"
)
M = "consumer.prosecutor_remaining_scope."


class ForkDedupeTest(unittest.TestCase):
    def _run(self, text, parent=108, parent_body="the original issue", existing=None):
        with patch(M + "already_filed", return_value=False), \
             patch("consumer.closure.fetch_issue", return_value={"title": "t", "body": parent_body}), \
             patch(M + "find_existing_fork", return_value=existing), \
             patch("consumer.review_round.next_is_held", return_value=False), \
             patch(M + "record_pending", return_value=True) as pend, \
             patch(M + "file_scope_issue", return_value=300) as file_, \
             patch(M + "post_filed_comment", return_value=True):
            out = prosecutor_remaining_scope.dispatch_prosecutor_remaining_scope("o/r", 202, text, "", parent)
        return out, pend, file_

    def test_owner_only_and_live_only_record_pending_without_forking(self):
        for text in (OWNER_ONLY, LIVE_ONLY):
            out, pend, file_ = self._run(text)
            file_.assert_not_called()
            pend.assert_called_once()
            self.assertEqual(pend.call_args[0][1], 108)
            self.assertIn("Pending", out)

    def test_only_non_code_remainder_recorded_still_marks_the_pr_so_it_merges(self):
        # An owner-only remainder was recorded as Pending on its issue, but
        # the PR never got the filed marker, so the SURVIVES-INCOMPLETE merge gate held it for good.
        with patch(M + "already_filed", return_value=False), \
             patch("consumer.closure.fetch_issue", return_value={"title": "t", "body": "the original issue"}), \
             patch(M + "record_pending", return_value=True), \
             patch(M + "file_scope_issue") as file_, \
             patch(M + "post_filed_comment", return_value=True) as marker:
            prosecutor_remaining_scope.dispatch_prosecutor_remaining_scope("o/r", 202, OWNER_ONLY, "", 108)
        file_.assert_not_called()
        marker.assert_called_once()
        self.assertEqual(marker.call_args.args[2], [])
        self.assertEqual(len(marker.call_args.args[3]), 1)
        # the merge gate reads the marker comment: present, with no fork links, so it is not None
        body = []
        with patch(M + "_run", side_effect=lambda args, env=None: body.append(args[-1]) or MagicMock(returncode=0)), \
                patch(M + "env_for", return_value={}):
            prosecutor_remaining_scope.post_filed_comment("o/r", 202, [], ["Founder UI"], 108)
        with patch(M + "filed_comment_body", return_value=body[0]):
            self.assertEqual(prosecutor_remaining_scope.filed_issue_links("o/r", 202), [])

    def test_a_remainder_that_could_not_be_recorded_leaves_no_marker(self):
        with patch(M + "already_filed", return_value=False), \
             patch("consumer.closure.fetch_issue", return_value={"title": "t", "body": "the original issue"}), \
             patch(M + "record_pending", return_value=False), \
             patch(M + "post_filed_comment", return_value=True) as marker:
            prosecutor_remaining_scope.dispatch_prosecutor_remaining_scope("o/r", 202, OWNER_ONLY, "", 108)
        marker.assert_not_called()

    def test_code_remainder_forks_once(self):
        out, pend, file_ = self._run(CODE)
        file_.assert_called_once()
        pend.assert_not_called()

    def test_second_identical_remainder_links_existing(self):
        out, pend, file_ = self._run(CODE, existing=300)
        file_.assert_not_called()
        self.assertIn("linked to existing #300", out)

    def test_fork_of_fork_with_same_text_is_refused_and_logged(self):
        title, body = prosecutor_remaining_scope.parse_scope_blocks(CODE)[0]
        digest = prosecutor_remaining_scope.remainder_hash(title, body)
        parent_body = "Follow-up for the remaining scope the prosecutor found...\n\n" + body + "\n\n" + prosecutor_remaining_scope.fork_marker(50, digest)
        with patch("builtins.print") as pr:
            out, pend, file_ = self._run(CODE, parent=203, parent_body=parent_body)
        file_.assert_not_called()
        self.assertIn("LOOP refused", out)
        self.assertTrue(any("LOOP" in str(c) for c in pr.call_args_list))

    def test_find_existing_fork_matches_hash_or_normalised_title(self):
        issues = '[{"number": 9, "title": "Handle  EMPTY payloads!", "body": "x", "author": {"login": "app/biffo-fleet"}}]'
        with patch(M + "_run", return_value=completed(0, stdout=issues)), patch(M + "env_for", return_value=FAKE_ENV):
            self.assertEqual(prosecutor_remaining_scope.find_existing_fork("o/r", "handle empty payloads", "abc"), 9)


CLAIM_QUOTE = (
    "Original claim:\n\n> Agent checkouts on tmpfs copy every dependency\n> \n"
    "> Put the fleet's working dirs under a root. Write the guard and Edit the hook.\n"
)
LIVE_BODY_A = (
    "Follow-up for the remaining scope the prosecutor found unaddressed while reviewing PR #772.\n\n"
    + CLAIM_QUOTE + "\nThe prompt instruction is implemented, but it is advisory only. After deploy, "
    "measure `df -h /tmp` during a busy period with at least 4 concurrent agents and record the output. "
    "If agents still write literal /tmp paths, add an enforcing mechanism such as a sandbox, a redirect, "
    "or a reaper for non-fleet /tmp entries."
)
LIVE_BODY_B = (
    CLAIM_QUOTE + "\nWrite and Edit guards already exist. Quote a live `df -h /tmp` measurement "
    "under at least 4 busy agents after deploy."
)


class ClassifyLiveOnlyTests(unittest.TestCase):
    def test_live_bodies_are_live_only(self):
        t = "Quote a live `df -h /tmp` measurement under at least 4 busy agents after deploy"
        self.assertEqual(prosecutor_remaining_scope.classify_remainder(t, LIVE_BODY_A), "live-only")
        self.assertEqual(prosecutor_remaining_scope.classify_remainder(t, LIVE_BODY_B), "live-only")

    def test_real_code_remainder_is_still_code(self):
        self.assertEqual(
            prosecutor_remaining_scope.classify_remainder(
                "Handle empty payloads", CLAIM_QUOTE + "\nImplement the handler for empty payloads."),
            "code")

    def test_explicit_kind_wins(self):
        self.assertEqual(
            prosecutor_remaining_scope.classify_remainder("t", "Kind: owner-only\nimplement things"), "owner-only")

    def test_reworded_live_remainder_of_live_fork_is_not_forked(self):
        parent = LIVE_BODY_A + "\n\n" + prosecutor_remaining_scope.fork_marker(680, "abc")
        with patch(M + "already_filed", return_value=False), patch(M + "file_scope_issue") as file_, \
                patch(M + "record_pending", return_value=True), patch(M + "post_filed_comment", return_value=True), \
                patch("consumer.closure.fetch_issue", return_value={"body": parent}):
            out = prosecutor_remaining_scope.dispatch_prosecutor_remaining_scope(
                "o/r", 9, "### Remaining scope\nRe-measure usage\nMeasure the usage under load after deploy.\n", "", 773)
        file_.assert_not_called()
        self.assertIn("live-only", out)


if __name__ == "__main__":
    unittest.main()
