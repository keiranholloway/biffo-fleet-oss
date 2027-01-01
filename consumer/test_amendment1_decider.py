"""ADR-0020 Amendment 1 in the decider: a closed blocker is dispatched, the withdrawn options are never posted,
a spent budget and a met closer wait are not parked, and a missing input another item covers is waited on."""
import ast
import unittest
from pathlib import Path
from unittest.mock import patch

from consumer import run_item
from consumer import closure, escalate, precondition, waiting
from consumer._testing import row_comments
from consumer.test_precondition import Base
from consumer.transition import Item

ROOT = Path(__file__).resolve().parent
R = "o/r"
WITHDRAWN = ("Run the step again", "Re-run", "Keep waiting 48h", "Close as not needed", "Change the plan", "Close it")
# The decision option sets the fleet may post (ADR-0020 Amendment 1: A1.3 and A1.5). The decider's own options are
# free text from the decider agent and are not enumerated here.
ALLOWED_OPTION_SETS = (frozenset({"Redesign", "Close"}), frozenset({"Redo", "Wait on", "Close"}))
# Owner answers already given under the withdrawn options keep working in these files until no open item carries them.
LEGACY_HANDLERS = {"stall.py", "owner_comments.py", "poll.py", "precondition.py"}


class ClosedBlockerTest(Base):
    def test_startup_reroute_dispatches_an_item_whose_blocker_closed_and_posts_no_decision(self):
        self.rec = {"failure": {"agent": "implementer", "outcome": "ERROR", "cause": "x",
                                "detail": "Blocked by example-owner/biffo-fleet#125, which is still open"}}
        rows = [{"number": 126, "comments": [{"body": "Needs a person: **implementer ERROR: x**"}]}]
        calls = []
        with row_comments(rows), patch("consumer.waiting._gh_json", side_effect=lambda r, a: rows if a[0] == "issue" else []), \
                patch("consumer.waiting.read_target", return_value={"state": "closed", "labels": [], "is_pr": False}), \
                patch("consumer.waiting.is_met", return_value=True), \
                patch("consumer.transition.transition", side_effect=lambda i, s: calls.append(s) or True):
            out = precondition.reroute_needs_human([R])
        self.assertEqual(calls, ["ready"])
        self.assertIn("closed", out[R][0])
        self.assertEqual(self.comments, [])
        self.assertEqual(self.rec["stall"]["released_blockers"], ["example-owner/biffo-fleet#125"])

    def test_the_same_closed_blocker_releases_an_item_once(self):
        self.rec = {"stall": {"released_blockers": ["o/other#9"]}}
        with patch("consumer.waiting.read_target", return_value={"state": "closed", "labels": [], "is_pr": False}), \
                patch("consumer.waiting.is_met", return_value=True):
            self.assertIsNone(precondition.release_closed_blocker(
                Item(R, 5), "x", None, "", "it is blocked by o/other#9, still open"))

    def test_an_item_parked_with_the_withdrawn_options_is_released_when_its_blocker_closed(self):
        self.rec = {"failure": {"agent": "implementer", "outcome": "ERROR", "cause": "x",
                                "detail": "waiting for o/other#9 to close"}}
        legacy = "Needs a person: **implementer ERROR: x**\n\n### Option: Run the step again **Recommended**\nx"
        rows = [{"number": 5, "comments": [{"body": legacy}]}]
        calls = []
        with row_comments(rows), patch("consumer.waiting._gh_json", side_effect=lambda r, a: rows if a[0] == "issue" else []), \
                patch("consumer.waiting.read_target", return_value={"state": "closed", "labels": [], "is_pr": False}), \
                patch("consumer.waiting.is_met", return_value=True), \
                patch("consumer.transition.transition", side_effect=lambda i, s: calls.append(s) or True):
            precondition.reroute_needs_human([R])
        self.assertEqual(calls, ["ready"])
        self.assertEqual(self.comments, [])


class WithdrawnOptionsTest(unittest.TestCase):
    def test_failure_decision_offers_only_an_allowed_set(self):
        names = frozenset(o.name for o in escalate.failure_decision("a failure").options)
        self.assertIn(names, ALLOWED_OPTION_SETS)

    def test_no_code_path_posts_a_withdrawn_option(self):
        offenders = []
        for path in sorted(ROOT.rglob("*.py")):
            if path.name.startswith("test_") or path.name in LEGACY_HANDLERS:
                continue
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    offenders += [f"{path.name}: {w!r}" for w in WITHDRAWN if node.value.strip() == w]
        self.assertEqual(offenders, [])

    def test_the_stall_comment_carries_no_options(self):
        from consumer import stall

        body = stall._comment({"rec": {"targets": [("o/r", 1)]}}, 2, {}, 3600.0, "o/r#1 was closed as not planned")
        self.assertNotIn("### Option:", body)


class SpentBudgetTest(unittest.TestCase):
    def test_exhaustion_never_writes_needs_human(self):
        writes, states = [], []
        rec = {"targets": [], "reason": waiting.CLOSER_PENDING_REASON, "timed_rechecks": waiting.MAX_TIMED_RECHECKS,
               "recheck_at": 1.0}
        with patch("consumer.waiting.find_record", return_value=(1, rec)), \
                patch("consumer.waiting._write_record", side_effect=lambda *a, **k: writes.append(k) or True), \
                patch("consumer.waiting._ensure_waiting_label"), \
                patch("consumer.waiting.transition", side_effect=lambda i, s: states.append(s) or True):
            self.assertFalse(waiting.wait_until(Item(R, 5)))
            self.assertTrue(waiting.hold_spent_timed_wait(Item(R, 5)))
        self.assertEqual(states, ["waiting"])
        self.assertNotIn("recheck_at", writes[0])
        self.assertTrue(writes[0]["stall"]["timed_exhausted"])

    def test_a_spent_wait_does_not_run_the_closer_again_at_the_check_pass(self):
        rec = {"targets": [], "reason": waiting.CLOSER_PENDING_REASON, "stall": {"timed_exhausted": True}}
        with patch("consumer.waiting.current_issue_view", return_value=(False, {"waiting"})), \
                patch("consumer.waiting.find_record", return_value=(1, rec)), \
                patch("consumer.closure.recheck_closure") as closer:
            out = waiting.recheck(Item(R, 5))
        closer.assert_not_called()
        self.assertIn("next dispatch", out)

    def test_the_next_dispatch_in_the_repo_runs_the_closer_once(self):
        rec = {"targets": [], "reason": waiting.CLOSER_PENDING_REASON, "stall": {"timed_exhausted": True, "shown_at": 1.0}}
        with patch("consumer.waiting._open_waiting", return_value=[(5, []), (6, [])]), \
                patch("consumer.waiting.find_record", return_value=(1, rec)), \
                patch("consumer.waiting._write_record", return_value=True) as write, \
                patch("consumer.waiting._next_step", side_effect=lambda i, r, step: step()), \
                patch("consumer.waiting.current_issue_labels", return_value={"waiting"}), \
                patch("consumer.closure.recheck_closure", return_value="CLOSE") as closer:
            out = waiting.wake_spent_waits(R, exclude=6)
        closer.assert_called_once_with(R, 5, trigger=run_item.TIMED_RECHECK)
        self.assertNotIn("stall", write.call_args.kwargs)
        self.assertEqual(len(out), 1)


class MetConditionRefusedTest(unittest.TestCase):
    def test_a_closer_wait_on_a_condition_already_met_is_refused_when_written(self):
        refusals = []
        check = ("delivered", (R, "a" * 40))
        with patch("consumer.waiting.load_enabled_repos", return_value=[R]), \
                patch("consumer.waiting._gh", return_value=None), \
                patch("consumer.waiting._runnable_checks", side_effect=lambda c: (c, False, "")), \
                patch("consumer.waiting._validate_checks"), patch("consumer.waiting._validate"), \
                patch("consumer.waiting._never_met", return_value=""), \
                patch("consumer.waiting.check_met", return_value=True), \
                patch("consumer.waiting._write_record", return_value=True) as write:
            ok = waiting.wait_on(Item(R, 850), [], waiting.CLOSER_PENDING_REASON, checks=[check],
                                 on_refusal=refusals.append)
        self.assertFalse(ok)
        write.assert_not_called()
        self.assertIn("already met", refusals[0])

    def test_a_condition_not_met_yet_is_still_recorded(self):
        check = ("delivered", (R, "a" * 40))
        with patch("consumer.waiting.load_enabled_repos", return_value=[R]), \
                patch("consumer.waiting._gh", return_value=None), \
                patch("consumer.waiting._runnable_checks", side_effect=lambda c: (c, False, "")), \
                patch("consumer.waiting._validate_checks"), patch("consumer.waiting._validate"), \
                patch("consumer.waiting._never_met", return_value=""), \
                patch("consumer.waiting.check_met", return_value=False), \
                patch("consumer.waiting.find_record", return_value=(None, None)), \
                patch("consumer.waiting._ensure_waiting_label"), patch("consumer.waiting.transition", return_value=True), \
                patch("consumer.waiting._write_record", return_value=True) as write:
            self.assertTrue(waiting.wait_on(Item(R, 850), [], waiting.CLOSER_PENDING_REASON, checks=[check]))
        write.assert_called_once()


class CoveredInputTest(unittest.TestCase):
    def test_a_closer_unverified_naming_an_input_an_open_item_covers_waits_on_that_item(self):
        from consumer.abilities import Missing

        missing = Missing("cross-account-read", "read the other account's data using the Google variables", "x")
        issues = [{"number": 143, "title": "Owner action: set the Google variables",
                   "body": "The Google variables are needed to read the other account's data.",
                   "author": {"login": "example-owner"}},
                  {"number": 9, "title": "Unrelated", "body": "nothing"}]
        with patch("consumer.waiting._gh_json", return_value=issues), \
                patch("consumer.waiting.wait_on", return_value=True) as wait, \
                patch("consumer.closure.post_issue_comment") as post:
            out = closure._wait_on_covering_item(R, 127, "UNVERIFIED", missing, "closer text")
        self.assertEqual(wait.call_args.args[:3], (Item(R, 127), ["o/r#143"], waiting.CLOSER_PENDING_REASON))
        self.assertIn("o/r#143", out)
        post.assert_called_once()

    def test_no_covering_item_routes_as_before(self):
        from consumer.abilities import Missing

        missing = Missing("cross-account-read", "read the other account's data using the Google variables", "x")
        with patch("consumer.waiting._gh_json", return_value=[{"number": 9, "title": "Unrelated", "body": "nothing"}]), \
                patch("consumer.waiting.wait_on") as wait:
            self.assertIsNone(closure._wait_on_covering_item(R, 127, "UNVERIFIED", missing, "t"))
        wait.assert_not_called()


if __name__ == "__main__":
    unittest.main()
