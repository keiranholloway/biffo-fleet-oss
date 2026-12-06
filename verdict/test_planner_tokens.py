import re
import unittest
from pathlib import Path

from verdict.planner_tokens import TOKENS, extract


class ExtractTest(unittest.TestCase):
    def test_finds_plan(self):
        self.assertEqual(extract("### Milestone: one\nsomething\nVERDICT: PLAN"), "PLAN")

    def test_finds_needs_decision(self):
        self.assertEqual(extract("VERDICT: NEEDS_DECISION"), "NEEDS_DECISION")

    def test_only_the_last_matching_line_wins(self):
        text = "VERDICT: NEEDS_DECISION\nactually, re-reading it\nVERDICT: PLAN"
        self.assertEqual(extract(text), "PLAN")

    def test_no_verdict_line_returns_none(self):
        self.assertIsNone(extract("I ran out of turns."))

    def test_every_real_token_is_individually_recognised(self):
        for token in TOKENS:
            with self.subTest(token=token):
                self.assertEqual(extract(f"VERDICT: {token}"), token)


class BriefStatesTheTokensTest(unittest.TestCase):
    BRIEF = Path(__file__).resolve().parents[1] / ".claude" / "agents" / "planner.md"

    def test_verdict_list_names_every_token(self):
        listed = self.BRIEF.read_text().split("## Your verdict", 1)[1].split("\n## ", 1)[0]
        self.assertEqual(sorted(re.findall(r"^- \*\*`([A-Z_]+)`\*\*", listed, re.MULTILINE)), sorted(TOKENS))

    def test_stated_count_matches(self):
        words = {2: "two", 3: "three", 4: "four", 5: "five", 6: "six", 7: "seven", 8: "eight"}
        self.assertIn(f"exactly one of the {words[len(TOKENS)]} words above", self.BRIEF.read_text())


if __name__ == "__main__":
    unittest.main()
