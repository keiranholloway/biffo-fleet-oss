"""ADR-0020 path 8: the `check` wait condition and the one bounded check pass."""
import unittest
from unittest.mock import patch

from consumer import retry, waiting
from consumer._testing import row_comments
from consumer.transition import Item

ITEM = Item("o/r", 7)
CHECK = ("release_published", ("o/r", "core-v1"))


class WaitOnCheckTest(unittest.TestCase):
    def _wait(self, checks):
        written = []
        with patch("consumer.waiting.load_enabled_repos", return_value=["o/r"]), \
                patch("consumer.waiting.find_record", return_value=(None, None)), \
                patch("consumer.waiting._write_record", side_effect=lambda *a, **kw: written.append(kw) or True), \
                patch("consumer.waiting._ensure_waiting_label"), \
                patch("consumer.waiting.transition", return_value=True) as tr, \
                patch("consumer.retry.fault") as decide:  # a refusal waits on the fault gap
            ok = waiting.wait_on(ITEM, [], "release", checks=checks)
        return ok, written, tr, decide

    def test_records_the_check_and_waits(self):
        ok, written, tr, _ = self._wait([CHECK])
        self.assertTrue(ok)
        self.assertEqual(written[0]["checks"], [CHECK])
        tr.assert_called_once_with(ITEM, "waiting")

    def test_refuses_a_function_not_listed_under_check_primitives(self):
        for name in ("_gh", "parse_check_specs", "nonexistent"):
            ok, written, tr, decide = self._wait([(name, ("x",))])
            self.assertFalse(ok, name)
            self.assertEqual(written, [])
            decide.assert_called_once()

    def test_refuses_a_workflow_that_does_not_exist(self):
        with patch("consumer.checks.workflow_lookup", return_value=("missing", "Nope")):
            ok, written, _, decide = self._wait([("workflow_succeeded", ("o/r", "Nope", "abc1234"))])
        self.assertFalse(ok)
        self.assertEqual(written, [])
        decide.assert_called_once()

    def test_records_a_workflow_that_exists(self):
        with patch("consumer.checks.workflow_lookup", return_value=("ok", "deploy.yml")):
            ok, written, _, _ = self._wait([("workflow_succeeded", ("o/r", "Deploy", "abc1234"))])
        self.assertTrue(ok)

    def test_refuses_a_listed_name_the_manifest_dropped(self):
        with patch("consumer.bounds.is_allowed", return_value=False):
            ok, written, _, decide = self._wait([CHECK])
        self.assertFalse(ok)
        self.assertEqual(written, [])

    def test_record_round_trip(self):
        rec = waiting.parse_record(waiting.format_record([("o/r", 2)], "why", checks=[CHECK]))
        self.assertEqual(rec["checks"], [CHECK])
        self.assertEqual(rec["targets"], [("o/r", 2)])


class NonEnabledTargetTest(unittest.TestCase):
    REF = "x/y#54"

    def _wait(self, read=None):
        written = []
        with patch("consumer.waiting.load_enabled_repos", return_value=["o/r"]), \
                patch("consumer.waiting.read_target", return_value=read or {"state": "open", "labels": [], "is_pr": True}), \
                patch("consumer.waiting.find_record", return_value=(None, None)), \
                patch("consumer.waiting._write_record", side_effect=lambda *a, **kw: written.append((a, kw)) or True), \
                patch("consumer.waiting._ensure_waiting_label"), \
                patch("consumer.waiting.transition", return_value=True) as tr, \
                patch("consumer.retry.fault") as decide:  # a refusal waits on the fault gap
            ok = waiting.wait_on(ITEM, [self.REF], "why")
        return ok, written, tr, decide

    def test_a_readable_target_in_a_non_enabled_repo_waits_on_issue_closed(self):
        ok, written, tr, decide = self._wait()
        self.assertTrue(ok)
        decide.assert_not_called()
        self.assertEqual(written[0][1]["checks"], [("issue_closed", (self.REF,))])
        self.assertEqual(written[0][0][2], [])  # no item condition
        tr.assert_called_once_with(ITEM, "waiting")

    def test_an_unreadable_target_is_still_refused(self):
        ok, written, _, decide = self._wait(read=waiting.NOT_FOUND)
        self.assertFalse(ok)
        self.assertEqual(written, [])
        decide.assert_called_once()

    def test_the_check_pass_releases_it_when_the_check_is_ok(self):
        check = ("issue_closed", (self.REF,))
        body = waiting.format_record([], "why", checks=[check])
        rows = [{"number": 7, "comments": [{"body": body, "author": {"login": "biffo-fleet[bot]", "type": "Bot"}}]}]
        with row_comments(rows), patch("consumer.waiting.load_enabled_repos", return_value=["o/r"]), \
                patch("consumer.waiting._gh_json", side_effect=lambda r, a: rows if a[0] == "issue" else []), \
                patch("consumer.waiting.find_record", return_value=(1, waiting.parse_record(body))), \
                patch("consumer.waiting.current_issue_view", return_value=(False, {"waiting"})), \
                patch("consumer.waiting.transition", return_value=True) as tr, \
                patch("consumer.waiting._clear"), \
                patch("consumer.checks.issue_closed", return_value={"ok": True, "evidence": "closed"}):
            outcomes = waiting.check_pass()
        tr.assert_called_once_with(ITEM, "ready")
        self.assertEqual(outcomes, ["o/r#7: released to ready"])


class CheckPassTest(unittest.TestCase):
    def _pass(self, primitive):
        body = waiting.format_record([], "release", checks=[CHECK])
        rows = [{"number": 7, "comments": [{"body": body, "author": {"login": "biffo-fleet[bot]", "type": "Bot"}}]}, {"number": 8, "comments": [{"body": "plain"}]}]
        calls = []

        def gh_json(repo, args):
            calls.append(args)
            return rows if args[0] == "issue" else []

        with row_comments(rows), patch("consumer.waiting.load_enabled_repos", return_value=["o/r"]), \
                patch("consumer.waiting._gh_json", side_effect=gh_json), \
                patch("consumer.waiting.find_record", return_value=(1, waiting.parse_record(body))), \
                patch("consumer.waiting.current_issue_view", return_value=(False, {"waiting"})), \
                patch("consumer.waiting.transition", return_value=True) as tr, \
                patch("consumer.waiting._clear"), \
                patch("consumer.checks.release_published", primitive):
            outcomes = waiting.check_pass()
        return outcomes, tr, calls

    def test_met_condition_releases_through_transition(self):
        outcomes, tr, _ = self._pass(lambda *a: {"ok": True, "evidence": "published"})
        tr.assert_called_once_with(ITEM, "ready")
        self.assertEqual(outcomes, ["o/r#7: released to ready"])

    def test_not_met_keeps_it(self):
        outcomes, tr, _ = self._pass(lambda *a: {"ok": False, "evidence": "absent"})
        tr.assert_not_called()
        self.assertIn("still waiting on check(release_published, o/r, core-v1)", outcomes[0])

    def test_a_raising_primitive_keeps_it(self):
        def boom(*a):
            raise RuntimeError("gh down")
        outcomes, tr, _ = self._pass(boom)
        tr.assert_not_called()
        self.assertIn("still waiting", outcomes[0])

    def test_an_unreadable_result_keeps_it(self):
        for bad in (None, "yes", {"evidence": "x"}, {"ok": "true"}):
            _, tr, _ = self._pass(lambda *a, bad=bad: bad)
            tr.assert_not_called()

    def test_reads_only_waiting_and_escalated_items(self):
        _, _, calls = self._pass(lambda *a: {"ok": False})
        self.assertTrue(calls)
        labels = {args[args.index("--label") + 1] for args in calls}
        self.assertIn("waiting", labels)
        self.assertLessEqual(labels, {"waiting", "needs-human"})


if __name__ == "__main__":
    unittest.main()


class ItemOnlyWaitSweepTest(unittest.TestCase):
    """ADR-0020 §5: the pass sweeps item(...) waits; a raising re-check is retried on the next pass."""

    def _pass(self, recheck_effects):
        body = waiting.format_record([("o/r", 9)], "why")
        retry.reset()  # entries other test files left behind would hold the item back
        rows = [{"number": 7, "comments": [{"body": body, "author": {"login": "biffo-fleet[bot]", "type": "Bot"}}]}]
        with row_comments(rows), patch("consumer.waiting.load_enabled_repos", return_value=["o/r"]), \
                patch("consumer.waiting._gh_json", side_effect=lambda r, a: rows if a[0] == "issue" else []), \
                patch("consumer.waiting.recheck", side_effect=recheck_effects) as rc:
            first = waiting.check_pass()
            second = waiting.check_pass()
        return first, second, rc

    def test_item_only_wait_with_no_event_is_released_by_the_pass(self):
        first, _, rc = self._pass(["released to ready", "released to ready"])
        self.assertEqual(first, ["o/r#7: released to ready"])
        rc.assert_any_call(Item("o/r", 7, "issue"))

    def test_a_recheck_that_raises_once_is_retried_next_pass(self):
        first, second, rc = self._pass([RuntimeError("boom"), "released to ready"])
        self.assertIn("retried next pass", first[0])
        self.assertEqual(second, ["o/r#7: released to ready"])
        self.assertEqual(rc.call_count, 2)
