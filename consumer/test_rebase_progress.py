"""A rebase that resolves and pushes is progress, not a charged attempt; consecutive resolved rebases of one PR are
bounded by a configured cap that ends in `waiting`, never `needs-human`.

Each rebase runs the real path (poll.rebase_if_conflicting -> budget.allow -> rebase.resolve_conflict); only the
checkout, the agent, the push and GitHub are faked."""

import json
import shutil
import tempfile
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

from consumer import budget, config, merge_order, poll, pool, waiting
from consumer.test_budget import BudgetBase
from consumer.transition import Item

R, N, AHEAD = "o/r", 7, 3
PR = {
    "state": "OPEN",
    "mergeable": "CONFLICTING",
    "mergeStateStatus": "DIRTY",
    "headRefName": "h",
    "baseRefName": "main",
    "title": "t",
    "headRefOid": "abc1234",
}


class PerItemComments:
    """The fleet-record comments behind waiting._gh, kept apart per issue or PR."""

    def __init__(self):
        self.comments = {}  # comment id -> (item number, body)

    def __call__(self, repo, args):
        out = MagicMock(returncode=0, stderr="", stdout="")
        if "--paginate" in args:
            number = int(args[2].split("/")[-2])
            out.stdout = "\n".join(
                json.dumps({"id": i, "body": b, "user": {"login": "biffo-fleet[bot]"}})
                for i, (n, b) in self.comments.items()
                if n == number
            )
            return out
        body = args[args.index("-f") + 1][len("body=") :]
        if "PATCH" in args:
            cid = int(args[3].rsplit("/", 1)[1])
            self.comments[cid] = (self.comments[cid][0], body)
        else:
            self.comments[100 + len(self.comments)] = (int(args[1].split("/")[-2]), body)
        return out

    def record(self, number=N):
        return waiting.find_record(Item(R, number, "pr"))[1] or {}


class RebaseBase(BudgetBase):
    def setUp(self):
        super().setUp()
        self.gh = PerItemComments()
        self.states = {}  # item number -> state label
        self.queue = []
        self.verdict = "RESOLVED"
        self.pushed = True
        self.dispatched = 0
        workdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, workdir, ignore_errors=True)

        def transition(item, state):
            if state != "keep":
                self.states[item.number] = state
            return True

        def agent(*a, **k):
            with pool.agent_slot():
                self.dispatched += 1
            return self.verdict, "reasoning"

        fakes = {
            "consumer.waiting._gh": self.gh,
            "consumer.transition.transition": transition,
            "consumer.waiting.transition": transition,
            "consumer.poll.transition": transition,
            "consumer.decide.current_labels": lambda r, n: {self.states[n]} if self.states.get(n) else set(),
            "consumer.poll.fetch_pr": lambda r, n: dict(PR),
            "consumer.merge_order.queue": lambda r: [{"number": n} for n in self.queue],
            "consumer.waiting.read_target": lambda t: {"state": "open", "labels": [], "is_pr": True},
            "consumer.waiting.load_enabled_repos": lambda: {R},
            "consumer.waiting._ensure_waiting_label": lambda r: None,
            "consumer.rebase.checkout_and_start_merge": lambda *a: (workdir, True),
            "consumer.rebase.list_conflicted_files": lambda w: ["a.py"],
            "consumer.rebase.write_dispatch_status": lambda *a: None,
            "consumer.rebase.install_dependencies": lambda *a, **k: "",
            "consumer.rebase.env_for": lambda r: {},
            "consumer.rebase.pr_owner_input_section": lambda r, n: "",
            "consumer.build._head_of": lambda r, n: "abc1234",
            "consumer.rebase.run_rebase": agent,
            "consumer.rebase.finish_merge_and_push": lambda *a: (self.pushed, "pushed" if self.pushed else "no"),
            "consumer.rebase.cleanup": lambda w: None,
            "consumer.extensions.route_refused_pr": lambda *a, **k: None,
        }
        for target, fake in fakes.items():
            p = patch(target, side_effect=fake)
            p.start()
            self.addCleanup(p.stop)
        self.transition = transition

    def rebase(self):
        return poll.rebase_if_conflicting(R, N, "h", "main", "t")


class ResolvedRebaseIsProgressTest(RebaseBase):
    def test_three_resolved_rebases_do_not_spend_the_budget(self):
        for _ in range(3):
            self.assertEqual(self.rebase(), "RESOLVED: pushed, awaiting re-check")
        self.assertTrue(budget.allow(R, N, "rebaser", kind="pr"))
        self.assertEqual(self.routed, [])
        self.assertNotEqual(self.states.get(N), "needs-human")

    def test_a_resolution_that_was_not_pushed_is_not_progress(self):
        self.pushed = False
        with patch("consumer.rebase._could_not_resolve"):
            self.rebase()
        self.assertFalse(any(a.get("progress") for a in self.gh.record().get("attempts", [])))


class RebaseCapTest(RebaseBase):
    def setUp(self):
        super().setUp()
        p = patch("consumer.merge_order.transition", side_effect=self.transition)
        p.start()
        self.addCleanup(p.stop)
        self.cap = config.get().max_consecutive_rebases

    def rebase_to_cap(self):
        for _ in range(self.cap):
            self.assertEqual(self.rebase(), "RESOLVED: pushed, awaiting re-check")
        self.assertEqual(self.dispatched, self.cap)

    def test_at_the_cap_the_pr_waits_on_the_first_pr_in_the_merge_order(self):
        self.assertGreater(self.cap, budget.limit())  # the run is counted across the budget's pruning
        self.rebase_to_cap()
        self.queue = [AHEAD, 9]
        self.assertIn(f"waiting on #{AHEAD}", self.rebase())
        self.assertEqual(self.dispatched, self.cap)
        self.assertEqual(self.states[N], "waiting")
        self.assertEqual(self.routed, [])
        rec = self.gh.record()
        self.assertEqual(rec["targets"], [(R, AHEAD)])
        self.assertIn(merge_order.REBASE_CAP_MARK, rec["reason"])
        self.assertNotIn(merge_order.MERGE_ORDER_MARK, rec["reason"])  # advance() must not end this wait

    def test_with_nothing_to_wait_on_it_waits_on_a_timer(self):
        self.rebase_to_cap()
        self.assertIn("timed re-check", self.rebase())
        self.assertEqual(self.states[N], "waiting")
        self.assertGreater(self.gh.record()["recheck_at"], time.time())
        self.assertEqual(self.routed, [])

    def test_a_pr_that_waits_on_this_one_is_not_waited_on(self):
        """Waiting on it would be a cycle, which wait_on refuses to `needs-human`."""
        self.rebase_to_cap()
        waiting._write_record(Item(R, AHEAD, "pr"), None, [(R, N)], "behind it")
        self.queue = [AHEAD]
        self.assertIn("timed re-check", self.rebase())
        self.assertEqual(self.states[N], "waiting")
        self.assertEqual(self.gh.record()["targets"], [])
        self.assertEqual(self.routed, [])

    def test_a_refused_wait_falls_back_to_the_timer(self):
        self.rebase_to_cap()
        self.queue = [AHEAD]
        with patch("consumer.waiting.read_target", return_value=waiting.NOT_FOUND):
            self.assertIn("timed re-check", self.rebase())
        self.assertEqual(self.states[N], "waiting")
        self.assertEqual(self.routed, [])

    def test_another_event_while_waiting_runs_no_rebaser_and_keeps_the_wait(self):
        self.rebase_to_cap()
        self.queue = [AHEAD]
        self.rebase()
        self.states[N] = None  # a re-dispatch took the label off
        self.assertIn("already waiting", self.rebase())
        self.assertEqual(self.states[N], "waiting")
        self.assertEqual(self.dispatched, self.cap)
        self.assertEqual(self.gh.record()["targets"], [(R, AHEAD)])

    def test_a_released_wait_starts_a_new_run(self):
        for queue in ([AHEAD], []):  # released by the PR ahead closing, then by the timer
            with self.subTest(queue=queue):
                self.gh.comments.clear()
                self.dispatched = 0
                self.rebase_to_cap()
                self.queue = queue
                self.rebase()
                with (
                    patch("consumer.waiting.is_met", return_value=True),
                    patch("consumer.waiting.time.time", return_value=time.time() + 10**6),
                    patch("consumer.poll.redispatch_pr", return_value="SURVIVES"),
                ):
                    waiting.recheck_pr(Item(R, N, "pr"))
                self.assertEqual(self.rebase(), "RESOLVED: pushed, awaiting re-check")
                self.assertEqual(self.routed, [])

    def test_the_owners_progress_starts_a_new_run(self):
        self.rebase_to_cap()
        self.progress = datetime.now(UTC)
        self.assertEqual(self.rebase(), "RESOLVED: pushed, awaiting re-check")

    def test_a_builder_run_in_between_does_not_end_the_run(self):
        """Each rebase resets the builder's budget too, so only the cap bounds rebase -> builder -> rebase."""
        for _ in range(self.cap):
            self.rebase()
            self._run("builder", "pr")
        self.assertIn("rebase cap reached", self.rebase())
        self.assertEqual(self.dispatched, self.cap)

    def test_an_unreadable_record_does_not_crash_the_dispatch(self):
        """As budget.allow: with no attempts to read there is no run to count, so the rebaser may run."""
        self.rebase_to_cap()
        unread = (waiting.COULD_NOT_READ, waiting.COULD_NOT_READ)
        with patch("consumer.waiting.find_record", return_value=unread):
            self.assertIsNone(merge_order.hold_at_rebase_cap(R, N))
        self.assertNotEqual(self.states.get(N), "waiting")
        self.assertEqual(self.routed, [])

    def test_a_stale_check_suite_wait_is_replaced(self):
        self.rebase_to_cap()
        cid, _, attempts = budget._load(Item(R, N, "pr"))
        waiting._write_record(
            Item(R, N, "pr"), cid, [], "checks", attempts=attempts, events=[("check_suite", "abc1234")]
        )
        self.queue = [AHEAD]
        self.rebase()
        self.assertNotIn("events", self.gh.record())


class CapConfigTest(unittest.TestCase):
    def test_the_cap_is_configured(self):
        self.assertEqual(config.from_dict({"agents": {"max_consecutive_rebases": 8}}).max_consecutive_rebases, 8)
        self.assertEqual(config.from_dict({}).max_consecutive_rebases, 5)

    def test_a_cap_below_one_is_refused(self):
        with self.assertRaises(config.ConfigError):
            config.from_dict({"agents": {"max_consecutive_rebases": 0}})


if __name__ == "__main__":
    unittest.main()
