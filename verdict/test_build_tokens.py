import re
import unittest
from pathlib import Path

from verdict.build_tokens import TOKENS, extract


class ExtractTest(unittest.TestCase):
    def test_finds_fixed(self):
        self.assertEqual(extract("changed the file\nVERDICT: FIXED"), "FIXED")

    def test_finds_could_not_fix(self):
        self.assertEqual(extract("VERDICT: COULD_NOT_FIX"), "COULD_NOT_FIX")

    def test_only_the_last_matching_line_wins(self):
        text = "VERDICT: COULD_NOT_FIX\nactually let me try again\nVERDICT: FIXED"
        self.assertEqual(extract(text), "FIXED")

    def test_no_verdict_line_returns_none(self):
        self.assertIsNone(extract("I ran out of turns."))

    def test_every_real_token_is_individually_recognised(self):
        for token in TOKENS:
            with self.subTest(token=token):
                self.assertEqual(extract(f"VERDICT: {token}"), token)


class BriefStatesTheTokensTest(unittest.TestCase):
    BRIEF = Path(__file__).resolve().parents[1] / ".claude" / "agents" / "builder.md"

    def test_verdict_list_names_every_token(self):
        listed = self.BRIEF.read_text().split("## Your verdict", 1)[1].split("\n## ", 1)[0]
        self.assertEqual(sorted(re.findall(r"^- \*\*`([A-Z_]+)`\*\*", listed, re.MULTILINE)), sorted(TOKENS))


if __name__ == "__main__":
    unittest.main()
