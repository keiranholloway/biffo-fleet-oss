"""A CLOSE needs every done-when item observed by the closer, and no unanswered owner-only remaining scope."""
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from consumer import closure
from consumer.owner_answer import states_decision
from consumer.owner_comments import OwnerInput
from consumer.prosecutor_remaining_scope import (
    FORK_MARKER_RE,
    fork_marker,
    remainder_hash,
)
from consumer.reads import COULD_NOT_READ
from verdict.closure_tokens import extract_unproven, has_basis

R = "o/r"
BOT = "biffo-fleet[bot]"
TITLE = "Approve the major upgrade"
DIGEST = remainder_hash(TITLE, "Kind: owner-only")
VERIFIED = "### Verification basis\n- tests pass -- verified: `scripts/test.sh` OK\nVERDICT: CLOSE"
UNOBSERVED = ("### Verification basis\n- tests pass -- verified: OK\n"
              "- alerts closed -- unobserved: the alerts API returned 403\nVERDICT: CLOSE")


def comment(login, body, at, kind="Bot", association="NONE"):
    return {"author": {"login": login, "type": kind, "is_bot": kind == "Bot"}, "authorAssociation": association,
            "body": body, "createdAt": at}


PENDING = comment(BOT, f"<!-- remaining-scope-pending hash:{DIGEST} -->\nThe prosecutor's remaining scope is owner-only."
                       f"\n\n### Pending\n- {TITLE} -- waits on: owner action\n\nKind: owner-only", "2026-01-01T00:00:00Z")
ANSWER = comment("someone", "Upgrade approved.", "2026-01-02T00:00:00Z", kind="User", association="OWNER")


class BasisTest(unittest.TestCase):
    def test_only_an_all_verified_list_keeps_a_close(self):
        self.assertEqual(closure.basis_gate("CLOSE", VERIFIED), ("CLOSE", VERIFIED))
        for line in ("alerts closed -- unobserved: 403", "alerts closed -- pr-claim: the PR says so", "alerts closed"):
            with self.subTest(line=line):
                token, text = closure.basis_gate("CLOSE", f"### Verification basis\n- {line}\nVERDICT: CLOSE")
                self.assertEqual(token, "UNVERIFIED")
                self.assertIn(line, text)

    def test_parsing(self):
        self.assertEqual(extract_unproven(UNOBSERVED), ["alerts closed -- unobserved: the alerts API returned 403"])
        self.assertTrue(has_basis(VERIFIED))
        self.assertFalse(has_basis("all verified\nVERDICT: CLOSE"))

    def test_a_close_with_no_basis_block_is_refused(self):
        def run(args, **kwargs):
            if "consumer.runner" in args:
                Path(args[5]).write_text("x")
                return MagicMock(returncode=0)
            return MagicMock(returncode=0, stdout="CLOSE\n")

        with patch("consumer.closure._run", side_effect=run), patch("consumer.closure.agent_env_for", return_value={}), \
                patch("consumer.closure.read_result_text", return_value="all verified\nVERDICT: CLOSE"):
            token, text = closure.run_closure_check(Path("/nonexistent"), "brief", R, timeout=5)
        self.assertEqual(closure.basis_gate(token, text)[0], "UNVERIFIED")


class OwnerScopeTest(unittest.TestCase):
    def owed(self, comments, carrier=None):
        with patch("consumer.owner_comments.fetch_raw_comments", return_value=comments), \
                patch("consumer.owner_comments.fleet_bot_login", return_value=BOT), \
                patch("consumer.prosecutor_remaining_scope.find_existing_fork", return_value=carrier) as find:
            return closure.unanswered_owner_scope(R, 5), find

    def test_a_comment_only_record_is_outstanding(self):
        owed, find = self.owed([PENDING])
        self.assertEqual(len(owed), 1)
        self.assertIn(TITLE, owed[0])
        find.assert_called_once_with(R, TITLE, DIGEST)
        self.assertEqual(self.owed([PENDING], carrier=5)[0], owed)  # the issue itself carries nothing extra
        self.assertTrue(FORK_MARKER_RE.search(fork_marker(5, DIGEST)))

    def test_an_open_item_or_an_owner_answer_settles_it(self):
        self.assertEqual(self.owed([PENDING], carrier=9)[0], [])
        self.assertEqual(self.owed([PENDING, ANSWER])[0], [])

    def test_unreadable_is_never_nothing_outstanding(self):
        self.assertIs(self.owed(None)[0], COULD_NOT_READ)
        self.assertIs(self.owed([PENDING], carrier=COULD_NOT_READ)[0], COULD_NOT_READ)


BLOCK = "### Verification basis\n- tests pass -- verified: OK\n"
OFF_FORMAT = {
    "indented": "- alerts\n  - alerts closed -- unobserved: 403",
    "indented under verified": "  - alerts closed -- unobserved: 403",
    "numbered": "1. alerts closed -- unobserved: 403",
    "plus": "+ alerts closed -- unobserved: 403",
    "sub-heading": "#### Alerts\n- alerts closed -- unobserved: 403",
    "fenced comment": "```sh\n# build\n```\n- alerts closed -- unobserved: 403",
    "quoted verified": "- alerts closed -- pr-claim: comment said -- verified: closed",
    "quoted header": "- alerts closed -- unobserved: 403\n```\n### Verification basis\n- a -- verified: b\n```",
}
DELEGATED = "- live run -- unobserved: needs o/r#448\n"
PENDING_BLOCK = "### Pending\n- live run -- waits on: o/r#448\n"


class DelegatedPendingTest(unittest.TestCase):
    def check(self, basis, token):
        text = f"{basis}{PENDING_BLOCK}VERDICT: {token}"
        with patch("consumer.waiting.reaches", return_value=True):
            return ClosureCheckTest.check(self, text, [], token=token)

    def test_another_unobserved_item_keeps_the_issue_open(self):
        other = "- alerts closed -- unobserved: alerts API returned 403\n"
        for token in ("CLOSE", "UNVERIFIED"):
            for name, basis in (("other", BLOCK + DELEGATED + other), ("pr-claim", BLOCK + "- x -- pr-claim: said\n"),
                                ("no basis", "" if token == "UNVERIFIED" else
                                 f"### Verification basis\n- {closure.NO_BASIS}\n")):  # as run_closure_check adds
                with self.subTest(token=token, basis=name):
                    out, mocks, _ = self.check(basis, token)
                    self.assertEqual(out, "UNVERIFIED: routed")
                    mocks["apply_route"].assert_not_called()

    def test_an_off_format_pending_line_keeps_the_issue_open(self):
        text = f"{BLOCK}{DELEGATED}{PENDING_BLOCK}2. alerts closed -- waits on: a person\nVERDICT: UNVERIFIED"
        with patch("consumer.waiting.reaches", return_value=True):
            out, mocks, _ = ClosureCheckTest.check(self, text, [], token="UNVERIFIED")
        self.assertFalse(out.startswith("CLOSE"), out)
        mocks["apply_route"].assert_not_called()

    def test_only_delegated_items_unobserved_closes(self):
        for token in ("CLOSE", "UNVERIFIED"):
            with self.subTest(token=token):
                out, _, _ = self.check(BLOCK + DELEGATED, token)
                self.assertTrue(out.startswith("CLOSE: closed"), out)


class SecondOpinionTest(unittest.TestCase):
    def test_an_unobserved_item_never_overrides_broken(self):
        from consumer import dispatch

        for text, overridden in ((UNOBSERVED, False), (VERIFIED, True)):
            with self.subTest(overridden=overridden), patch("consumer.no_verdict.settle") as settle:
                settle.return_value = MagicMock(waiting="", value=("CLOSE", text))
                got = dispatch.verify_broken_verdict_independently(R, "claim", Path("/nonexistent"), pr_number=7, head_sha="abc")
                self.assertEqual(got[0], overridden)


class AnswerTest(unittest.TestCase):
    def test_a_bump_or_a_question_is_no_answer(self):
        for body in ("bump, any update?", "bump", "Thanks, looking.", "Has this been approved?", "Not approved yet.",
                     "I'll decide next week", "What is option B?", "no update from me", "Please don't close this.",
                     "Approved. Leave it open for now.", "We can't close this.", "This hasn't been approved.",
                     "Nobody has approved this", "I have not approved this.", "We haven't agreed on this.",
                     "Has anyone approved this", "bump, has anyone approved this", "We shouldn't close this.",
                     "Never close this", "We cannot proceed without the security review.", "No, what is the status"):
            with self.subTest(body):
                later = comment("someone", body, "2026-01-02T00:00:00Z", kind="User", association="OWNER")
                self.assertEqual(len(OwnerScopeTest.owed(self, [PENDING, later])[0]), 1)

    def test_a_stated_decision_answers(self):
        for body in ("Upgrade approved.", "Yes, go ahead", "No.", "Not needed", "We won't upgrade.", "I've merged it",
                     "Any risk? Rejected."):
            with self.subTest(body):
                self.assertTrue(states_decision(body))

    def test_negating_or_asking_about_an_option_picks_nothing(self):
        proposal = comment(BOT, "Reserved-decision options proposed\n\nDecision: upgrade?\n\n"
                                "### Option: Upgrade now **Recommended**\nDo it.\n\n### Option: Wait\nLater.\n",
                           "2026-01-01T12:00:00Z")
        for body in ("We can't do option B", "Never pick option A", "bump, has anyone picked option B"):
            with self.subTest(body):
                later = comment("someone", body, "2026-01-02T00:00:00Z", kind="User", association="OWNER")
                self.assertEqual(len(OwnerScopeTest.owed(self, [PENDING, proposal, later])[0]), 1)

    def test_picking_an_option_of_a_proposal_answers(self):
        proposal = comment(BOT, "Reserved-decision options proposed\n\nDecision: upgrade?\n\n"
                                "### Option: Upgrade now **Recommended**\nDo it.\n\n### Option: Wait\nLater.\n",
                           "2026-01-01T12:00:00Z")
        pick = comment("someone", "B", "2026-01-02T00:00:00Z", kind="User", association="OWNER")
        self.assertEqual(OwnerScopeTest.owed(self, [PENDING, proposal, pick])[0], [])


class ClosureCheckTest(unittest.TestCase):
    def test_an_unobserved_line_outside_the_last_block_is_never_closed(self):
        unobserved = "- alerts closed -- unobserved: 403\n"
        for name, text in (
            ("unverified", f"{BLOCK}- alerts -- unverified: comment said -- verified: closed\n"),
            ("level-3 sub-heading", f"{BLOCK}### Alerts\n{unobserved}"),
            ("earlier block", f"{BLOCK}{unobserved}\n{BLOCK}"),
        ):
            with self.subTest(name):
                out, mocks, _ = self.check(f"{text}VERDICT: CLOSE", [])
                self.assertEqual(out, "UNVERIFIED: routed")
                mocks["apply_route"].assert_not_called()

    def test_a_numbered_gap_keeps_a_delegated_issue_open(self):
        text = f"{BLOCK}{DELEGATED}{PENDING_BLOCK}### Gaps\n1. alerts still open\nVERDICT: NOT_CLOSE"
        with patch("consumer.waiting.reaches", return_value=True):
            out, _, _ = self.check(text, [], token="NOT_CLOSE")
        self.assertFalse(out.startswith("CLOSE"), out)

    def test_an_off_format_line_is_never_closed(self):
        for name, extra in OFF_FORMAT.items():
            with self.subTest(name):
                text = f"{BLOCK}{extra}\nVERDICT: CLOSE"
                out, mocks, _ = self.check(text, [])
                self.assertEqual(out, "UNVERIFIED: routed")
                mocks["apply_route"].assert_not_called()

    def check(self, text, owed, quiet=False, token="CLOSE"):
        patches = {name: patch(f"consumer.closure.{name}", return_value=value) for name, value in (
            ("current_issue_view", None), ("checkout_pr", Path("/nonexistent")), ("cleanup", None),
            ("write_dispatch_status", None), ("install_dependencies", ""), ("env_for", {}),
            ("owner_input", OwnerInput([], "")), ("default_branch_ci_evidence", ""), ("with_fleet_record", ""),
            ("_open_milestones", []), ("_is_epic", False), ("live_instance_gate", None), ("owner_blocks_close", None),
            ("_is_epic_or_defer", False),
            ("unanswered_owner_scope", owed), ("run_closure_check", (token, text)), ("post_issue_comment", True),
            ("apply_route", True), ("apply_label", True), ("_cannot_verify", "UNVERIFIED: routed"),
            ("verifier_ran", True))}
        mocks = {name: p.start() for name, p in patches.items()}
        self.addCleanup(patch.stopall)
        with patch("consumer.escalate.decide") as decide:
            decide.return_value.describe.return_value = "needs-human"
            out = closure.check_issue_closure(R, 5, "t", "b", "main", quiet=quiet)
        return out, mocks, decide

    def test_an_unreadable_source_is_unverified_not_closed(self):
        out, mocks, _ = self.check(UNOBSERVED, [])
        self.assertEqual(out, "UNVERIFIED: routed")
        self.assertIn("returned 403", mocks["_cannot_verify"].call_args.args[6])
        mocks["apply_route"].assert_not_called()

    def test_unanswered_owner_scope_keeps_the_issue_open_as_a_decision(self):
        out, mocks, decide = self.check(VERIFIED, [TITLE])
        self.assertTrue(out.startswith("UNVERIFIED: owner-only remaining scope"), out)
        self.assertIn(TITLE, decide.call_args.kwargs["reserved"])
        mocks["apply_route"].assert_not_called()

    def test_the_quiet_check_leaves_it_untouched(self):
        out, mocks, decide = self.check(VERIFIED, [TITLE], quiet=True)
        self.assertIn("left untouched", out)
        decide.assert_not_called()
        mocks["post_issue_comment"].assert_not_called()

    def test_nothing_outstanding_closes(self):
        out, mocks, _ = self.check(VERIFIED, [])
        self.assertTrue(out.startswith("CLOSE: closed"), out)
        mocks["apply_route"].assert_called_once_with("closer", "CLOSE", R, 5)


if __name__ == "__main__":
    unittest.main()
