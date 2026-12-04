import unittest

from verdict.triage_tokens import TOKENS, extract


class ExtractTest(unittest.TestCase):
    def test_finds_ready(self):
        self.assertEqual(extract("checked the checkout\nVERDICT: READY"), "READY")

    def test_finds_not_ready(self):
        self.assertEqual(extract("VERDICT: NOT_READY"), "NOT_READY")

    def test_finds_epic(self):
        self.assertEqual(extract("this is a tracker for several other issues\nVERDICT: EPIC"), "EPIC")

    def test_finds_cross_repo(self):
        self.assertEqual(extract("the fix belongs in owner/other-repo\nVERDICT: CROSS_REPO"), "CROSS_REPO")

    def test_finds_looks_done(self):
        self.assertEqual(extract("the checkout already has this\nVERDICT: LOOKS_DONE"), "LOOKS_DONE")

    def test_only_the_last_matching_line_wins(self):
        text = "VERDICT: NOT_READY\nactually, re-reading it\nVERDICT: READY"
        self.assertEqual(extract(text), "READY")

    def test_no_verdict_line_returns_none(self):
        self.assertIsNone(extract("I ran out of turns."))

    def test_every_real_token_is_individually_recognised(self):
        for token in TOKENS:
            with self.subTest(token=token):
                self.assertEqual(extract(f"VERDICT: {token}"), token)


if __name__ == "__main__":
    unittest.main()
