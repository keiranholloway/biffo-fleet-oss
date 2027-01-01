"""One item's RecordUnread deferral skips that item only: a loop over many goes on to the others. A deferral that
holds for every item (a drain, a usage limit) still ends it. The deploy and CI success checks are not such a loop:
they hand a deferred message back for redelivery, so they stop at the first deferral (test_deploy_watch)."""
import json
import subprocess
import unittest
from unittest.mock import patch

from consumer import merge_order, pool, poll, stall, waiting

REPO = "o/r"
ISSUES = [{"number": 3, "title": "no done-when", "body": "prose", "labels": []},
          {"number": 4, "title": "healthy", "body": "prose", "labels": []}]


def unread_for(bad, error=pool.RecordUnread, calls=None):
    """A step that defers with `error` for the item `bad` (its second positional argument) and answers for others."""
    def step(*args, **kwargs):
        if calls is not None:
            calls.append(args[1])
        if args[1] == bad:
            pool.defer(f"{REPO}#{bad}: its record could not be read", error)
        return f"done #{args[1]}"
    return step


class Case(unittest.TestCase):
    def setUp(self):
        pool.clear_deferred()
        self.addCleanup(pool.clear_deferred)


class ClaimNextReadyTest(Case):
    def _run(self, **patches):
        logs = []
        with patch.object(poll, "log", side_effect=logs.append), \
             patch.object(poll, "_ready_issues_oldest_first", return_value=ISSUES), \
             patch.object(poll, "repo_at_capacity", return_value=False), \
             patch.object(poll, "_default_branch", return_value="main"), \
             patch.object(poll, "dispatch_issue", **patches) as dispatch:
            outcome = poll.claim_next_ready(REPO)
        return outcome, [c.args[1] for c in dispatch.call_args_list], "\n".join(logs)

    def test_the_issue_after_a_deferring_one_is_dispatched_on_every_pass(self):
        for _ in range(3):
            outcome, tried, logs = self._run(side_effect=unread_for(3))
            self.assertEqual((outcome, tried), ("done #4", [3, 4]))
            self.assertIn(f"{REPO}#3: deferred, skipped", logs)
            self.assertFalse(pool.deferred_on_this_thread())

    def test_the_reported_repro_through_the_real_dispatch(self):
        """#3 needs a live re-triage and its record cannot be read; #4 gets past the same point and is claimed."""
        claimed = []

        def claim(repo, number):
            claimed.append(number)
            return False

        with patch.object(poll, "_ready_issues_oldest_first", return_value=ISSUES), \
             patch.object(poll, "repo_at_capacity", return_value=False), \
             patch.object(poll, "_default_branch", return_value="main"), \
             patch.object(poll, "current_issue_labels", return_value={"ready"}), \
             patch("consumer.closure_gaps.fetch_requeued_gaps", return_value=[]), \
             patch("consumer.liveness.is_liveness_issue", return_value=False), \
             patch("consumer.live_done_when.is_live_only", return_value=False), \
             patch("consumer.live_done_when.needs_live_retriage", side_effect=lambda title, body: title != "healthy"), \
             patch.object(waiting, "find_record", return_value=waiting.RECORD_UNKNOWN), \
             patch.object(poll.usage_limit, "defer_if_held"), \
             patch.object(poll, "claim_ready_issue", side_effect=claim):
            poll.claim_next_ready(REPO)
        self.assertEqual(claimed, [4])

    def test_every_issue_deferring_ends_the_call(self):
        outcome, tried, _ = self._run(side_effect=lambda *a, **k: pool.defer("unread", pool.RecordUnread))
        self.assertEqual((outcome, tried), (None, [3, 4]))

    def test_a_usage_limit_or_drain_deferral_still_stops_the_loop(self):
        for error in (pool.UsageLimited, pool.AgentDeferred):
            outcome, tried, logs = self._run(side_effect=unread_for(3, error))
            self.assertEqual((outcome, tried), (None, [3]), error)
            self.assertIn("deferred, retried by the check pass", logs)


class PushTest(Case):
    def _run(self, error):
        calls = []
        body = json.dumps({"repository": {"full_name": REPO, "default_branch": "main"}, "ref": "refs/heads/main"})
        listing = subprocess.CompletedProcess([], 0, stdout="[3, 4]", stderr="")
        with patch.object(poll, "verify", return_value=True), \
             patch.object(poll, "load_enabled_repos", return_value={REPO}), \
             patch.object(poll, "env_for", return_value={}), \
             patch.object(poll.subprocess, "run", return_value=listing), \
             patch.object(poll, "rebase_if_conflicting", side_effect=unread_for(3, error, calls)), \
             patch.object(merge_order, "advance", return_value=None) as advance:
            with self.assertRaises(error):
                poll.handle_push_message("s", body, {})
        return calls, advance.call_count

    def test_the_other_prs_are_rechecked_and_the_delivery_still_defers(self):
        self.assertEqual(self._run(pool.RecordUnread), ([3, 4], 1))
        self.assertTrue(pool.deferred_on_this_thread())

    def test_a_usage_limit_stops_at_once(self):
        self.assertEqual(self._run(pool.UsageLimited), ([3], 0))


class MergeOrderStartupTest(Case):
    def test_the_other_repos_are_advanced(self):
        def advance(repo, context):
            if repo == "o/a":
                pool.defer("unread", pool.RecordUnread)
            return "advanced"

        with patch.object(merge_order, "load_enabled_repos", return_value={"o/a", "o/b"}), \
             patch.object(merge_order, "advance", side_effect=advance):
            self.assertEqual(merge_order.startup_pass(), ["o/a: deferred (unread)", "o/b: advanced"])


class StallScanTest(Case):
    def test_the_other_stalled_roots_are_assessed(self):
        nodes = {n: {"repo": REPO, "number": n, "labels": set(), "rec": {"targets": [["o/r", 1]]}} for n in (3, 4)}

        def recheck(item):
            if item.number == 3:
                pool.defer("unread", pool.RecordUnread)
            return "released"

        with patch.object(stall, "_load", return_value=nodes), \
             patch.object(stall, "_parked_targets", return_value=set()), \
             patch.object(stall, "roots", return_value={3: [], 4: []}), \
             patch.object(stall, "limit", return_value=0), \
             patch.object(stall, "last_progress", return_value=(1.0, None)), \
             patch.object(stall, "assess", return_value=("met", "all its conditions are met")), \
             patch.object(waiting, "recheck", side_effect=recheck):
            out = stall.escalate_stalled([REPO])
        self.assertEqual(len(out), 2)
        self.assertIn("deferred, retried on the next pass (unread)", out[0])
        self.assertIn("released", out[1])
        self.assertFalse(pool.deferred_on_this_thread())


if __name__ == "__main__":
    unittest.main()
