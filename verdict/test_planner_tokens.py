import unittest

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


if __name__ == "__main__":
    unittest.main()
