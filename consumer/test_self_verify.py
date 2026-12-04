import unittest
from unittest.mock import patch

from consumer import self_verify, verify
from consumer.live_done_when import PASS, UNJUDGEABLE, UNVERIFIABLE, parse_record

CONF_ITEM = "the next UNVERIFIED verdict anywhere shows a `### Confidence` block (live)"
SCOPE_ITEM = "the next SURVIVES-INCOMPLETE verdict shows `### Remaining scope` live"
UNV = {"user": {"login": "biffo-fleet[bot]"}, "html_url": "u1", "body": "stuff\n### Confidence\nLOW\nno node_modules\nVERDICT: UNVERIFIED"}
INC = {"user": {"login": "biffo-fleet[bot]"}, "html_url": "u2", "body": "### Remaining scope\nTitle\nbody\nVERDICT: SURVIVES-INCOMPLETE"}
CHAT = {"user": {"login": "biffo-fleet[bot]"}, "html_url": "u3", "body": "### Confidence\nhuman chatter, no verdict"}


class SelfVerifyTest(unittest.TestCase):
    def test_found(self):
        r = self_verify.build_record([CONF_ITEM, SCOPE_ITEM], [CHAT, UNV, INC])
        self.assertEqual([x.status for x in r.results], [PASS, PASS])
        self.assertIn("u1", r.results[0].evidence)
        self.assertNotIn("u3", r.results[0].evidence)

    def test_not_yet_observed(self):
        r = self_verify.build_record([CONF_ITEM], [CHAT, INC])
        self.assertEqual(r.results[0].status, UNVERIFIABLE)
        self.assertIn("not yet observed", r.results[0].evidence)

    def test_token_must_match(self):
        wrong = {"user": {"login": "biffo-fleet[bot]"}, "html_url": "u", "body": "### Confidence\nHIGH\nVERDICT: SURVIVES"}
        r = self_verify.build_record([CONF_ITEM], [wrong])
        self.assertEqual(r.results[0].status, UNVERIFIABLE)

    def test_item_without_heading(self):
        r = self_verify.build_record(["it works live"], [UNV])
        self.assertEqual(r.results[0].status, UNJUDGEABLE)

    def test_mixed_roundtrip(self):
        from consumer.live_done_when import format_record
        r = self_verify.build_record([CONF_ITEM, SCOPE_ITEM], [UNV])
        self.assertEqual(parse_record(format_record(r)).overall, UNVERIFIABLE)

    def test_mode_selected_for_fleet_repo(self):
        body = "## Done when\n- " + CONF_ITEM + "\n"
        with patch("consumer.verify.fetch_issue", return_value={"title": "T", "body": body}), \
             patch("consumer.verify.fetch_raw_comments", return_value=[]), \
             patch("consumer.verify.load_enabled_repos", return_value=frozenset({"a/b"})), \
             patch("consumer.self_verify.fetch_merged_at", return_value="2031-01-01T00:00:00Z"), \
             patch("consumer.self_verify.fetch_comments_since", return_value=[UNV]) as fc, \
             patch("consumer.verify.run_verifier") as rv, \
             patch("consumer.verify.checkout_pr") as co, \
             patch("consumer.verify.post_issue_comment", return_value=True) as post, \
             patch("consumer.verify.check_issue_closure", return_value="CLOSE") as cl:
            out = verify.verify_from_merged_pr(self_verify.FLEET_REPO, 9, "Refs #5", "main")
        rv.assert_not_called(); co.assert_not_called()
        self.assertIn("a/b", fc.call_args[0][0])
        self.assertIn("[pass]", post.call_args[0][2])
        cl.assert_called_once()
        self.assertIn("self-verified", out)


if __name__ == "__main__":
    unittest.main()
