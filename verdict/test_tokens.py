import unittest

from verdict.tokens import TOKENS, extract


class ExtractTest(unittest.TestCase):
    def test_finds_a_clean_survives(self):
        self.assertEqual(extract("some reasoning\nVERDICT: SURVIVES"), "SURVIVES")

    def test_does_not_truncate_survives_incomplete(self):
        self.assertEqual(extract("VERDICT: SURVIVES-INCOMPLETE"), "SURVIVES-INCOMPLETE")

    def test_ignores_surrounding_whitespace(self):
        self.assertEqual(extract("  VERDICT: BROKEN  "), "BROKEN")

    def test_only_the_last_matching_line_wins(self):
        text = "VERDICT: BROKEN\nmore reasoning after a false start\nVERDICT: SURVIVES"
        self.assertEqual(extract(text), "SURVIVES")

    def test_a_mention_of_the_word_verdict_mid_sentence_does_not_match(self):
        text = "My verdict here is that this survives, but I won't say the magic words."
        self.assertIsNone(extract(text))

    def test_no_verdict_line_returns_none(self):
        self.assertIsNone(extract("I ran out of turns before concluding."))

    def test_empty_message_returns_none(self):
        self.assertIsNone(extract(""))

    def test_unrecognised_token_does_not_match(self):
        self.assertIsNone(extract("VERDICT: PROBABLY-FINE"))

    def test_every_real_token_is_individually_recognised(self):
        for token in TOKENS:
            with self.subTest(token=token):
                self.assertEqual(extract(f"VERDICT: {token}"), token)


if __name__ == "__main__":
    unittest.main()
