import unittest

from verdict.closure_tokens import TOKENS, extract


class ExtractTest(unittest.TestCase):
    def test_finds_a_clean_close(self):
        self.assertEqual(extract("everything checked out\nVERDICT: CLOSE"), "CLOSE")

    def test_finds_not_close(self):
        self.assertEqual(extract("VERDICT: NOT_CLOSE"), "NOT_CLOSE")

    def test_finds_unverified(self):
        self.assertEqual(extract("VERDICT: UNVERIFIED"), "UNVERIFIED")

    def test_not_close_is_not_truncated_to_close(self):
        # NOT_CLOSE does not start with CLOSE, so there's no prefix-collision risk like
        # SURVIVES/SURVIVES-INCOMPLETE had -- pinned as a real test anyway, not assumed.
        self.assertEqual(extract("VERDICT: NOT_CLOSE"), "NOT_CLOSE")

    def test_only_the_last_matching_line_wins(self):
        text = "VERDICT: NOT_CLOSE\nmore reasoning after a false start\nVERDICT: CLOSE"
        self.assertEqual(extract(text), "CLOSE")

    def test_no_verdict_line_returns_none(self):
        self.assertIsNone(extract("I could not reach a conclusion."))

    def test_unrecognised_token_does_not_match(self):
        self.assertIsNone(extract("VERDICT: PROBABLY_DONE"))

    def test_every_real_token_is_individually_recognised(self):
        for token in TOKENS:
            with self.subTest(token=token):
                self.assertEqual(extract(f"VERDICT: {token}"), token)


if __name__ == "__main__":
    unittest.main()


class ExtractPendingTest(unittest.TestCase):
    def test_parses_items_and_targets(self):
        from verdict.closure_tokens import extract_pending, pending_issue_target
        msg = "reasoning\n### Pending\n- live sweep -- waits on: biffo-template#31\n- deploy -- waits on: the next deploy\n\nVERDICT: NOT_CLOSE"
        self.assertEqual(extract_pending(msg), [("live sweep", "biffo-template#31"), ("deploy", "the next deploy")])
        self.assertEqual(pending_issue_target("biffo-template#31"), "biffo-template#31")
        self.assertEqual(pending_issue_target("#5"), "#5")
        self.assertIsNone(pending_issue_target("the next deploy"))
        self.assertEqual(pending_issue_target("the fix in o/r#12 merging"), "o/r#12")
        self.assertIsNone(pending_issue_target("o/r#12 and o/s#3"))
        self.assertIsNone(pending_issue_target("workflow_succeeded(o/r, ci.yml, abc1234)"))

    def test_em_and_en_dash_bullets_parse(self):
        from verdict.closure_tokens import extract_in_repo_work, extract_pending
        text = "### Pending\n- run \u2014 waits on: o/r#5\n- b \u2013 waits on: x\n- c \u2014 needs work in this repo: y\n"
        self.assertEqual(extract_pending(text), [("run", "o/r#5"), ("b", "x")])
        self.assertEqual(extract_in_repo_work(text), ["c -- y"])

    def test_absent_block_is_none(self):
        from verdict.closure_tokens import extract_pending
        self.assertIsNone(extract_pending("VERDICT: NOT_CLOSE"))

    def test_malformed_blocks_are_treated_as_absent(self):
        from verdict.closure_tokens import extract_pending
        self.assertIsNone(extract_pending("### Pending\n\nVERDICT: NOT_CLOSE"))
        self.assertIsNone(extract_pending("### Pending\n- item with no target\nVERDICT: NOT_CLOSE"))
        self.assertIsNone(extract_pending("### Pending\n- a\nsome prose\nVERDICT: NOT_CLOSE"))

    def test_malformed_bullet_keeps_well_formed_ones(self):
        from verdict.closure_tokens import extract_pending, extract_pending_unparsed
        from consumer.closure import format_pending_comment, parse_pending_check
        sha = "4724daac8a67629006f337fbd9c948a78af02ed1"
        text = ("### Pending\n- Delivery of 4724daa (PR #233) to dev \u2014 waits on: "
                f"delivered(example-owner/biffo-plugin-idea-scout, {sha})\n"
                "- Live founder scout \u2026 \u2014 needs the owner's explicit approval on this issue, and the delivery above first.\n"
                "\nVERDICT: NOT_CLOSE")
        got = extract_pending(text)
        self.assertEqual(len(got), 1)
        self.assertEqual(parse_pending_check(got[0][1]),
                         ("delivered", ("example-owner/biffo-plugin-idea-scout", sha)))
        self.assertEqual(len(extract_pending_unparsed(text)), 1)
        self.assertIn("Not parsed", format_pending_comment("NOT_CLOSE", got, text))


class OwnerChoiceTest(unittest.TestCase):
    def test_owner_choice_bullets_are_found_among_the_unparsed(self):
        from verdict.closure_tokens import extract_owner_choices
        text = ("### Pending\n- a -- waits on: #3\n- scout -- needs the owner's explicit approval on this issue.\n"
                "- no target\nVERDICT: UNVERIFIED")
        self.assertEqual(extract_owner_choices(text), ["- scout -- needs the owner's explicit approval on this issue."])
        self.assertEqual(extract_owner_choices("### Pending\n- no target\nVERDICT: UNVERIFIED"), [])
