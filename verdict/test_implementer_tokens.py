import re
import unittest
from pathlib import Path

from verdict.implementer_tokens import TOKENS, extract


class ExtractTest(unittest.TestCase):
    def test_finds_done(self):
        self.assertEqual(extract("implemented and verified\nVERDICT: DONE"), "DONE")

    def test_finds_could_not_complete(self):
        self.assertEqual(extract("VERDICT: COULD_NOT_COMPLETE"), "COULD_NOT_COMPLETE")

    def test_new_tokens_not_truncated_to_done(self):
        self.assertEqual(extract("VERDICT: DONE_PENDING_POST_MERGE"), "DONE_PENDING_POST_MERGE")
        self.assertEqual(extract("VERDICT: ALREADY_DONE"), "ALREADY_DONE")

    def test_only_the_last_matching_line_wins(self):
        text = "VERDICT: COULD_NOT_COMPLETE\nactually got it working\nVERDICT: DONE"
        self.assertEqual(extract(text), "DONE")

    def test_no_verdict_line_returns_none(self):
        self.assertIsNone(extract("I ran out of turns."))

    def test_every_real_token_is_individually_recognised(self):
        for token in TOKENS:
            with self.subTest(token=token):
                self.assertEqual(extract(f"VERDICT: {token}"), token)


class BriefStatesTheTokensTest(unittest.TestCase):
    BRIEF = Path(__file__).resolve().parents[1] / ".claude" / "agents" / "implementer.md"

    def test_verdict_list_names_every_token(self):
        listed = self.BRIEF.read_text().split("## Your verdict", 1)[1].split("\n## ", 1)[0]
        self.assertEqual(sorted(re.findall(r"^- \*\*`([A-Z_]+)`\*\*", listed, re.MULTILINE)), sorted(TOKENS))


if __name__ == "__main__":
    unittest.main()
