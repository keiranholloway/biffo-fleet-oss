"""ADR-0020 path 6: PR holds collapse into the issue states (WORKING / waiting / needs-human)."""
import unittest
from unittest.mock import patch

from consumer import decide as dec
from consumer import poll, waiting
from consumer._testing import row_comments
from consumer.decide import Decision
from consumer.transition import Item

REPO = "o/r"
SHA = "abc1234"
PR = Item(REPO, 7, "pr")


class EventConditionTest(unittest.TestCase):
    def _wait(self, item, events):
        with patch("consumer.waiting.find_record", return_value=(None, None)), \
                patch("consumer.waiting._write_record", return_value=True) as write, \
                patch("consumer.waiting._ensure_waiting_label"), \
                patch("consumer.waiting.transition", return_value=True) as tr, \
                patch("consumer.waiting._events_met", return_value=False), \
                patch("consumer.waiting._refuse", return_value=False) as refuse:
            ok = waiting.wait_on(item, [], "checks pending", events=events)
        return ok, write, tr, refuse

    def test_a_pr_waits_on_its_head_shas_check_suite(self):
        ok, write, tr, _ = self._wait(PR, [("check_suite", SHA)])
        self.assertTrue(ok)
        self.assertEqual(write.call_args.kwargs["events"], [("check_suite", SHA)])
        tr.assert_called_once_with(PR, "waiting")

    def test_unknown_event_types_and_non_shas_are_refused_at_write_time(self):
        for events in ([("push", SHA)], [("check_suite", "main")], [("check_suite", "")]):
            ok, write, _, refuse = self._wait(PR, events)
            self.assertFalse(ok, events)
            write.assert_not_called()
            refuse.assert_called_once()

    def test_an_issue_cannot_wait_on_an_event(self):
        ok, write, _, refuse = self._wait(Item(REPO, 7), [("check_suite", SHA)])
        self.assertFalse(ok)
        write.assert_not_called()

    def test_the_record_round_trips_the_event_condition(self):
        body = waiting.format_record([], "why", events=[("check_suite", SHA)])
        rec = waiting.parse_record(body)
        self.assertEqual(rec["events"], [("check_suite", SHA)])
        self.assertEqual(rec["targets"], [])


class RaceTest(unittest.TestCase):
    def test_a_wait_recorded_after_the_suite_completed_is_redispatched_at_once(self):
        with patch("consumer.waiting.find_record", return_value=(None, None)), \
                patch("consumer.waiting._write_record", return_value=True), \
                patch("consumer.waiting._ensure_waiting_label"), \
                patch("consumer.waiting._validate_events"), \
                patch("consumer.waiting._pr_head_sha", return_value=SHA), \
                patch("consumer.waiting._suite_pending", return_value=False), \
                patch("consumer.waiting._clear"), \
                patch("consumer.waiting.transition", return_value=True), \
                patch("consumer.poll.redispatch_pr", return_value="SURVIVES") as redispatch:
            ok = waiting.wait_on(PR, [], "checks pending", events=[("check_suite", SHA)])
        self.assertTrue(ok)
        redispatch.assert_called_once()

    def test_the_event_finds_the_pr_by_head_sha_when_the_label_search_is_empty(self):
        rows = [{"number": 7, "headRefOid": SHA.upper(), "comments": [
                    {"author": {"login": "biffo-fleet[bot]", "type": "Bot"},
                     "body": waiting.format_record([], "why", events=[("check_suite", SHA)])}]},
                {"number": 8, "headRefOid": "other", "comments": []}]
        with row_comments(rows), patch("consumer.waiting._open_waiting_prs", return_value=[]), \
                patch("consumer.waiting._gh_json", return_value=rows), \
                patch("consumer.waiting.find_record", return_value=(1, {"targets": [], "events": [("check_suite", SHA)]})), \
                patch("consumer.waiting._write_record", return_value=True), \
                patch("consumer.waiting._clear"), \
                patch("consumer.waiting.transition", return_value=True), \
                patch("consumer.poll.redispatch_pr", return_value="SURVIVES") as redispatch:
            out = waiting.recheck_check_suite(REPO, SHA)
        redispatch.assert_called_once_with(REPO, 7, "check_suite")
        self.assertEqual(len(out), 1)


class StartupBackstopTest(unittest.TestCase):
    def test_a_ready_issue_whose_handoff_was_lost_is_claimed_and_a_waiting_pr_rechecked(self):
        claimed = []
        with patch("consumer.poll.load_enabled_repos", return_value={REPO}), \
                patch("consumer.poll.submit_background", side_effect=lambda fn, *a, **k: fn(*a, **k)), \
                patch("consumer.poll.claim_next_ready", side_effect=lambda repo, **k: claimed.append(repo)), \
                patch("consumer.waiting.recheck_all_waiting_prs", return_value=["o/r#7: re-dispatched: SURVIVES"]) as recheck:
            poll._startup_backstop_job()
        self.assertEqual(claimed, [REPO])
        recheck.assert_called_once()

    def test_a_waiting_pr_whose_suite_completed_while_down_is_redispatched(self):
        with patch("consumer.waiting.load_enabled_repos", return_value=[REPO]), \
                patch("consumer.waiting._open_waiting_prs", return_value=[(7, [], [("check_suite", SHA)])]), \
                patch("consumer.decide.current_labels", return_value={"waiting"}), \
                patch("consumer.waiting.find_record", return_value=(1, {"targets": [], "events": [("check_suite", SHA)]})), \
                patch("consumer.waiting._pr_head_sha", return_value=SHA), \
                patch("consumer.waiting._suite_pending", return_value=False), \
                patch("consumer.waiting._clear"), \
                patch("consumer.waiting.transition", return_value=True) as tr, \
                patch("consumer.poll.redispatch_pr", return_value="SURVIVES") as redispatch:
            out = waiting.recheck_all_waiting_prs()
        redispatch.assert_called_once_with(REPO, 7, "startup re-check")
        tr.assert_called_once_with(PR, None)
        self.assertIn("re-dispatched", out[0])

    def test_a_pr_whose_suite_is_still_pending_stays_waiting(self):
        with patch("consumer.waiting.load_enabled_repos", return_value=[REPO]), \
                patch("consumer.waiting._open_waiting_prs", return_value=[(7, [], [("check_suite", SHA)])]), \
                patch("consumer.decide.current_labels", return_value={"waiting"}), \
                patch("consumer.waiting.find_record", return_value=(1, {"targets": [], "events": [("check_suite", SHA)]})), \
                patch("consumer.waiting._pr_head_sha", return_value=SHA), \
                patch("consumer.waiting._suite_pending", return_value=True), \
                patch("consumer.poll.redispatch_pr") as redispatch:
            out = waiting.recheck_all_waiting_prs()
        redispatch.assert_not_called()
        self.assertIn("still waiting", out[0])


class BuilderBudgetTest(unittest.TestCase):
    def test_the_fourth_automatic_builder_dispatch_is_refused(self):
        fix = Decision(merged=False, action=dec.ACTION_FIX, reason="BROKEN")
        with patch("consumer.poll.prosecute_pr", return_value="BROKEN"), \
                patch("consumer.poll.pr_diff_fingerprint", return_value="fp"), \
                patch("consumer.poll.cached_verdict", return_value=None), patch("consumer.poll.save_verdict"), \
                patch("consumer.poll.decide", return_value=fix), \
                patch("consumer.poll.budget.allow", side_effect=[True, True, True, False]) as allow, \
                patch("consumer.poll.transition"), \
                patch("consumer.poll.fix_broken_pr", return_value="FIXED") as build:
            for _ in range(4):
                poll._dispatch_pr(REPO, 7, SHA, "agent/1", "t", "b", "main")
        self.assertEqual(build.call_count, 3)
        self.assertEqual(allow.call_args.args, (REPO, 7, "builder"))
        self.assertEqual(allow.call_args.kwargs, {"kind": "pr"})


if __name__ == "__main__":
    unittest.main()
