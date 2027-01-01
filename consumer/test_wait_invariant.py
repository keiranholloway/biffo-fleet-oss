"""The wait invariant (ADR-0020): an item is never left `waiting` on a condition that cannot resolve."""
import time
import unittest
from unittest.mock import patch

from consumer import run_item
from consumer import waiting
from consumer.transition import Item

ITEM = Item("o/r", 7)
# Three malformed conditions, verbatim.
PLACEHOLDER = "check(issue_closed, example-org/biffo-fleet-v2#<this issue number>)"
NO_REPO_NO_SHA = "check(workflow_succeeded, deploy-app.yml)"
UNKNOWN_REPO = "check(workflow_succeeded, unknown, Deploy, <sha>)"


def record_comment(*conditions):
    return {"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "user": {"login": "biffo-fleet[bot]"},
            "body": '<!-- fleet-record {"conditions": [%s], "reason": "waiting"} -->'
            % ", ".join('"%s"' % c for c in conditions)}


class ValidateChecksTest(unittest.TestCase):
    def test_rejects_each_malformed_condition(self):
        for text in (PLACEHOLDER, NO_REPO_NO_SHA, UNKNOWN_REPO):
            check = waiting._parse_check(text)
            with patch("consumer.waiting._gh", return_value=None), self.assertRaises(waiting._Invalid, msg=text):
                waiting._validate_checks([check])

    def test_each_rejected_condition_stalls_the_item(self):
        for text in (PLACEHOLDER, NO_REPO_NO_SHA, UNKNOWN_REPO):
            with patch("consumer.waiting.load_enabled_repos", return_value=["o/r"]), \
                    patch("consumer.waiting._gh", return_value=None), \
                    patch("consumer.waiting.find_record", return_value=(None, None)), \
                    patch("consumer.waiting._write_record") as write, \
                    patch("consumer.waiting.transition") as tr, \
                    patch("consumer.retry.fault") as decide:
                self.assertFalse(waiting.wait_on(ITEM, [], "why", checks=[waiting._parse_check(text)]))
            write.assert_not_called()
            tr.assert_not_called()  # never `waiting`
            decide.assert_called_once()  # the refusal waits on the fleet's fault gap (retry.fault), never needs-human

    def test_well_formed_arguments_pass(self):
        with patch("consumer.waiting._gh", return_value=None), patch("consumer.checks.workflow_lookup", return_value=("ok", "d.yml")):
            waiting._validate_checks([("workflow_succeeded", ("o/r", "deploy-app.yml", "abc1234")),
                                      ("issue_closed", ("o/r#5",)), ("release_published", ("o/r", "core-v1"))])

    def test_a_repo_that_does_not_exist_is_rejected(self):
        gone = type("R", (), {"returncode": 1, "stdout": "", "stderr": "gh: Not Found (HTTP 404)"})()
        with patch("consumer.waiting._gh", return_value=gone), self.assertRaises(waiting._Invalid):
            waiting._validate_checks([("tag_exists", ("o/nope", "v1"))])


class UnknownTooLongTest(unittest.TestCase):
    CHECK = ("issue_closed", ("o/r#9",))

    def _recheck(self, unknown):
        body = waiting.format_record([], "why", checks=[self.CHECK], unknown=unknown)
        with patch("consumer.waiting.find_record", return_value=(1, waiting.parse_record(body))), \
                patch("consumer.waiting.current_issue_view", return_value=(False, {"waiting"})), \
                patch("consumer.waiting.transition", return_value=True) as tr, \
                patch("consumer.waiting._clear"), patch("consumer.escalate.transition", tr), \
                patch("consumer.escalate._post", return_value=True) as post, \
                patch("consumer.waiting.update_record", return_value=True) as upd, \
                patch("consumer.checks.issue_closed", return_value={"ok": False, "evidence": "error: ValueError: bad ref"}):
            return waiting.recheck(ITEM), tr, post, upd

    def test_unknown_for_over_two_hours_goes_to_needs_human_naming_check_and_error(self):
        out, tr, post, _ = self._recheck({"since": time.time() - 3 * 3600, "error": "x"})
        tr.assert_called_once_with(ITEM, "needs-human")
        self.assertIn("check(issue_closed, o/r#9)", post.call_args.args[1])
        self.assertIn("bad ref", post.call_args.args[1])
        self.assertNotIn("### Option:", post.call_args.args[1])
        self.assertEqual(out, "needs-human: a check could not be evaluated")

    def test_the_first_unknown_pass_starts_the_clock_and_keeps_waiting(self):
        out, tr, _, upd = self._recheck(None)
        tr.assert_not_called()
        self.assertIn("since", upd.call_args.kwargs["unknown"])
        self.assertTrue(out.startswith("still waiting"))

    def test_under_two_hours_keeps_waiting(self):
        out, tr, _, _ = self._recheck({"since": time.time() - 3600, "error": "x"})
        tr.assert_not_called()
        self.assertTrue(out.startswith("still waiting"))

    def test_record_round_trip(self):
        rec = waiting.parse_record(waiting.format_record([], "w", checks=[self.CHECK], unknown={"since": 1.5, "error": "e"}))
        self.assertEqual(rec["unknown"], {"since": 1.5, "error": "e"})


class StartupRevalidationTest(unittest.TestCase):
    COMMENTS = {  # fleet-record comments as the fleet wrote them (malformed instances, and a valid item wait)
        1: [],  # no record at all
        2: [record_comment(PLACEHOLDER)],
        3: [record_comment("item(o/r#9)")],
        4: [record_comment()],  # the old empty owner-action record: no condition
    }

    def test_moves_the_invalid_to_needs_human_and_leaves_the_valid_wait(self):
        def find(item):
            return None, waiting.record_from_comments(self.COMMENTS[item.number])

        refused = []
        with patch("consumer.waiting.load_enabled_repos", return_value=["o/r"]), \
                patch("consumer.waiting._open_waiting", return_value=[(n, []) for n in self.COMMENTS]), \
                patch("consumer.waiting.find_record", side_effect=find), \
                patch("consumer.waiting._gh", return_value=None), \
                patch("consumer.waiting._refuse", side_effect=lambda item, why: refused.append((item.number, why))), \
                patch("consumer.transition._labels_of", return_value={"waiting"}), \
                patch("consumer.waiting.recheck", return_value="still waiting") as recheck:
            outcomes = waiting.recheck_all_waiting()
        self.assertEqual([n for n, _ in refused], [1, 2, 4])
        self.assertIn("<", refused[1][1])
        recheck.assert_called_once_with(Item("o/r", 3))
        self.assertEqual(outcomes[2], "o/r#3: still waiting")


class StaleListingTest(unittest.TestCase):
    def test_an_item_released_since_the_listing_is_not_escalated(self):
        # The startup pass listed it as waiting; the release of its wait
        # (a gap issue closed) emptied the record and removed the label before the pass reached it.
        refused = []
        with patch("consumer.waiting.load_enabled_repos", return_value=["o/r"]), \
                patch("consumer.waiting._open_waiting_prs", return_value=[(7, [], [])]), \
                patch("consumer.waiting.find_record", return_value=(1, {"targets": [], "reason": ""})), \
                patch("consumer.transition._labels_of", return_value=set()), \
                patch("consumer.waiting._refuse", side_effect=lambda i, why: refused.append(i)), \
                patch("consumer.waiting.recheck") as recheck:
            out = waiting.recheck_all_waiting_prs()
        self.assertEqual(refused, [])
        recheck.assert_not_called()
        self.assertIn("no longer waiting", out[0])


class ClearAfterTheLabelTest(unittest.TestCase):
    def test_a_failed_release_keeps_the_record(self):
        # The label leaves `waiting` first: a failed write must not leave `waiting` with no condition.
        with patch("consumer.waiting.transition", return_value=False), \
                patch("consumer.waiting._clear") as clear, patch("consumer.poll.redispatch_pr", return_value=None):
            waiting._release_pr(Item("o/r", 7, "pr"), "test")
        clear.assert_not_called()

    def test_a_closer_that_leaves_the_issue_waiting_keeps_the_record(self):
        # The closer re-runs with the issue still `waiting`: one cut off (or that recorded a new wait) keeps it.
        rec = {"targets": [("o/r", 9)], "reason": waiting.CLOSER_PENDING_REASON}
        with patch("consumer.waiting.current_issue_view", return_value=(False, {"waiting"})), \
                patch("consumer.waiting.find_record", return_value=(1, rec)), \
                patch("consumer.waiting.is_met", return_value=True), \
                patch("consumer.waiting.transition") as moved, \
                patch("consumer.waiting._clear") as clear, \
                patch("consumer.closure.recheck_closure", return_value="NONE: cut off") as closure:
            waiting.recheck(Item("o/r", 7))
        closure.assert_called_once_with("o/r", 7, trigger=run_item.MET_WAIT)
        moved.assert_not_called()
        clear.assert_not_called()


class WaitingPrTest(unittest.TestCase):
    PR = Item("o/r", 8, "pr")
    CHECK = ("issue_closed", ("o/r#9",))

    def _recheck_pr(self, unknown):
        body = waiting.format_record([], "why", checks=[self.CHECK], unknown=unknown)
        with patch("consumer.decide.current_labels", return_value={"waiting"}), \
                patch("consumer.waiting.find_record", return_value=(1, waiting.parse_record(body))), \
                patch("consumer.waiting.transition", return_value=True) as tr, \
                patch("consumer.waiting._clear"), patch("consumer.escalate.transition", tr), \
                patch("consumer.escalate._post", return_value=True), \
                patch("consumer.waiting.update_record", return_value=True), \
                patch("consumer.checks.issue_closed", return_value={"ok": False, "evidence": "error: bad ref"}):
            return waiting.recheck_pr(self.PR), tr

    def test_a_pr_unknown_for_over_two_hours_goes_to_needs_human(self):
        out, tr = self._recheck_pr({"since": time.time() - 3 * 3600, "error": "x"})
        tr.assert_called_once_with(self.PR, "needs-human")
        self.assertEqual(out, "needs-human: a check could not be evaluated")

    def test_a_pr_unknown_under_two_hours_keeps_waiting(self):
        out, tr = self._recheck_pr({"since": time.time() - 60, "error": "x"})
        tr.assert_not_called()
        self.assertTrue(out.startswith("still waiting"))

    def test_startup_revalidates_waiting_prs(self):
        comments = {1: [], 2: [record_comment(PLACEHOLDER)], 3: [record_comment("item(o/r#9)")],
                    4: [record_comment(UNKNOWN_REPO)], 5: [record_comment(NO_REPO_NO_SHA)]}
        refused = []
        with patch("consumer.waiting.load_enabled_repos", return_value=["o/r"]), \
                patch("consumer.waiting._open_waiting_prs", return_value=[(n, [], []) for n in comments]), \
                patch("consumer.waiting.find_record",
                      side_effect=lambda i: (None, waiting.record_from_comments(comments[i.number]))), \
                patch("consumer.waiting._gh", return_value=None), \
                patch("consumer.waiting._refuse", side_effect=lambda i, why: refused.append((i, why))), \
                patch("consumer.transition._labels_of", return_value={"waiting"}), \
                patch("consumer.waiting.recheck", return_value="still waiting") as recheck:
            waiting.recheck_all_waiting_prs()
        self.assertEqual([i.number for i, _ in refused], [1, 2, 4, 5])
        self.assertTrue(all(i.kind == "pr" for i, _ in refused))
        recheck.assert_called_once_with(Item("o/r", 3, "pr"))


if __name__ == "__main__":
    unittest.main()
