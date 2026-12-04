import os
import unittest
from unittest.mock import MagicMock, patch

from consumer import owner_comments


def completed(returncode=0, stdout="", stderr=""):
    return MagicMock(returncode=returncode, stdout=stdout, stderr=stderr)


def comment(login, body, association="OWNER", created="2031-09-30T10:00:00Z"):
    return {
        "author": {"login": login},
        "authorAssociation": association,
        "body": body,
        "createdAt": created,
    }


FAKE_ENV = {**os.environ, "GH_TOKEN": "fake-token-for-tests"}


class IsOwnerCommentTest(unittest.TestCase):
    def test_bot_authored_comment_is_excluded(self):
        # The exact live trap this issue names: a bot-authored comment must never be
        # read as a human correction, whatever its authorAssociation happens to be.
        c = comment("example-fleet-bot", "Triage check: NOT_READY", association="COLLABORATOR")
        self.assertFalse(owner_comments.is_owner_comment(c, bot_login="example-fleet-bot"))

    def test_owner_comment_is_included(self):
        c = comment("example-owner", "Confirmed: use the v2 release, ship it.", association="OWNER")
        self.assertTrue(owner_comments.is_owner_comment(c, bot_login="example-fleet-bot"))

    def test_member_association_is_included(self):
        c = comment("a-maintainer", "correction here", association="MEMBER")
        self.assertTrue(owner_comments.is_owner_comment(c, bot_login="example-fleet-bot"))

    def test_random_contributor_with_no_real_standing_is_excluded(self):
        c = comment("some-rando", "I think you should do X", association="NONE")
        self.assertFalse(owner_comments.is_owner_comment(c, bot_login="example-fleet-bot"))

    def test_first_time_contributor_is_excluded(self):
        c = comment("new-person", "here's a thought", association="FIRST_TIME_CONTRIBUTOR")
        self.assertFalse(owner_comments.is_owner_comment(c, bot_login="example-fleet-bot"))

    def test_missing_login_is_excluded(self):
        c = {"author": {}, "authorAssociation": "OWNER", "body": "x"}
        self.assertFalse(owner_comments.is_owner_comment(c, bot_login="example-fleet-bot"))

    def test_unknown_bot_login_still_applies_association_filter(self):
        # fleet_bot_login() can fail to resolve (returns None) -- the association check
        # alone must still hold, never fall open to "everything is an owner comment".
        c = comment("some-rando", "noise", association="NONE")
        self.assertFalse(owner_comments.is_owner_comment(c, bot_login=None))
        c2 = comment("example-owner", "real correction", association="OWNER")
        self.assertTrue(owner_comments.is_owner_comment(c2, bot_login=None))


class FilterOwnerCommentsTest(unittest.TestCase):
    def test_bot_comment_excluded_owner_comment_included(self):
        # This is the unit test the issue's own "Done when" names explicitly.
        comments = [
            comment("example-fleet-bot", "Triage check: NOT_READY -- labelled needs-human", association="COLLABORATOR"),
            comment("example-owner", "Confirmed: ship the v2 sequence, not v1.", association="OWNER"),
        ]
        result = owner_comments.filter_owner_comments(comments, bot_login="example-fleet-bot")
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["author"]["login"], "example-owner")
        self.assertIn("Confirmed: ship the v2 sequence", result[0]["body"])

    def test_no_comments_returns_empty(self):
        self.assertEqual(owner_comments.filter_owner_comments([], bot_login="bot"), [])

    def test_preserves_original_order(self):
        comments = [
            comment("example-owner", "first", association="OWNER", created="2031-09-01T00:00:00Z"),
            comment("example-owner", "second", association="OWNER", created="2031-09-15T00:00:00Z"),
        ]
        result = owner_comments.filter_owner_comments(comments, bot_login="bot")
        self.assertEqual([c["body"] for c in result], ["first", "second"])


class FleetBotLoginTest(unittest.TestCase):
    def test_is_the_app_bot_without_any_gh_call(self):
        self.assertEqual(owner_comments.fleet_bot_login("owner/repo"), "biffo-fleet[bot]")

    def test_recognises_app_bot_and_legacy_logins_only(self):
        for login in ("biffo-fleet[bot]", "example-fleet-bot", "example-legacy-bot"):
            self.assertTrue(owner_comments.is_fleet_login(login))
            self.assertFalse(owner_comments.is_owner_comment(
                comment(login, "x", association="COLLABORATOR"), bot_login="biffo-fleet[bot]"))
        self.assertFalse(owner_comments.is_fleet_login("example-owner"))


class FetchRawCommentsTest(unittest.TestCase):
    @patch("consumer.owner_comments.env_for")
    @patch("consumer.owner_comments._run")
    def test_success_parses_json(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        rest = ('{"body": "hi", "user": {"login": "biffo-fleet[bot]", "type": "Bot", "id": 7}, '
                '"author_association": "NONE", "created_at": "2031-01-01T00:00:00Z", "url": "api", "html_url": "web"}\n'
                '{"body": "two\u2028lines", "user": null}\n')
        mock_run.return_value = completed(0, stdout=rest)
        first, second = owner_comments.fetch_raw_comments("owner/repo", 5)
        self.assertEqual(first["author"], {"login": "biffo-fleet[bot]", "type": "Bot", "id": 7})
        self.assertEqual((first["authorAssociation"], first["createdAt"], first["url"]),
                         ("NONE", "2031-01-01T00:00:00Z", "web"))
        self.assertEqual((second["body"], second["author"]), ("two\u2028lines", None))
        args = mock_run.call_args[0][0]
        self.assertEqual(args[:3], ["gh", "api", "--paginate"])
        self.assertEqual(args[3], "repos/owner/repo/issues/5/comments?per_page=100")

    @patch("consumer.owner_comments.env_for")
    @patch("consumer.owner_comments._run")
    def test_gh_failure_returns_none(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(1, stderr="not found")
        self.assertIsNone(owner_comments.fetch_raw_comments("owner/repo", 5))

    @patch("consumer.owner_comments.env_for")
    @patch("consumer.owner_comments._run")
    def test_malformed_json_returns_none(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(0, stdout="not json")
        self.assertIsNone(owner_comments.fetch_raw_comments("owner/repo", 5))


class FetchOwnerCommentsTest(unittest.TestCase):
    @patch("consumer.owner_comments.fleet_bot_login")
    @patch("consumer.owner_comments.fetch_raw_comments")
    def test_filters_out_bot_and_keeps_owner(self, mock_fetch, mock_bot_login):
        mock_fetch.return_value = [
            comment("example-fleet-bot", "stale verdict", association="COLLABORATOR"),
            comment("example-owner", "the real correction", association="OWNER"),
        ]
        mock_bot_login.return_value = "example-fleet-bot"

        result = owner_comments.fetch_owner_comments("owner/repo", 5)

        self.assertEqual(len(result), 1)
        self.assertIn("the real correction", result[0]["body"])

    @patch("consumer.owner_comments.fleet_bot_login")
    @patch("consumer.owner_comments.fetch_raw_comments")
    def test_gh_failure_degrades_to_empty_not_a_crash(self, mock_fetch, mock_bot_login):
        mock_fetch.return_value = None
        result = owner_comments.fetch_owner_comments("owner/repo", 5)
        self.assertEqual(result, [])
        mock_bot_login.assert_not_called()


class FormatOwnerCommentsSectionTest(unittest.TestCase):
    def test_empty_list_returns_empty_string(self):
        self.assertEqual(owner_comments.format_owner_comments_section([]), "")

    def test_includes_section_header_and_precedence_rule(self):
        text = owner_comments.format_owner_comments_section([comment("example-owner", "ship v2")])
        self.assertIn("Owner decisions / corrections (newest last)", text)
        self.assertIn("ship v2", text)
        self.assertIn("overrides the body where they conflict", text)

    def test_newest_last_preserves_input_order(self):
        comments = [
            comment("example-owner", "older correction", created="2031-09-01T00:00:00Z"),
            comment("example-owner", "newer correction", created="2031-09-15T00:00:00Z"),
        ]
        text = owner_comments.format_owner_comments_section(comments)
        self.assertLess(text.index("older correction"), text.index("newer correction"))


if __name__ == "__main__":
    unittest.main()
