import unittest
from pathlib import Path
from unittest.mock import patch

from consumer import decision, decision_reply as dr, epic, triage
from consumer.decision_options import parse_decision_options

BOT = "fleet-bot"
PROPOSAL = parse_decision_options(
    "Decision: pick a dedup window\n\n### Option: 24h\nShort window, full text one.\n\n"
    "### Option: 7d **Recommended**\nLong window, full text two.\n\n"
    "### Option: Sliding window\nFull text three.\n\nVERDICT: OPTIONS"
)
PROPOSAL_BODY = decision.format_decision_comment(PROPOSAL)


def proposal(body=PROPOSAL_BODY, at="2031-01-01"):
    return {"author": {"login": BOT}, "authorAssociation": "OWNER", "body": body, "createdAt": at}


def reply(body, login="example-owner", assoc="OWNER", at="2031-01-02"):
    return {"author": {"login": login}, "authorAssociation": assoc, "body": body, "createdAt": at}


def resolve(*comments):
    r = dr.resolve_decision(list(comments), BOT)
    return r[0].name if r else None


class ResolveTest(unittest.TestCase):
    def test_letter(self):
        for text in ("B", "b", "Go with B.", "option b"):
            self.assertEqual(resolve(proposal(), reply(text)), "7d", text)

    def test_number(self):
        self.assertEqual(resolve(proposal(), reply("Option 2 please")), "7d")
        self.assertEqual(resolve(proposal(), reply("let's do OPTION 3")), "Sliding window")

    def test_name_case_insensitive(self):
        self.assertEqual(resolve(proposal(), reply("Go with the SLIDING WINDOW")), "Sliding window")
        self.assertEqual(resolve(proposal(), reply("24H it is")), "24h")

    def test_full_text_returned(self):
        opt, _ = dr.resolve_decision([proposal(), reply("B")], BOT)
        shown = dr.format_answer({"at": "t", "body": "B", "author": "k", "decision": "d", "option": opt})
        self.assertIn("Long window, full text two.", shown)
        self.assertNotIn("Recommended", shown)
        self.assertNotIn("(via", opt.body)

    def test_ambiguous(self):
        self.assertIsNone(resolve(proposal(), reply("either option 1 or option 2")))
        self.assertIsNone(resolve(proposal(), reply("24h or 7d")))

    def test_no_option_named(self):
        self.assertIsNone(resolve(proposal(), reply("Can you explain more about the trade-offs?")))
        self.assertIsNone(resolve(proposal(), reply("option 9")))

    def test_non_owner_ignored(self):
        self.assertIsNone(resolve(proposal(), reply("B", login="stranger", assoc="NONE")))
        self.assertIsNone(resolve(proposal(), reply("B", login=BOT)))

    def test_no_reply(self):
        self.assertIsNone(resolve(proposal()))
        self.assertIsNone(resolve(reply("B")))

    def test_reply_before_proposal_ignored(self):
        self.assertIsNone(resolve(reply("B"), proposal()))

    def test_most_recent_proposal_wins(self):
        newer = decision.format_decision_comment(parse_decision_options(
            "Decision: x\n\n### Option: Alpha\nAlpha text.\n\n### Option: Beta **Recommended**\nBeta text."))
        self.assertEqual(resolve(proposal(), reply("A"), proposal(newer, "2031-02-01"),
                                 reply("B", at="2031-02-02")), "Beta")
        # an answer to an older proposal still counts as the owner's newest answer
        self.assertEqual(resolve(proposal(), reply("A"), proposal(newer, "2031-02-01")), "24h")


class MatchTitleTest(unittest.TestCase):
    OPTS = parse_decision_options(
        "Decision: d\n\n### Option: Repo-local `pnpm` auditConfig.ignoreGhsas\nText.\n\n"
        "### Option: Other **Recommended**\nText two.\n\n### Option: Third\nText three.\n\nVERDICT: OPTIONS").options

    def test_title_minus_backticks_and_recommended(self):
        for text in ("Repo-local pnpm auditConfig.ignoreGhsas", "**Repo-local pnpm auditConfig.ignoreGhsas** (Recommended)",
                     "Option: Repo-local pnpm auditConfig.ignoreGhsas Recommended"):
            self.assertEqual(dr.match_option(text, self.OPTS).name, self.OPTS[0].name, text)


class FleetLoginShapeTest(unittest.TestCase):
    """`gh issue view --json comments` gives the App as `biffo-fleet`; no fleet_bot_login patch here."""

    def test_proposal_by_biffo_fleet_is_found_and_an_option_matched(self):
        from consumer import owner_comments

        comments = [{"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "authorAssociation": "NONE", "body": PROPOSAL_BODY,
                     "createdAt": "2031-01-01T00:00:00Z"},
                    reply("Option: 7d", at="2031-01-02T00:00:00Z")]
        with patch("consumer.owner_comments.fetch_raw_comments", return_value=comments):
            got = owner_comments.item_answers("o/r", 1)
        self.assertEqual([a["option"].name for a in got], ["7d"])
        self.assertIn("Long window, full text two.", owner_comments.OwnerInput([], "", tuple(got)).section())

    def test_owner_blocks_close_ignores_a_newer_biffo_fleet_comment(self):
        from consumer import closure

        comments = [reply("not done, re-queue", at="2031-01-02T00:00:00Z"),
                    {"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "authorAssociation": "NONE", "body": "ack",
                     "createdAt": "2031-01-03T00:00:00Z"}]
        with patch("consumer.owner_comments.fetch_raw_comments", return_value=comments):
            self.assertIsNone(closure.owner_blocks_close("o/r", 1))


if __name__ == "__main__":
    unittest.main()
