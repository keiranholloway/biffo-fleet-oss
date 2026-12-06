"""ADR-0020 path 4: one owner_input(item) feeds every agent brief (S9: a held PR's owner comment reaches the rebaser)."""
import ast
import unittest
from pathlib import Path
from unittest.mock import patch

from consumer import owner_comments, rebase
from consumer.transition import Item


def comment(body, created, login="example-owner"):
    return {"author": {"login": login}, "authorAssociation": "OWNER", "body": body, "createdAt": created}


COMMENTS = {
    ("o/r", 7): [comment("issue-side answer", "2031-10-01T00:00:00Z")],
    ("o/r", 9): [comment("Keep the new column; drop the old index.", "2031-10-02T00:00:00Z"),
                 comment("fleet noise", "2031-10-02T01:00:00Z", login="example-fleet-bot")],
}


def fake_fetch(repo, n, **_):
    return [c for c in COMMENTS.get((repo, n), []) if c["author"]["login"] != "example-fleet-bot"]


class OwnerInputTest(unittest.TestCase):
    def setUp(self):
        for p in (patch("consumer.owner_comments.fetch_raw_comments", return_value=[]),
                  patch("consumer.owner_comments._filed_from", return_value=None)):
            p.start()
            self.addCleanup(p.stop)

    def test_issue_includes_comments_on_its_linked_prs_oldest_first(self):
        with patch("consumer.owner_comments._linked_prs", return_value=[9]), \
                patch("consumer.owner_comments.fetch_owner_comments", side_effect=fake_fetch), \
                patch("consumer.waiting.find_record", return_value=(1, {"reason": "fleet gap: x"})):
            got = owner_comments.owner_input(Item("o/r", 7))
        self.assertEqual([c["body"] for c in got.comments],
                         ["issue-side answer", "Keep the new column; drop the old index."])
        self.assertEqual(got.reason, "fleet gap: x")
        self.assertIn("fleet gap: x", got.section())

    def test_pr_includes_comments_on_its_issue(self):
        with patch("consumer.owner_comments._issue_of_pr", return_value=7), \
                patch("consumer.owner_comments.fetch_owner_comments", side_effect=fake_fetch), \
                patch("consumer.waiting.find_record", return_value=(None, None)):
            got = owner_comments.owner_input(Item("o/r", 9, "pr"))
        self.assertEqual(len(got.comments), 2)

    def test_nothing_to_say_is_an_empty_section(self):
        with patch("consumer.owner_comments._linked_prs", return_value=[]), \
                patch("consumer.owner_comments.fetch_owner_comments", return_value=[]), \
                patch("consumer.waiting.find_record", return_value=(None, None)):
            self.assertEqual(owner_comments.owner_input(Item("o/r", 7)).section(), "")


class RebaserBriefTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.owner_comments.fetch_raw_comments", return_value=[])
        p.start()
        self.addCleanup(p.stop)

    def test_owner_comment_on_a_held_pr_reaches_the_rebaser_brief(self):
        with patch("consumer.owner_comments._issue_of_pr", return_value=None), \
                patch("consumer.owner_comments.fetch_owner_comments", side_effect=fake_fetch), \
                patch("consumer.waiting.find_record", return_value=(None, None)):
            section = rebase.pr_owner_input_section("o/r", 9)
            brief = rebase.build_rebase_brief("t", ["a.py"], Path("/w"), "", section)
        self.assertIn("Keep the new column; drop the old index.", brief)
        self.assertNotIn("fleet noise", brief)


class EveryBriefBuilderUsesOwnerInputTest(unittest.TestCase):
    def test_no_module_fetches_owner_comments_itself(self):
        root = Path(__file__).parent
        allowed = {"owner_comments.py", "approval_trailers.py"}
        for path in sorted(root.glob("*.py")):
            if path.name.startswith("test_") or path.name in allowed:
                continue
            tree = ast.parse(path.read_text())
            for node in ast.walk(tree):
                name = getattr(node, "id", None) or getattr(node, "attr", None)
                self.assertNotIn(name, ("fetch_owner_comments", "format_owner_comments_section"), path.name)

    def test_every_brief_builder_module_calls_owner_input(self):
        root = Path(__file__).parent
        for mod in ("implement", "triage", "closure", "verify", "decision", "epic", "dispatch"):
            self.assertIn("owner_input(", (root / f"{mod}.py").read_text(), mod)
        for mod in ("rebase", "build"):
            self.assertIn("pr_owner_input_section(", (root / f"{mod}.py").read_text(), mod)


if __name__ == "__main__":
    unittest.main()
