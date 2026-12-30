"""A `### Blocked by` condition named beside a verification record reaches the closer, and an UNVERIFIED closure check
waits on it: the record is re-formatted, and the block was dropped with the rest of the verifier's message."""
import unittest
from unittest.mock import patch

from consumer import closure, precondition, verify, waiting
from consumer._testing import no_decider
from consumer.live_done_when import record_in
from consumer.owner_comments import OwnerInput
from consumer.test_needs_human import R
from consumer.test_verification_outcomes import CloserBase
from consumer.transition import Item

BLOCKER = ("example-owner/biffo-template", 32)
RECORD = ("<!-- biffo-verification-record v1 -->\n### Verification record\n\n"
          "- [unverifiable] the live run on dev passes\n  - evidence: no scout has run\n")
OPEN = {"state": "open", "labels": [], "is_pr": False}


def said(condition: str) -> str:
    return f"I could not check it.\n\n### Blocked by\nCondition: {condition}\n\n{RECORD}"


class SectionTest(unittest.TestCase):
    def test_every_condition_kind_survives_the_carry(self):
        for text in ("item(o/r#7)", "event(check_suite, 0123456789abcdef)", "check(issue_closed, o/r#7)",
                     "gap: a check primitive"):
            with self.subTest(text=text):
                evidence = "### Blocked by\nCondition: item(a/b#1)\n\n" + RECORD + verify.beside_record(said(text))
                self.assertEqual(precondition.from_verifier_section(evidence + "\n\nCondition: item(a/b#2)"),
                                 precondition.parse_condition_text(text))

    def test_the_sections_do_not_cut_the_record(self):
        text = said("gap: x") + "\n### Missing capability\nbrowser: the page"
        posted = RECORD + verify.beside_record(text)
        self.assertEqual(record_in(posted, reject_cut=True), record_in(RECORD))

    def test_no_block_adds_nothing_and_an_out_of_scope_block_is_not_one(self):
        self.assertEqual(verify.beside_record(RECORD), "")
        self.assertEqual(verify.beside_record("### Out-of-scope blocker\nsomething\n" + RECORD), "")
        self.assertIsNone(precondition.from_verifier_section("### Blocked by\nCondition: gap: x"))


class VerifierHandOffTest(unittest.TestCase):
    """Both lanes post the condition with the record and hand it to the closer."""

    def setUp(self):
        for target, value in (
            ("consumer.verify.fetch_issue", {"title": "T", "body": "## Done when\n- the page works live on dev\n"}),
            ("consumer.verify.fetch_raw_comments", []), ("consumer.verify.checkout_pr", "/nonexistent"),
            ("consumer.verify.write_dispatch_status", None), ("consumer.verify.install_dependencies", ""),
            ("consumer.verify.env_for", {}), ("consumer.verify.cleanup", None),
            ("consumer.verify.owner_input", OwnerInput([], "")), ("consumer.verify.core_state_note", ""),
            ("consumer.verify.delivery_gate", None),
            ("consumer.verify.run_verifier", (RECORD, said("gap: a check primitive"))),
        ):
            patch(target, return_value=value).start()
        self.post = patch("consumer.verify.post_issue_comment", return_value=True).start()
        self.closer = patch("consumer.verify.check_issue_closure", return_value="UNVERIFIED: x").start()
        self.addCleanup(patch.stopall)

    def assert_carried(self):
        for text in (self.post.call_args.args[2], self.closer.call_args.kwargs["extra_evidence"]):
            self.assertEqual(precondition.from_verifier_section(text),
                             precondition.Condition("gap", "a check primitive"))

    def test_after_a_merged_pr(self):
        verify.verify_from_merged_pr("o/r", 9, "Refs #5", "main")
        self.assert_carried()

    def test_for_a_live_issue(self):
        verify.verify_live_issue("o/r", 5, "T", "## Done when\n- the page works live on dev\n", "main")
        self.assert_carried()


@no_decider
class CloserWaitsTest(CloserBase):
    def setUp(self):
        super().setUp()
        self.wait = patch("consumer.waiting.wait_on", return_value=True).start()
        self.timed = patch("consumer.waiting.wait_until", return_value=True).start()
        self.read = patch("consumer.waiting.read_target", return_value=OPEN).start()
        patch("consumer.waiting.fleet_fix_pending", return_value=False).start()
        self.filed = patch("consumer.precondition._file_gap", return_value=900).start()

    def unverified(self, condition: str, closer_says: str = "Nothing observed it.\nVERDICT: UNVERIFIED") -> str:
        return self.close(closer_says, evidence=RECORD + verify.beside_record(said(condition)))

    def assert_waits(self, targets, **kw):
        self.assertEqual(self.wait.call_args.args, (Item(R, 5), targets, waiting.CLOSER_PENDING_REASON))
        self.assertEqual({k: v for k, v in self.wait.call_args.kwargs.items() if k != "on_refusal"}, kw)
        self.timed.assert_not_called()
        self.assertNotIn("needs-human", self.states(Item(R, 5)))

    def test_an_open_item(self):
        out = self.unverified("item(example-owner/biffo-template#32)")
        self.assert_waits([BLOCKER], until_closed=True)
        self.assertIn("waiting on example-owner/biffo-template#32", out)
        self.assertEqual(closure.PENDING_COMMENT_MARKER in self.posted[-1], True)

    def test_a_gap_is_filed_and_waited_on(self):
        from consumer.capability_gap import FLEET_REPO

        self.unverified("gap: a check primitive")
        self.assertEqual(self.filed.call_args.args[1], "FLEET FAULT (Standard): a check primitive")
        self.assert_waits([(FLEET_REPO, 900)], until_closed=True)

    def test_a_check(self):
        self.unverified("check(issue_closed, o/r#7)")
        self.assert_waits([], checks=[("issue_closed", ("o/r#7",))])

    def test_the_closers_own_block_is_read_too(self):
        self.close("### Blocked by\nCondition: item(example-owner/biffo-template#32)\n\nVERDICT: UNVERIFIED",
                   evidence=RECORD)
        self.assert_waits([BLOCKER], until_closed=True)

    def test_a_closed_item_is_not_waited_on(self):
        self.read.return_value = {"state": "closed", "labels": [], "is_pr": False}
        self.unverified("item(example-owner/biffo-template#32)")
        self.wait.assert_not_called()
        self.timed.assert_called_once()

    def test_a_refused_wait_routes_as_without_a_condition(self):
        self.wait.side_effect = lambda *a, on_refusal=None, **k: on_refusal("already met") or False
        self.unverified("check(issue_closed, o/r#7)")
        self.timed.assert_called_once()

    def test_a_close_ignores_it(self):
        with patch("consumer.closure.apply_route", return_value=True), \
                patch("consumer.closure.apply_label", return_value=True):
            self.close("All met.\nVERDICT: CLOSE", evidence=RECORD.replace("[unverifiable]", "[pass]")
                       + verify.beside_record(said("gap: x")))
        self.wait.assert_not_called()
        self.filed.assert_not_called()


if __name__ == "__main__":
    unittest.main()
