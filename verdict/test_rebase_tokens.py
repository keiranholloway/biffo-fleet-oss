import unittest

from verdict.rebase_tokens import TOKENS, extract


class ExtractTest(unittest.TestCase):
    def test_finds_resolved(self):
        self.assertEqual(extract("merged both sides\nVERDICT: RESOLVED"), "RESOLVED")

    def test_finds_could_not_resolve(self):
        self.assertEqual(extract("VERDICT: COULD_NOT_RESOLVE"), "COULD_NOT_RESOLVE")

    def test_only_the_last_matching_line_wins(self):
        text = "VERDICT: COULD_NOT_RESOLVE\nactually I see it now\nVERDICT: RESOLVED"
        self.assertEqual(extract(text), "RESOLVED")

    def test_no_verdict_line_returns_none(self):
        self.assertIsNone(extract("I ran out of turns."))

    def test_every_real_token_is_individually_recognised(self):
        for token in TOKENS:
            with self.subTest(token=token):
                self.assertEqual(extract(f"VERDICT: {token}"), token)


if __name__ == "__main__":
    unittest.main()
