"""One shared rule for an agent run that ends without a verdict (consumer/no_verdict.py), the prosecutor path
through it, and every agent type's own pipeline: one retry, then a wait on a reused fleet gap, never
`needs-human`."""

import json
import subprocess
import tempfile
import time
import unittest
from functools import partial
from pathlib import Path
from unittest.mock import patch

from consumer import (
    capability_gap,
    dispatch,
    live_instances,
    loop_breaker,
    no_verdict,
    poll,
    pool,
    waiting,
)
from consumer.capability_gap import FLEET_REPO
from consumer.decide import decide
from consumer.transition import Item

REPO = "o/r"
PR = 7
HEAD = "a" * 40
ITEM = Item(REPO, PR, "pr")


class Fake:
    """One PR, the fleet repo's issues and every item's fleet record, held in memory."""

    def __init__(self, test: unittest.TestCase):
        self.head = HEAD
        self.labels: dict[tuple[str, int], set] = {}
        self.records: dict[tuple[str, int], str] = {}
        self.gaps: dict[int, dict] = {}
        self.needs_human: list = []
        self.write_ok = True
        self.read_ok = True
        state = tempfile.TemporaryDirectory()
        test.addCleanup(state.cleanup)
        loop_breaker.reset()
        no_verdict.reset()
        test.addCleanup(no_verdict.reset)
        pool.clear_deferred()
        test.addCleanup(pool.clear_deferred)
        for p in (
            patch.dict("os.environ", {"FLEET_STATE_DIR": state.name}),
            patch(
                "consumer.waiting.load_enabled_repos", return_value=[REPO, FLEET_REPO]
            ),
            patch("consumer.waiting.find_record", side_effect=self.find_record),
            patch("consumer.waiting._write_record", side_effect=self.write_record),
            patch("consumer.waiting.read_target", side_effect=self.read_target),
            patch("consumer.waiting._ensure_waiting_label"),
            patch("consumer.waiting.transition", side_effect=self.transition),
            patch("consumer.transition.transition", side_effect=self.transition),
            patch("consumer.escalate.fail", side_effect=self.fail),
            patch("consumer.escalate.decide", side_effect=self.fail),
            patch(
                "consumer.capability_gap.file_capability_gap", side_effect=self.file_gap
            ),
        ):
            p.start()
            test.addCleanup(p.stop)

    def find_record(self, item):
        body = self.records.get((item.repo, item.number))
        if not self.read_ok:  # as waiting.find_record() answers a failed `gh api`
            return waiting.COULD_NOT_READ, waiting.COULD_NOT_READ
        return (1, waiting.parse_record(body)) if body else (None, None)

    def write_record(self, item, comment_id, targets, reason, **extras):
        if (
            comment_id is waiting.COULD_NOT_READ
        ):  # as waiting._write_record() refuses it
            return False
        if self.write_ok:
            self.records[(item.repo, item.number)] = waiting.format_record(
                targets, reason, **extras
            )
        return self.write_ok

    def read_target(self, target):
        if target[0] == FLEET_REPO and target[1] in self.gaps:
            return {
                "state": self.gaps[target[1]]["state"],
                "labels": [],
                "is_pr": False,
            }
        return {
            "state": "open",
            "labels": sorted(self.labels.get(target, ())),
            "is_pr": target == (REPO, PR),
        }

    def transition(self, item, state, *a, **k):
        self.labels[(item.repo, item.number)] = {state} if state else set()
        if state == "needs-human":
            self.needs_human.append((item.repo, item.number))
        return True

    def fail(self, item, *a, **k):
        self.needs_human.append((item.repo, item.number))
        self.labels[(item.repo, item.number)] = {"needs-human"}
        return True

    def file_gap(self, title, body, instance=None, filed=None, **k):
        for number, gap in self.gaps.items():
            if gap["title"] == title and gap["state"] == "open":
                return number
        number = 900 + len(self.gaps)
        self.gaps[number] = {"title": title, "body": body, "state": "open"}
        if filed is not None:
            filed.append(number)
        return number

    def runs(self):
        return waiting.parse_record(self.records[(REPO, PR)])["no_verdict"][
            "prosecutor"
        ]["runs"]


class RoutingTableTest(unittest.TestCase):
    """Every no-verdict cause takes the same route."""

    def test_every_cause_is_retried_once_then_waits_on_one_gap(self):
        from consumer import no_verdict

        table = [
            no_verdict.TIMEOUT,
            no_verdict.MEMORY_KILL,
            no_verdict.NO_OUTPUT,
            no_verdict.NO_VERDICT_LINE,
        ]
        self.assertEqual(
            sorted(table), sorted(no_verdict.CAUSES)
        )  # a new cause needs a row here
        for cause in table:
            with self.subTest(cause=cause):
                fake, retries = Fake(self), []
                retry = partial(retries.append, 1)
                first = no_verdict.after_no_verdict(
                    ITEM, "prosecutor", cause, HEAD, retry
                )
                self.assertEqual(
                    (first.action, len(retries), fake.gaps), (no_verdict.RETRY, 1, {})
                )
                second = no_verdict.after_no_verdict(
                    ITEM, "prosecutor", cause, HEAD, retry
                )
                self.assertEqual((second.action, len(retries)), (no_verdict.WAIT, 1))
                self.assertEqual(fake.labels[(REPO, PR)], {"waiting"})
                self.assertEqual(
                    fake.find_record(ITEM)[1]["targets"], [(FLEET_REPO, 900)]
                )
                self.assertEqual(list(fake.gaps), [900])
                self.assertEqual(fake.needs_human, [])
                self.doCleanups()

    def test_a_drain_deferral_is_not_a_failed_run(self):
        from consumer import no_verdict

        fake, retries = Fake(self), []
        for _ in range(3):
            routed = no_verdict.after_no_verdict(
                ITEM, "prosecutor", no_verdict.DEFERRED, HEAD, lambda: retries.append(1)
            )
            self.assertEqual(routed.action, no_verdict.NOT_COUNTED)
        self.assertEqual(
            (retries, fake.records, fake.labels, fake.gaps), ([], {}, {}, {})
        )

    def test_one_gap_is_reused_across_items(self):
        from consumer import no_verdict

        fake = Fake(self)
        for number in (7, 8):
            for _ in range(2):
                no_verdict.after_no_verdict(
                    Item(REPO, number, "pr"),
                    "prosecutor",
                    no_verdict.TIMEOUT,
                    HEAD,
                    lambda: None,
                )
        self.assertEqual(list(fake.gaps), [900])
        self.assertEqual(fake.labels[(REPO, 8)], {"waiting"})

    def test_a_new_head_or_a_closed_gap_starts_again(self):
        from consumer import no_verdict

        fake = Fake(self)
        run = lambda head: no_verdict.after_no_verdict(
            ITEM, "prosecutor", no_verdict.TIMEOUT, head, lambda: None
        )
        self.assertEqual(
            [run(HEAD).action, run("b" * 40).action],
            [no_verdict.RETRY, no_verdict.RETRY],
        )
        self.assertEqual(run("b" * 40).action, no_verdict.WAIT)
        fake.gaps[900]["state"] = "closed"
        self.assertEqual(run("b" * 40).action, no_verdict.RETRY)

    def test_the_gaps_own_pr_does_not_wait_on_a_gap_that_waits_on_it(self):
        from consumer import no_verdict

        fake = Fake(self)
        fake.gaps[900] = {"title": no_verdict.GAP_TITLE, "body": "", "state": "open"}
        fake.records[(FLEET_REPO, 900)] = waiting.format_record(
            [(REPO, PR)], waiting.POST_MERGE_REASON
        )
        for _ in range(2):
            no_verdict.after_no_verdict(
                ITEM, "prosecutor", no_verdict.TIMEOUT, HEAD, lambda: None
            )
        self.assertEqual(fake.find_record(ITEM)[1]["targets"], [(FLEET_REPO, 901)])
        self.assertEqual(fake.needs_human, [])

    def test_the_gap_does_not_need_the_stalled_item_to_close(self):
        from consumer import no_verdict

        fake = Fake(self)
        bodies = []

        def gh(args, env=None):
            if args[1:3] == ["issue", "create"]:
                bodies.append(args[args.index("--body") + 1])
                return subprocess.CompletedProcess(
                    args, 0, f"https://github.com/{FLEET_REPO}/issues/900\n", ""
                )
            return subprocess.CompletedProcess(args, 0, "", "")

        real = patch.object(capability_gap, "file_capability_gap", REAL_FILE_GAP)
        with (
            real,
            patch.object(capability_gap, "_run", side_effect=gh),
            patch.object(capability_gap, "env_for", return_value={}),
        ):
            for _ in range(2):
                no_verdict.after_no_verdict(
                    ITEM, "prosecutor", no_verdict.TIMEOUT, HEAD, lambda: None
                )
        predictions = [
            i.prediction
            for i in live_instances.parse_live_instances(bodies[0], FLEET_REPO)
        ]
        self.assertEqual(predictions, [live_instances.LEAVES_NEEDS_HUMAN])
        self.assertEqual(fake.needs_human, [])

    def test_an_unrecordable_run_is_never_retried_or_parked(self):
        from consumer import no_verdict

        fake, retries = Fake(self), []
        fake.write_ok = False
        with self.assertRaises(pool.AgentDeferred):
            no_verdict.after_no_verdict(
                ITEM, "prosecutor", no_verdict.TIMEOUT, HEAD, lambda: retries.append(1)
            )
        self.assertEqual((retries, fake.needs_human), ([], []))


class UnreadableRecordTest(unittest.TestCase):
    """The record is written but cannot be read back: still one retry, however often the work is redelivered."""

    def setUp(self):
        self.fake = Fake(self)
        self.runs: list = []
        self.lose_reads = True

        def write_then_lose_reads(*a, **k):
            ok = self.fake.write_record(*a, **k)
            if ok and self.lose_reads:
                self.fake.read_ok = False
            return ok

        p = patch("consumer.waiting._write_record", side_effect=write_then_lose_reads)
        p.start()
        self.addCleanup(p.stop)

    def launch(self, timeout, result):
        self.runs.append(timeout)
        if len(self.runs) > 4:
            raise AssertionError("the retry is unbounded")
        return (None, "")

    def deliver(self, agent="decider"):
        """One delivery of the work: the Settled it ends with, or None when it is left for redelivery."""
        try:
            return no_verdict.settle(ITEM, agent, HEAD, self.launch)
        except pool.AgentDeferred:
            pool.clear_deferred()
            return None

    def assert_waits_once_readable(self):
        self.fake.read_ok, self.lose_reads = True, False
        settled = self.deliver()
        self.assertTrue(no_verdict.waited(settled.waiting))
        self.assertEqual(settled.value, (None, ""))
        self.assertEqual(len(self.runs), 2)
        self.assertEqual(self.fake.labels[(REPO, PR)], {"waiting"})
        record = self.fake.find_record(ITEM)[1]
        self.assertEqual(record["targets"], [(FLEET_REPO, 900)])
        self.assertEqual(
            (record["no_verdict"]["decider"]["runs"], list(self.fake.gaps)), (2, [900])
        )
        self.assertEqual(self.fake.needs_human, [])

    def test_a_read_that_keeps_failing_never_runs_the_agent_a_third_time(self):
        for _ in range(8):
            self.assertIsNone(self.deliver())
        self.assertEqual(len(self.runs), 2)
        self.assertEqual(
            self.runs[1], max(self.runs[0], dispatch.AGENT_TIMEOUT_CEILING_SECONDS)
        )
        self.assertEqual(self.fake.gaps, {})
        self.assert_waits_once_readable()

    def test_one_failed_read_after_the_retry_records_the_wait_without_a_run(self):
        self.lose_reads = False

        def launch_then_lose_the_read(timeout, result):
            value = self.launch(timeout, result)
            self.fake.read_ok = len(self.runs) != 2
            return value

        with self.assertRaises(pool.AgentDeferred):
            no_verdict.settle(ITEM, "decider", HEAD, launch_then_lose_the_read)
        pool.clear_deferred()
        self.assert_waits_once_readable()

    def test_reads_failing_from_the_start_still_allow_only_one_retry(self):
        self.fake.read_ok = False
        for _ in range(5):
            self.assertIsNone(self.deliver())
        self.assertEqual(len(self.runs), 2)
        self.assert_waits_once_readable()

    def test_an_unrecorded_wait_is_recorded_later_without_a_run(self):
        self.lose_reads = False
        with patch("consumer.capability_gap.file_capability_gap", return_value=None):
            for _ in range(4):
                self.assertIsNone(self.deliver())
        self.assertEqual(len(self.runs), 2)
        self.assert_waits_once_readable()

    def test_a_closed_gap_before_one_failed_read_still_allows_only_one_retry(self):
        self.lose_reads = False
        self.fake.gaps[899] = {"title": "old", "body": "", "state": "closed"}
        self.fake.records[(REPO, PR)] = waiting.format_record(
            [], "", no_verdict={"decider": {"input": HEAD, "runs": 2, "gap": 899}}
        )

        def launch_then_lose_the_read(timeout, result):
            value = self.launch(timeout, result)
            self.fake.read_ok = len(self.runs) != 1
            return value

        with self.assertRaises(pool.AgentDeferred):
            no_verdict.settle(ITEM, "decider", HEAD, launch_then_lose_the_read)
        pool.clear_deferred()
        self.fake.read_ok = True
        self.assertTrue(no_verdict.waited(self.deliver().waiting))
        self.assertEqual(len(self.runs), 2)

    def test_the_prosecutor_is_not_launched_again_either(self):
        def prosecute(*a, result, **k):
            self.launch(0, result)
            return None, "nothing"

        def deliver(*a, **k):
            """prosecute_pr(), then decide()'s route for a missing verdict, as poll._dispatch_pr() runs them."""
            result: dict = {}
            token = dispatch.prosecute_pr(REPO, PR, HEAD, "t", "b", result=result)
            self.assertIsNone(token)
            if result.get("waiting"):
                return result["waiting"]
            return decide(REPO, PR, token, HEAD).reason

        for p in (
            patch("consumer.dispatch.run_prosecution", side_effect=prosecute),
            patch("consumer.dispatch.checkout_pr", return_value=Path("/nowhere")),
            patch("consumer.dispatch.write_dispatch_status"),
            patch("consumer.dispatch.install_dependencies", return_value=""),
            patch("consumer.dispatch.env_for", return_value={}),
            patch("consumer.dispatch.fetch_claim_text", return_value="claim"),
            patch("consumer.dispatch.pr_owner_input_section", return_value=""),
            patch("consumer.dispatch.build_brief", return_value="brief"),
            patch("consumer.dispatch.post_comment"),
            patch("consumer.dispatch.dispatch_prosecutor_defects"),
            patch("consumer.dispatch.dispatch_prosecutor_remaining_scope"),
            patch("consumer.dispatch.cleanup"),
            patch("consumer.ci_evidence.pr_head_ci_evidence", return_value=""),
            patch("consumer.poll.redispatch_pr", side_effect=deliver),
        ):
            p.start()
            self.addCleanup(p.stop)

        for _ in range(8):
            with self.assertRaises(pool.AgentDeferred):
                deliver()
            pool.clear_deferred()
        self.assertEqual(len(self.runs), 2)
        self.fake.read_ok, self.lose_reads = True, False
        self.assertTrue(no_verdict.waited(deliver()))
        self.assertEqual(len(self.runs), 2)
        self.assertEqual(self.fake.labels[(REPO, PR)], {"waiting"})

    def test_a_retry_dispatched_separately_is_counted_too(self):
        retries: list = []

        def run():
            return no_verdict.after_no_verdict(
                ITEM,
                "prosecutor",
                no_verdict.TIMEOUT,
                HEAD,
                lambda: retries.append(1),
            ).action

        self.assertEqual(run(), no_verdict.RETRY)
        with self.assertRaises(pool.AgentDeferred):
            run()
        pool.clear_deferred()
        self.assertEqual(len(retries), 1)
        self.assertEqual(no_verdict.runs_on(ITEM, "prosecutor", HEAD), 2)

    def test_the_count_in_memory_ends_with_its_gap_a_verdict_or_a_new_input(self):
        self.lose_reads = False

        def run(head=HEAD):
            return no_verdict.after_no_verdict(
                ITEM, "decider", no_verdict.TIMEOUT, head, lambda: None
            ).action

        self.assertEqual([run(), run()], [no_verdict.RETRY, no_verdict.WAIT])
        self.fake.gaps[900]["state"] = "closed"
        self.assertEqual(run(), no_verdict.RETRY)
        self.assertEqual(run("b" * 40), no_verdict.RETRY)
        no_verdict.forget(ITEM, "decider")
        self.assertEqual(run("b" * 40), no_verdict.RETRY)


REAL_FILE_GAP = capability_gap.file_capability_gap

EPIC = 5
MILESTONE = (REPO, 3)
EPIC_ITEM = Item(REPO, EPIC, "epic")


class EpicCloserPathTest(unittest.TestCase):
    """The epic completion check's closer: never run twice on the same inputs once it has ended without a verdict
    twice, whether the re-check comes from a poller start or a check pass."""

    def setUp(self):
        self.fake = Fake(self)
        self.timeouts: list = []
        self.closed = {MILESTONE: "2026-12-01T00:00:00Z"}
        self.head, self.body, self.comments = HEAD, "the goal", []
        self.verdict = False
        self.drain_after = None
        self.fake.labels[(REPO, EPIC)] = {"waiting", "epic"}
        self.fake.records[(REPO, EPIC)] = waiting.format_record(
            [MILESTONE], "milestones"
        )
        workdir = tempfile.TemporaryDirectory()
        self.addCleanup(workdir.cleanup)
        self.workdir = Path(workdir.name)
        labels = lambda repo, n: set(self.fake.labels[(repo, n)])
        for p in (
            patch("consumer.waiting.read_target", side_effect=self.read_target),
            patch("consumer.waiting._gh_json", side_effect=self.gh_json),
            patch(
                "consumer.waiting.current_issue_view",
                side_effect=lambda r, n: (False, labels(r, n)),
            ),
            patch("consumer.epic.current_issue_labels", side_effect=labels),
            patch(
                "consumer.epic.fetch_raw_comments",
                side_effect=lambda *a: list(self.comments),
            ),
            patch("consumer.waiting._open_waiting", side_effect=self.open_waiting),
            patch("consumer.waiting._open_escalated", return_value=[]),
            patch(
                "consumer.waiting.waiting_with_checks",
                side_effect=lambda r: [Item(r, n) for n, _ in self.open_waiting(r)],
            ),
            patch("consumer.waiting.enter_stateless"),
            patch("consumer.waiting._fleet_issue_delivery", return_value=[]),
            patch("consumer.waiting._running_all", return_value=True),
            patch("consumer.extensions.check_pass_repo"),
            patch("consumer.stall.escalate_stalled", return_value=[]),
            patch("consumer.closure.recheck_closure", side_effect=self.closer),
            patch("consumer.closure._run", side_effect=self.run_agent),
            patch("consumer.closure.agent_env_for", return_value={}),
        ):
            p.start()
            self.addCleanup(p.stop)

    def read_target(self, target):
        if target in self.closed:
            return {"state": "closed", "labels": [], "is_pr": False}
        return self.fake.read_target(target)

    def gh_json(self, repo, args):
        parts = args[1].split("/")
        if parts[3] == "commits":
            return {"sha": self.head}
        target = (repo, int(parts[4]))
        return {
            "title": "an epic",
            "body": self.body,
            "closed_at": self.closed.get(target),
        }

    def open_waiting(self, repo):
        return [(EPIC, self.targets())] if repo == REPO else []

    def targets(self):
        return self.fake.find_record(EPIC_ITEM)[1]["targets"]

    def closer(self, repo, number):
        from consumer import closure

        if self.verdict:
            return "CLOSE: closed"
        token, _ = closure.run_closure_check(self.workdir, "brief", repo)
        return f"{token}: left open"

    def run_agent(self, args, cwd=None, env=None, timeout=None):
        self.timeouts.append(timeout)
        if len(self.timeouts) == self.drain_after:
            pool._local.deferred = True
            raise pool.AgentDeferred("self-deploy draining")
        raise subprocess.TimeoutExpired(args, timeout)

    def restart_and_check_pass(self):
        loop_breaker.reset()
        no_verdict.reset()
        pool.clear_deferred()
        waiting.recheck_all_waiting()
        waiting.check_pass()

    def killed_twice(self):
        waiting.recheck(EPIC_ITEM)
        self.assertEqual(self.timeouts, [600, 900])
        self.assertEqual(self.targets(), [MILESTONE, (FLEET_REPO, 900)])
        # The fake's transition() replaces every label; the real one keeps the `epic` flag.
        self.assertEqual(self.fake.labels[(REPO, EPIC)], {"waiting"})
        self.fake.labels[(REPO, EPIC)] = {"waiting", "epic"}

    def test_killed_twice_it_is_not_run_again_until_a_milestone_closes(self):
        self.killed_twice()
        self.restart_and_check_pass()
        self.assertEqual(self.timeouts, [600, 900])
        self.assertEqual(self.fake.needs_human, [])
        self.assertTrue(
            waiting.wait_on(EPIC_ITEM, [4], "another milestone", keep_state=True)
        )
        self.restart_and_check_pass()
        self.assertEqual(self.timeouts, [600, 900])  # still open
        self.closed[(REPO, 4)] = "2026-12-02T00:00:00Z"
        waiting.recheck(EPIC_ITEM)
        self.assertEqual(self.timeouts, [600, 900, 600, 900])
        self.assertEqual(self.targets(), [MILESTONE, (REPO, 4), (FLEET_REPO, 900)])
        self.restart_and_check_pass()
        self.assertEqual(len(self.timeouts), 4)
        self.assertEqual(self.fake.needs_human, [])

    def test_every_other_changed_input_runs_it_again(self):
        def owner_comments():
            self.comments.append(
                {
                    "id": 1,
                    "body": "try again",
                    "authorAssociation": "OWNER",
                    "author": {"login": "someone"},
                }
            )

        changes = {
            "new commit": lambda: setattr(self, "head", "b" * 40),
            "edited body": lambda: setattr(self, "body", "a new goal"),
            "owner comment": owner_comments,
            "milestone closed again": lambda: self.closed.update(
                {MILESTONE: "2026-12-03T00:00:00Z"}
            ),
            "blocker closed": lambda: self.fake.gaps[900].update(state="closed"),
        }
        self.killed_twice()
        for name, change in changes.items():
            with self.subTest(name):
                before = len(self.timeouts)
                change()
                waiting.recheck(EPIC_ITEM)
                self.assertEqual(self.timeouts[before:], [600, 900])
                self.fake.labels[(REPO, EPIC)] = {"waiting", "epic"}
                self.restart_and_check_pass()
                self.assertEqual(len(self.timeouts), before + 2)

    def test_a_fleet_comment_is_not_a_change(self):
        self.killed_twice()
        self.comments.append(
            {
                "id": 2,
                "body": "Closure check: NONE",
                "author": {"login": "biffo-fleet[bot]", "type": "Bot"},
            }
        )
        self.restart_and_check_pass()
        self.assertEqual(len(self.timeouts), 2)

    def test_a_verdict_on_changed_inputs_drops_the_gap_wait_and_the_count(self):
        self.killed_twice()
        self.head, self.verdict = "b" * 40, True
        waiting.recheck(EPIC_ITEM)
        record = self.fake.find_record(EPIC_ITEM)[1]
        self.assertEqual(record["targets"], [MILESTONE])
        self.assertNotIn("no_verdict", record)

    def test_a_retry_deferred_by_a_drain_runs_after_the_restart(self):
        self.drain_after = 2
        waiting.recheck(EPIC_ITEM)
        self.assertEqual(self.targets(), [MILESTONE])
        self.restart_and_check_pass()
        self.assertEqual(self.timeouts, [600, 900, 900])
        self.assertEqual(self.targets(), [MILESTONE, (FLEET_REPO, 900)])

    def test_a_wait_that_could_not_be_recorded_is_recorded_without_another_run(self):
        with patch("consumer.waiting.wait_on", return_value=False):
            waiting.recheck(EPIC_ITEM)
        self.assertEqual(self.targets(), [MILESTONE])
        self.restart_and_check_pass()
        self.assertEqual(len(self.timeouts), 2)
        self.assertEqual(self.targets(), [MILESTONE, (FLEET_REPO, 900)])

    def test_runs_the_record_never_held_are_not_repeated_once_it_is_readable(self):
        def run_then_lose_reads(*a, **k):
            try:
                self.run_agent(*a, **k)
            finally:
                self.fake.read_ok = False

        with patch("consumer.closure._run", side_effect=run_then_lose_reads):
            for _ in range(2):
                self.fake.read_ok = True
                pool.clear_deferred()
                waiting.recheck(EPIC_ITEM)
        self.assertEqual(self.timeouts, [600, 900])
        self.fake.read_ok = True
        pool.clear_deferred()
        waiting.recheck(EPIC_ITEM)
        self.assertEqual(self.timeouts, [600, 900])
        self.assertEqual(self.targets(), [MILESTONE, (FLEET_REPO, 900)])

    def test_unreadable_inputs_run_nothing(self):
        with patch("consumer.epic.fetch_raw_comments", return_value=None):
            waiting.recheck(EPIC_ITEM)
        self.assertEqual(self.timeouts, [])


class EpicCloserOutsideTheCompletionCheckTest(unittest.TestCase):
    """The closer runs made outside the completion check (a stalled wait's release, an owner comment, a spent timed
    wait), through the real recheck_closure(): they are counted under the same inputs, so no later check pass or
    startup re-check repeats them."""

    # The completion check's world, with its stubbed recheck_closure() replaced by the real one.
    read_target = EpicCloserPathTest.read_target
    gh_json = EpicCloserPathTest.gh_json
    open_waiting = EpicCloserPathTest.open_waiting
    targets = EpicCloserPathTest.targets
    run_agent = EpicCloserPathTest.run_agent
    restart_and_check_pass = EpicCloserPathTest.restart_and_check_pass
    closer = EpicCloserPathTest.closer

    def setUp(self):
        from consumer import closure
        from consumer.owner_comments import OwnerInput

        real = closure.recheck_closure
        EpicCloserPathTest.setUp(self)
        workdir = self.workdir

        def output_path(prefix):
            return Path(tempfile.mkdtemp(dir=workdir)) / f"{prefix}.json"

        labels = lambda repo, n: set(self.fake.labels[(repo, n)])
        for name, fake in {
            "consumer.closure.recheck_closure": real,
            "consumer.closure.fetch_issue": lambda *a: {
                "title": "an epic",
                "body": self.body,
            },
            "consumer.escalate._default_branch": lambda *a: "main",
            "consumer.closure.checkout_pr": lambda *a, **k: workdir,
            "consumer.closure.agent_output_path": output_path,
            "consumer.closure.cleanup": lambda *a, **k: None,
            "consumer.closure.write_dispatch_status": lambda *a, **k: None,
            "consumer.closure.install_dependencies": lambda *a, **k: "",
            "consumer.closure.env_for": lambda *a: {},
            "consumer.closure.owner_input": lambda *a, **k: OwnerInput([], ""),
            "consumer.closure.with_fleet_record": lambda *a: "",
            "consumer.closure.fleet_evidence_for": lambda *a: "",
            "consumer.closure.default_branch_ci_evidence": lambda *a: "",
            "consumer.closure.build_closure_brief": lambda *a, **k: "brief",
            "consumer.closure._open_milestones": lambda *a: [],
            "consumer.closure.post_issue_comment": lambda *a: True,
            "consumer.waiting.current_issue_labels": labels,
            "consumer.epic_state.current_issue_labels": labels,
            "consumer.poll.current_issue_labels": labels,
            "consumer.poll._default_branch": lambda *a: "main",
            "consumer.poll.current_issue_view": lambda r, n: (False, labels(r, n)),
            "consumer.waiting._stall_is_current": lambda item: True,
            "consumer.waiting.transition": self.keep_flag,
            "consumer.transition.transition": self.keep_flag,
        }.items():
            p = patch(name, fake)
            p.start()
            self.addCleanup(p.stop)

    def keep_flag(self, item, state, *a, **k):
        """Fake.transition() replaces every label; the real one keeps the `epic` flag."""
        flags = self.fake.labels.get((item.repo, item.number), set()) & {"epic"}
        self.fake.transition(item, state)
        self.fake.labels[(item.repo, item.number)] |= flags
        return True

    def park(self, labels, reason="milestones", **extras):
        self.fake.labels[(REPO, EPIC)] = set(labels)
        self.fake.records[(REPO, EPIC)] = waiting.format_record(
            [MILESTONE], reason, **extras
        )

    def comment(self):
        comment = {
            "id": 1,
            "body": "try again",
            "authorAssociation": "OWNER",
            "author": {"login": "someone"},
        }
        self.comments.append(comment)
        labels = [{"name": n} for n in self.fake.labels[(REPO, EPIC)]]
        issue = {
            "title": "an epic",
            "body": self.body,
            "labels": [n["name"] for n in labels],
            "state": "open",
        }
        return poll.owner_reply(Item(REPO, EPIC), comment, issue=issue)

    def assert_waits_and_is_not_run_again(self):
        self.assertEqual(self.timeouts, [600, 900])
        self.assertEqual(self.targets(), [MILESTONE, (FLEET_REPO, 900)])
        self.assertEqual(self.fake.labels[(REPO, EPIC)], {"waiting", "epic"})
        self.restart_and_check_pass()
        waiting.recheck(EPIC_ITEM)
        self.assertEqual(self.timeouts, [600, 900])
        self.assertEqual(self.fake.needs_human, [])

    def test_a_stalled_wait_release(self):
        self.park({"needs-human", "epic"}, stall={"escalated_at": 1.0})
        out = waiting.recheck(EPIC_ITEM)
        self.assertTrue(out.startswith("released to the epic closer"), out)
        self.assertNotIn(
            "escalated_at", self.fake.find_record(EPIC_ITEM)[1].get("stall") or {}
        )
        self.assert_waits_and_is_not_run_again()

    def test_a_stalled_wait_release_whose_retry_is_deferred_keeps_the_marker(self):
        self.park({"needs-human", "epic"}, stall={"escalated_at": 1.0})
        self.drain_after = 2
        out = waiting.recheck(EPIC_ITEM)
        self.assertIn("retried on the next pass", out)
        self.assertIn("escalated_at", self.fake.find_record(EPIC_ITEM)[1]["stall"])
        pool.clear_deferred()
        waiting.recheck(EPIC_ITEM)
        self.assertEqual(self.timeouts, [600, 900, 900])
        self.assertEqual(self.targets(), [MILESTONE, (FLEET_REPO, 900)])

    def test_an_owner_comment_on_a_parked_epic(self):
        self.park({"needs-human", "epic"})
        self.comment()
        self.assert_waits_and_is_not_run_again()

    def test_an_owner_comment_whose_retry_is_deferred_stays_queued(self):
        self.park({"needs-human", "epic"})
        self.drain_after = 2
        with self.assertRaises(pool.AgentDeferred):
            self.comment()
        pool.clear_deferred()
        self.comments.clear()  # the redelivery is the same comment
        self.comment()
        self.assertEqual(self.timeouts, [600, 900, 900])
        self.assertEqual(self.targets(), [MILESTONE, (FLEET_REPO, 900)])

    def test_an_owner_comment_on_an_epic_waiting_for_its_closer(self):
        self.park({"waiting", "epic"}, waiting.CLOSER_PENDING_REASON)
        self.comment()
        self.assert_waits_and_is_not_run_again()

    def test_an_owner_comment_runs_a_parked_epic_still_holding_the_gap_wait(self):
        self.park({"needs-human", "epic"})
        self.comment()
        self.fake.labels[(REPO, EPIC)] = {"needs-human", "epic"}
        self.comments[0]["body"] = "try once more"
        self.comment()
        self.assertEqual(self.timeouts, [600, 900, 600, 900])
        self.assertEqual(self.targets(), [MILESTONE, (FLEET_REPO, 900)])

    def test_a_released_wait_on_checks_alone_runs_again_once_the_gap_closes(self):
        self.park({"needs-human", "epic"}, stall={"escalated_at": 1.0})
        self.fake.records[(REPO, EPIC)] = waiting.format_record(
            [],
            "a run",
            checks=[("release_published", (REPO, "v1"))],
            stall={"escalated_at": 1.0},
        )
        with patch("consumer.waiting.check_met", return_value=True):
            waiting.recheck(EPIC_ITEM)
            waiting.recheck(EPIC_ITEM)
            self.assertEqual(
                (self.timeouts, self.targets()), ([600, 900], [(FLEET_REPO, 900)])
            )
            self.fake.gaps[900]["state"] = "closed"
            waiting.recheck(EPIC_ITEM)
        self.assertEqual(self.timeouts, [600, 900, 600, 900])

    def test_a_spent_timed_wait(self):
        self.park(
            {"waiting", "epic"},
            waiting.CLOSER_PENDING_REASON,
            stall={"timed_exhausted": True},
        )
        waiting.wake_spent_waits(REPO)
        self.assert_waits_and_is_not_run_again()


class MilestonelessEpicCloserTest(unittest.TestCase):
    """An epic with no milestones whose closer was killed twice outside epic.py's count (a new epic's cold closure
    check, an owner comment), through the real recheck_closure(): the completion check leaves its gap wait alone, and
    the recorded resume step runs when the gap closes."""

    read_target = EpicCloserPathTest.read_target
    gh_json = EpicCloserPathTest.gh_json
    targets = EpicCloserPathTest.targets
    run_agent = EpicCloserPathTest.run_agent
    restart_and_check_pass = EpicCloserPathTest.restart_and_check_pass
    closer = EpicCloserPathTest.closer
    keep_flag = EpicCloserOutsideTheCompletionCheckTest.keep_flag
    comment = EpicCloserOutsideTheCompletionCheckTest.comment

    def open_waiting(self, repo):
        labels = self.fake.labels.get((REPO, EPIC), set())
        return [(EPIC, self.targets())] if repo == REPO and "waiting" in labels else []

    def setUp(self):
        EpicCloserOutsideTheCompletionCheckTest.setUp(self)
        self.fake.records.clear()
        self.fake.labels[(REPO, EPIC)] = {"epic"}
        self.triaged: list = []
        for name, fake in {
            "consumer.waiting.migrate_issue": lambda *a: False,
            "consumer.poll._is_waiting": lambda *a: False,
            "consumer.triage.check_ready_for_triage": self.triage,
            "consumer.poll.check_ready_for_triage": self.triage,
        }.items():
            p = patch(name, fake)
            p.start()
            self.addCleanup(p.stop)

    def triage(self, repo, number, *a, **k):
        self.triaged.append((repo, number))
        return "EPIC: planned"

    def entry(self):
        return self.fake.find_record(EPIC_ITEM)[1]["no_verdict"]["closer"]

    def assert_held(self, resume):
        self.assertEqual(self.timeouts, [600, 900])
        self.assertEqual(self.targets(), [(FLEET_REPO, 900)])
        self.restart_and_check_pass()
        waiting.recheck(EPIC_ITEM)
        self.assertEqual(self.timeouts, [600, 900], "closer re-run on unchanged inputs")
        self.assertEqual(self.targets(), [(FLEET_REPO, 900)])
        self.assertEqual(self.entry()["resume"], resume)
        self.assertEqual(self.fake.needs_human, [])

    def cold_check(self):
        out = poll.dispatch_issue_triage(
            REPO, EPIC, "an epic", self.body, "main", "test"
        )
        self.assertIn("NO_VERDICT:", out)
        self.fake.labels[(REPO, EPIC)] = {"waiting", "epic"}

    def test_a_new_epics_cold_check_is_not_repeated_and_resumes_intake(self):
        self.cold_check()
        self.assert_held("intake")
        self.assertEqual(self.triaged, [])
        self.fake.gaps[900]["state"] = "closed"
        waiting.recheck(EPIC_ITEM)
        # The gap closed: the intake step runs, its cold check on a fresh count.
        self.assertEqual(self.timeouts, [600, 900, 600, 900])
        self.assertEqual(self.targets(), [(FLEET_REPO, 901)])
        self.restart_and_check_pass()
        waiting.recheck(EPIC_ITEM)
        self.assertEqual(len(self.timeouts), 4, "closer re-run on unchanged inputs")
        self.assertEqual(self.entry()["resume"], "intake")
        self.fake.gaps[901]["state"] = "closed"
        waiting.recheck(EPIC_ITEM)
        self.assertEqual(len(self.timeouts), 6)
        self.assertEqual(self.targets(), [(FLEET_REPO, 902)])

    def test_a_resumed_retry_deferred_by_a_drain_keeps_the_resume_step(self):
        self.cold_check()
        self.fake.gaps[900]["state"] = "closed"
        self.drain_after = 4  # the resumed step's retry
        waiting.recheck(EPIC_ITEM)
        self.assertEqual(self.entry()["resume"], "intake")
        self.restart_and_check_pass()
        self.assertEqual(self.timeouts, [600, 900, 600, 900, 900])
        self.assertEqual(self.targets(), [(FLEET_REPO, 901)])
        self.restart_and_check_pass()
        self.assertEqual(len(self.timeouts), 5)
        self.assertEqual(self.entry()["resume"], "intake")
        self.assertEqual(self.triaged, [])
        self.assertEqual(self.fake.needs_human, [])

    def test_a_spent_timed_wait_does_not_repeat_it(self):
        self.cold_check()
        self.assertTrue(
            waiting.update_record(EPIC_ITEM, stall={"timed_exhausted": True})
        )
        waiting.wake_spent_waits(REPO)
        self.assert_held("intake")

    def test_a_retry_that_reaches_a_verdict_leaves_nothing_to_resume(self):
        def run(workdir, brief, repo, timeout=None, result=None):
            self.timeouts.append(timeout)
            if len(self.timeouts) == 1:
                result["cause"] = "timeout"
                return None, ""
            return "NOT_CLOSE", ""

        with patch("consumer.closure.run_closure_check", run):
            out = poll.dispatch_issue_triage(
                REPO, EPIC, "an epic", self.body, "main", "test"
            )
        self.assertEqual(out, "EPIC: planned")  # the cold check passed on to triage
        self.assertEqual(self.timeouts, [600, 900])
        self.assertEqual(self.fake.gaps, {})
        self.assertNotIn("no_verdict", self.fake.find_record(EPIC_ITEM)[1])

    def test_an_owner_comment_on_an_epic_waiting_for_its_closer_on_checks(self):
        self.fake.labels[(REPO, EPIC)] = {"waiting", "epic"}
        check = ("release_published", (REPO, "v1"))
        self.fake.records[(REPO, EPIC)] = waiting.format_record(
            [], waiting.CLOSER_PENDING_REASON, checks=[check]
        )
        with patch("consumer.waiting.check_met", return_value=False):
            self.comment()
            self.assert_held("closer")
            self.fake.gaps[900]["state"] = "closed"
            self.restart_and_check_pass()
            self.assertEqual(self.timeouts, [600, 900])  # its check is still unmet
        with patch("consumer.waiting.check_met", return_value=True):
            waiting.recheck(EPIC_ITEM)
        self.assertEqual(self.timeouts, [600, 900, 600, 900])

    def resumed_closer_waits_on_a_new_check(self, killed_again=False):
        """The epic waits for its closer on a check; an owner comment runs the closer, killed twice; the gap closes
        and the check is met; the resumed closer (on its retry when `killed_again`) waits on a new, unmet check."""
        old = ("release_published", (REPO, "v1"))
        new = ("release_published", (REPO, "v2"))
        self.fake.labels[(REPO, EPIC)] = {"waiting", "epic"}
        self.fake.records[(REPO, EPIC)] = waiting.format_record(
            [], waiting.CLOSER_PENDING_REASON, checks=[old]
        )
        with patch("consumer.waiting.check_met", return_value=False):
            self.comment()
        self.fake.gaps[900]["state"] = "closed"

        def run(workdir, brief, repo, timeout=None, result=None):
            self.timeouts.append(timeout)
            if killed_again and len(self.timeouts) == 3:
                result["cause"] = "timeout"
                return None, ""
            text = "### Pending\n- the next release -- waits on: release_published(o/r, v2)\n"
            return "UNVERIFIED", text

        for p in (
            patch("consumer.closure.run_closure_check", run),
            patch(
                "consumer.waiting._runnable_checks",
                lambda checks: (checks, False, ""),
            ),
            patch("consumer.waiting.check_met", lambda check: check == old),
        ):
            p.start()
            self.addCleanup(p.stop)
        waiting.recheck(EPIC_ITEM)
        return new

    def assert_not_run_while_unmet(self, check, timeouts):
        self.assertEqual(self.timeouts, timeouts)
        self.restart_and_check_pass()
        waiting.recheck(EPIC_ITEM)
        self.assertEqual(
            self.timeouts, timeouts, "closer re-run while its new check is unmet"
        )
        record = self.fake.find_record(EPIC_ITEM)[1]
        self.assertEqual((record["targets"], record["checks"]), ([], [check]))
        self.assertNotIn("closer", record.get("no_verdict") or {})
        self.assertEqual(self.fake.labels[(REPO, EPIC)], {"waiting", "epic"})
        self.assertEqual(self.fake.needs_human, [])

    def closer_waiting_on(self, *checks):
        """The epic waits for its closer on `checks` alone; returns the (mutable) set of those that are met. Each
        closer run reaches a verdict that closes the epic."""
        self.fake.labels[(REPO, EPIC)] = {"waiting", "epic"}
        self.fake.records[(REPO, EPIC)] = waiting.format_record(
            [], waiting.CLOSER_PENDING_REASON, checks=list(checks)
        )
        met: set = set()

        def recheck_closure(repo, number):
            self.timeouts.append((repo, number))
            self.fake.labels[(REPO, EPIC)] = {"epic"}
            return "CLOSE: closed"

        for p in (
            patch("consumer.closure.recheck_closure", recheck_closure),
            patch("consumer.waiting.check_met", lambda check: check in met),
        ):
            p.start()
            self.addCleanup(p.stop)
        return met

    def test_the_closer_runs_once_when_every_check_is_met(self):
        first = ("release_published", (REPO, "v1"))
        second = ("release_published", (REPO, "v2"))
        met = self.closer_waiting_on(first, second)
        waiting.recheck(EPIC_ITEM)
        met.add(first)
        waiting.recheck(EPIC_ITEM)
        self.assertEqual(self.timeouts, [], "closer run while a check is unmet")
        met.add(second)
        waiting.recheck(EPIC_ITEM)
        waiting.recheck(EPIC_ITEM)
        self.assertEqual(self.timeouts, [(REPO, EPIC)])

    def timed_wait(self, recheck_at, runs):
        """The epic waits for nothing but a timed re-check; `runs` collects its closer runs."""
        self.fake.labels[(REPO, EPIC)] = {"waiting", "epic"}
        self.fake.records[(REPO, EPIC)] = waiting.format_record(
            [], waiting.CLOSER_PENDING_REASON, recheck_at=recheck_at, timed_rechecks=1
        )

        def recheck_closure(repo, number):
            runs.append((repo, number))
            return "UNVERIFIED: still waiting"

        # waiting_with_checks() selects a record with `recheck_at`.
        def with_checks(repo):
            timed = repo == REPO and "recheck_at" in self.fake.find_record(EPIC_ITEM)[1]
            return [EPIC_ITEM] if timed else []

        for p in (
            patch("consumer.closure.recheck_closure", recheck_closure),
            patch("consumer.waiting.waiting_with_checks", with_checks),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_a_due_timed_wait_runs_the_closer_once(self):
        runs: list = []
        self.timed_wait(1.0, runs)
        out = waiting.check_pass()
        self.assertIn(
            f"{REPO}#{EPIC}: timed re-check due: UNVERIFIED: still waiting", out
        )
        waiting.check_pass()
        self.assertEqual(runs, [(REPO, EPIC)])
        self.assertNotIn("recheck_at", self.fake.find_record(EPIC_ITEM)[1])

    def test_a_timed_wait_not_yet_due_does_not_run_the_closer(self):
        runs: list = []
        later = time.time() + 3600
        self.timed_wait(later, runs)
        self.assertEqual(
            waiting.recheck(EPIC_ITEM), "still waiting until its timed re-check"
        )
        waiting.check_pass()
        self.assertEqual(runs, [])
        self.assertEqual(self.fake.find_record(EPIC_ITEM)[1]["recheck_at"], later)

    def test_a_new_timed_wait_the_closer_records_is_kept(self):
        self.timed_wait(1.0, [])
        runs: list = []

        def recheck_closure(repo, number):
            runs.append((repo, number))
            self.assertTrue(waiting.wait_until(EPIC_ITEM))
            return "UNVERIFIED: waiting for a timed re-check"

        with patch("consumer.closure.recheck_closure", recheck_closure):
            waiting.recheck(EPIC_ITEM)
            waiting.recheck(EPIC_ITEM)
        self.assertEqual(runs, [(REPO, EPIC)])
        record = self.fake.find_record(EPIC_ITEM)[1]
        self.assertGreater(record["recheck_at"], time.time())
        self.assertEqual(record["timed_rechecks"], 2)

    def test_a_due_timed_wait_whose_closer_raised_stays_due(self):
        self.timed_wait(1.0, [])
        with (
            patch("consumer.closure.recheck_closure", side_effect=RuntimeError("gh")),
            self.assertRaises(RuntimeError),
        ):
            waiting.recheck(EPIC_ITEM)
        self.assertEqual(self.fake.find_record(EPIC_ITEM)[1]["recheck_at"], 1.0)

    def test_a_due_timed_closer_without_a_verdict_is_counted(self):
        self.fake.labels[(REPO, EPIC)] = {"waiting", "epic"}
        self.fake.records[(REPO, EPIC)] = waiting.format_record(
            [], waiting.CLOSER_PENDING_REASON, recheck_at=1.0, timed_rechecks=1
        )
        waiting.recheck(EPIC_ITEM)
        self.assertEqual(self.timeouts, [600, 900])
        self.assertEqual(self.targets(), [(FLEET_REPO, 900)])
        self.restart_and_check_pass()
        waiting.recheck(EPIC_ITEM)
        self.assertEqual(self.timeouts, [600, 900], "closer re-run on unchanged inputs")

    def test_a_due_timed_closer_whose_retry_is_deferred_stays_due(self):
        self.fake.labels[(REPO, EPIC)] = {"waiting", "epic"}
        self.fake.records[(REPO, EPIC)] = waiting.format_record(
            [], waiting.CLOSER_PENDING_REASON, recheck_at=1.0, timed_rechecks=1
        )
        self.drain_after = 2
        waiting.recheck(EPIC_ITEM)
        self.assertEqual(self.fake.find_record(EPIC_ITEM)[1]["recheck_at"], 1.0)
        pool.clear_deferred()
        waiting.recheck(EPIC_ITEM)
        self.assertEqual(self.timeouts, [600, 900, 900])
        self.assertEqual(self.targets(), [(FLEET_REPO, 900)])

    def test_a_cut_off_closer_step_runs_again_at_startup(self):
        self.closer_waiting_on()  # its met checks were dropped by a step that never finished
        with patch("consumer.transition._labels_of", lambda item: {"waiting", "epic"}):
            self.restart_and_check_pass()
        self.assertEqual(self.timeouts, [(REPO, EPIC)])

    def test_the_resumed_closers_new_check_runs_it_once_when_met(self):
        self.resumed_closer_waits_on_a_new_check()
        with patch("consumer.waiting.check_met", return_value=False):
            waiting.recheck(EPIC_ITEM)
        self.assertEqual(self.timeouts, [600, 900, 600])
        runs: list = []

        def recheck_closure(repo, number):
            runs.append((repo, number))
            self.fake.labels[(REPO, EPIC)] = {"epic"}
            return "CLOSE: closed"

        with (
            patch("consumer.waiting.check_met", return_value=True),
            patch("consumer.closure.recheck_closure", recheck_closure),
        ):
            waiting.recheck(EPIC_ITEM)
            waiting.recheck(EPIC_ITEM)
        self.assertEqual(runs, [(REPO, EPIC)])

    def test_a_resumed_verdict_is_not_repeated_while_its_new_check_is_unmet(self):
        check = self.resumed_closer_waits_on_a_new_check()
        self.assert_not_run_while_unmet(check, [600, 900, 600])

    def test_a_verdict_on_the_resumed_retry_is_not_repeated_either(self):
        check = self.resumed_closer_waits_on_a_new_check(killed_again=True)
        self.assert_not_run_while_unmet(check, [600, 900, 600, 900])


class ProsecutorPathTest(unittest.TestCase):
    def setUp(self):
        self.fake = Fake(self)
        self.timeouts: list = []
        self.error = lambda args, timeout: subprocess.TimeoutExpired(args, timeout)
        workdir = tempfile.TemporaryDirectory()
        self.addCleanup(workdir.cleanup)
        for p in (
            patch.object(dispatch, "_run", side_effect=self.run_agent),
            patch.object(dispatch, "checkout_pr", return_value=Path(workdir.name)),
            patch.object(dispatch, "cleanup"),
            patch.object(dispatch, "install_dependencies", return_value=""),
            patch.object(dispatch, "env_for", return_value={}),
            patch.object(dispatch, "agent_env_for", return_value={}),
            patch.object(dispatch, "fetch_claim_text", return_value="claim"),
            patch.object(dispatch, "pr_owner_input_section", return_value=""),
            patch.object(dispatch, "build_brief", return_value="brief"),
            patch.object(dispatch, "post_comment", return_value=True),
            patch.object(dispatch, "dispatch_prosecutor_defects"),
            patch.object(dispatch, "dispatch_prosecutor_remaining_scope"),
            patch("consumer.ci_evidence.pr_head_ci_evidence", return_value=""),
            patch("consumer.decide.pr_diff", return_value=""),
            patch(
                "consumer.decide.current_head_sha",
                side_effect=lambda *a: self.fake.head,
            ),
            patch.object(poll, "pr_diff", return_value="diff"),
            patch.object(poll, "fetch_pr", side_effect=self.fetch_pr),
        ):
            p.start()
            self.addCleanup(p.stop)

    def run_agent(self, args, cwd=None, env=None, timeout=None):
        self.timeouts.append(timeout)
        raise self.error(args, timeout)

    def fetch_pr(self, repo, number):
        return {
            "state": "OPEN",
            "headRefOid": self.fake.head,
            "headRefName": "agent/1",
            "title": "t",
            "body": "",
            "baseRefName": "main",
            "labels": [{"name": n} for n in self.fake.labels.get((repo, number), ())],
        }

    def dispatch(self):
        return poll.dispatch_pr(REPO, PR, HEAD, "agent/1", "t", "", "main")

    def test_a_timeout_is_retried_once_with_more_time_then_waits_and_never_needs_a_human(
        self,
    ):
        self.assertIsNone(self.dispatch())
        self.assertEqual(self.timeouts, [600, 900])
        self.assertEqual(self.fake.labels[(REPO, PR)], {"waiting"})
        self.assertEqual(self.fake.find_record(ITEM)[1]["targets"], [(FLEET_REPO, 900)])
        self.assertEqual(self.fake.needs_human, [])
        self.assertIn("(timeout)", self.fake.find_record(ITEM)[1]["reason"])

    def assert_retried_then_waiting(self):
        self.assertEqual(self.timeouts, [600, 900])
        self.assertEqual(self.fake.labels[(REPO, PR)], {"waiting"})
        self.assertIn((FLEET_REPO, 900), self.fake.find_record(ITEM)[1]["targets"])
        self.assertEqual(self.fake.needs_human, [])

    def current_labels(self, repo, number):
        return sorted(self.fake.labels.get((repo, number), ()))

    def test_an_owner_reply_on_a_needs_human_pr_is_retried_then_waits(self):
        self.fake.labels[(REPO, PR)] = {"needs-human"}
        with patch("consumer.decide.current_labels", side_effect=self.current_labels):
            poll.owner_reply(ITEM, {"body": "look again"})
        self.assert_retried_then_waiting()

    def test_a_push_to_a_needs_human_pr_is_retried_then_waits(self):
        self.fake.labels[(REPO, PR)] = {"needs-human"}
        with patch("consumer.decide.current_labels", side_effect=self.current_labels):
            self.dispatch()
        self.assert_retried_then_waiting()

    def test_a_push_to_a_waiting_pr_is_retried_then_also_waits_on_the_gap(self):
        self.fake.labels[(REPO, PR)] = {"waiting"}
        self.fake.records[(REPO, PR)] = waiting.format_record([(REPO, 3)], "blocked")
        with patch("consumer.decide.current_labels", side_effect=self.current_labels):
            self.dispatch()
        self.assert_retried_then_waiting()
        self.assertIn((REPO, 3), self.fake.find_record(ITEM)[1]["targets"])

    def test_a_forced_run_never_falls_back_to_the_cached_verdict(self):
        poll.save_verdict(
            REPO, PR, poll.pr_diff_fingerprint(REPO, PR), HEAD, "SURVIVES", "old"
        )
        with patch("consumer.decide.merge") as merge, \
                patch("consumer.decide.current_labels", side_effect=self.current_labels):  # no labels: stateless
            poll.owner_reply(ITEM, {"body": "do not merge: X was dropped"})
        self.assert_retried_then_waiting()
        merge.assert_not_called()
        # Nor does the dispatch that follows the wait's release.
        self.assertIsNone(poll.stored_verdict(REPO, PR))

    def prosecutor_runs(self, *outcomes):
        """Each prosecutor run takes the next outcome: a timeout, or a verdict token."""
        left = list(outcomes)

        def run(workdir, brief, repo, timeout=None, result=None):
            self.timeouts.append(timeout)
            outcome = left.pop(0)
            if outcome == "timeout":
                result["cause"] = "timeout"
                return None, ""
            return outcome, "reasoning"

        p = patch.object(dispatch, "run_prosecution", side_effect=run)
        p.start()
        self.addCleanup(p.stop)
        return left

    def test_a_retry_that_reaches_a_verdict_clears_the_count(self):
        left = self.prosecutor_runs("timeout", "SURVIVES", "timeout", "SURVIVES")
        with (
            patch("consumer.decide.merge", return_value=True) as merge,
            patch("consumer.decide.open_high_severity_codeql_alerts", return_value=[]),
            patch("consumer.decide.squash_body_with_trailers", return_value=None),
            patch.object(poll, "_no_dead_end"),
        ):
            self.dispatch()
            self.assertNotIn("no_verdict", self.fake.find_record(ITEM)[1])
            # A forced re-prosecution of the same head that fails once is retried again.
            poll.redispatch_pr(REPO, PR, "owner reply", force_prosecute=True)
        self.assertEqual(left, [])
        self.assertEqual(self.timeouts, [600, 900, 600, 900])
        self.assertEqual(merge.call_count, 2)
        self.assertEqual((self.fake.gaps, self.fake.needs_human), ({}, []))

    def reprosecute(self, *outcomes, links=None):
        """Dispatches the PR with no remaining-scope marker unless `links` says otherwise."""
        left = self.prosecutor_runs(*outcomes)
        with (
            patch("consumer.decide.filed_issue_links", return_value=links),
            patch("consumer.decide.merge", return_value=True) as merge,
            patch("consumer.decide.open_high_severity_codeql_alerts", return_value=[]),
            patch("consumer.decide.squash_body_with_trailers", return_value=None),
            patch.object(poll, "_no_dead_end"),
        ):
            self.dispatch()
        self.assertEqual(left, [])
        return merge

    def test_a_scope_reprosecution_that_keeps_dying_is_retried_once_then_waits(self):
        merge = self.reprosecute(*["SURVIVES-INCOMPLETE", "timeout"] * 2)
        # The retry's runs both get more time: the one that died is the re-prosecution.
        self.assertEqual(self.timeouts, [600, 600, 900, 900])
        self.assertEqual(self.fake.labels[(REPO, PR)], {"waiting"})
        self.assertEqual(self.fake.find_record(ITEM)[1]["targets"], [(FLEET_REPO, 900)])
        self.assertEqual((list(self.fake.gaps), self.fake.needs_human), ([900], []))
        merge.assert_not_called()

    def test_a_first_run_dying_between_scope_failures_does_not_restart_their_count(
        self,
    ):
        self.reprosecute(
            "SURVIVES-INCOMPLETE",
            "timeout",
            "timeout",
            "SURVIVES-INCOMPLETE",
            "timeout",
        )
        self.assertEqual(self.fake.labels[(REPO, PR)], {"waiting"})
        self.assertEqual((list(self.fake.gaps), self.fake.needs_human), ([900], []))

    def test_an_ordinary_verdict_or_a_scope_verdict_clears_the_scope_count(self):
        for outcomes in (
            ("SURVIVES-INCOMPLETE", "timeout", "SURVIVES"),
            ("SURVIVES-INCOMPLETE", "timeout", "SURVIVES-INCOMPLETE", "SURVIVES"),
        ):
            with self.subTest(outcomes=outcomes):
                merge = self.reprosecute(*outcomes)
                merge.assert_called_once()
                self.assertNotIn("no_verdict", self.fake.find_record(ITEM)[1])
                self.assertEqual((self.fake.gaps, self.fake.needs_human), ({}, []))
                self.doCleanups()
                self.setUp()

    def test_a_verdict_is_kept_when_the_count_cannot_be_cleared(self):
        self.prosecutor_runs("SURVIVES")
        with patch("consumer.no_verdict.forget", side_effect=RuntimeError("gh")):
            token = dispatch.prosecute_pr(REPO, PR, HEAD, "t")
        self.assertEqual(token, "SURVIVES")

    def test_a_drain_deferring_the_retry_does_not_count_and_a_restart_keeps_the_count(
        self,
    ):
        def timeout_then_drain(args, timeout):
            if len(self.timeouts) == 1:
                return subprocess.TimeoutExpired(args, timeout)
            pool._local.deferred = True
            return pool.AgentDeferred("self-deploy draining")

        self.error = timeout_then_drain
        self.dispatch()
        self.assertEqual(self.fake.runs(), 1)
        self.assertEqual((self.fake.gaps, self.fake.needs_human), ({}, []))
        pool.clear_deferred()
        self.error = lambda args, timeout: subprocess.TimeoutExpired(args, timeout)
        loop_breaker.reset()  # the restarted poller
        no_verdict.reset()
        self.dispatch()
        self.assertEqual(self.timeouts, [600, 900, 900])
        self.assertEqual(self.fake.labels[(REPO, PR)], {"waiting"})

    def test_no_verdict_never_reads_the_diff_or_merges(self):
        with (
            patch("consumer.decide.pr_diff", return_value=None),
            patch("consumer.decide.merge") as merge,
            patch.object(poll, "redispatch_pr"),
        ):
            decision = decide(REPO, PR, None, HEAD)
        merge.assert_not_called()
        self.assertFalse(decision.merged)
        self.assertEqual(self.fake.needs_human, [])

    def test_a_repo_whose_limit_is_past_the_ceiling_keeps_its_own(self):
        from consumer import no_verdict

        self.fake.records[(REPO, PR)] = waiting.format_record(
            [], "", no_verdict={"prosecutor": {"input": HEAD, "runs": 1}}
        )
        with patch.dict(dispatch.AGENT_TIMEOUT_OVERRIDES, {REPO: 950}):
            self.assertEqual(no_verdict.run_timeout(ITEM, "prosecutor", HEAD), 950)


class VerdictClearsTheCountTest(unittest.TestCase):
    """A run settle() counted that reaches a verdict leaves no count behind for the next run on the same input."""

    ITEM = Item(REPO, PR)

    def setUp(self):
        AfterTheGapClosesTest.setUp(self)
        self.timeouts: list = []

    def settle(self, *outcomes, agent="closer", resume="closer"):
        from consumer import no_verdict

        left = list(outcomes)

        def launch(timeout, result):
            self.timeouts.append(timeout)
            outcome = left.pop(0)
            if outcome == "verdict":
                return "CLOSE", ""
            result["cause"] = outcome
            return None, ""

        settled = no_verdict.settle(self.ITEM, agent, "k", launch, resume=resume)
        self.assertEqual(left, [])
        return settled

    def record(self):
        return self.fake.find_record(self.ITEM)[1]

    def test_the_next_single_failure_on_that_input_is_retried(self):
        self.settle("timeout", "verdict")
        self.assertNotIn("no_verdict", self.record())
        settled = self.settle("timeout", "verdict")
        self.assertIsNone(settled.waiting)
        self.assertEqual(self.timeouts, [600, 900, 600, 900])
        self.assertEqual(self.fake.gaps, {})

    def test_only_that_agents_count_is_cleared(self):
        from consumer import no_verdict

        no_verdict.after_no_verdict(
            self.ITEM, "triage", no_verdict.TIMEOUT, "k", lambda: None
        )
        self.settle("timeout", "verdict")
        self.assertEqual(list(self.record()["no_verdict"]), ["triage"])

    def test_a_gap_still_recorded_stays_named_without_its_count(self):
        from consumer import no_verdict

        self.settle("timeout", "timeout")
        self.fake.gaps[900]["state"] = "closed"
        self.settle("verdict")
        self.assertEqual(self.record()["no_verdict"], {"closer": {"gap": 900}})
        self.assertEqual(
            no_verdict.gap_targets(self.record()), set(self.record()["targets"])
        )

    def test_a_resume_step_deferred_after_the_closers_verdict_is_kept(self):
        from consumer import no_verdict

        self.settle("timeout", "timeout", resume=no_verdict.RESUME_INTAKE)
        self.fake.gaps[900]["state"] = "closed"
        for outcomes in (("verdict",), ("timeout", "verdict")):
            with self.subTest(outcomes=outcomes):

                def intake(item, resume, outcomes=outcomes):
                    self.settle(*outcomes, resume=resume)
                    raise pool.AgentDeferred("self-deploy draining")  # at triage

                step = no_verdict.resume_step(self.ITEM, self.record(), epic=False)
                with (
                    patch("consumer.no_verdict._run_resume", side_effect=intake),
                    self.assertRaises(pool.AgentDeferred),
                ):
                    step()
                self.assertEqual(
                    self.record()["no_verdict"]["closer"]["resume"], "intake"
                )
                self.assertIsNotNone(
                    no_verdict.resume_step(self.ITEM, self.record(), epic=False)
                )


class EveryAgentTableTest(unittest.TestCase):
    """Each agent type's own pipeline, with only its agent process faked: every cause takes the same route."""

    def setUp(self):
        p = patch("consumer.waiting.unacted_answer", return_value=None)
        p.start()
        self.addCleanup(p.stop)
        from consumer.owner_comments import OwnerInput

        self.no_owner_input = OwnerInput([], "")

    def stub(self, *names, **values):
        """Patches each dotted name that exists with an inert value."""
        for name in names:
            p = patch(name, return_value=values.get("value", ""))
            p.start()
            self.addCleanup(p.stop)

    def agent_process(self, module, runner, cause, calls):
        """Patches `module.runner`: the agent's own process ends without a verdict for `cause`."""
        from consumer import no_verdict

        def run(args, cwd=None, env=None, timeout=None, **_):
            if "consumer.runner" not in args:
                # The verdict extractor finds nothing; any other command is inert.
                code = 1 if any("extract_verdict" in str(a) for a in args) else 0
                return subprocess.CompletedProcess(args, code, "", "")
            calls.append((args[3], timeout))
            if cause == no_verdict.TIMEOUT:
                raise subprocess.TimeoutExpired(args, timeout)
            if cause == no_verdict.MEMORY_KILL:
                raise dispatch.AgentMemoryExceeded(args, timeout)
            if cause == no_verdict.NO_OUTPUT:
                return subprocess.CompletedProcess(args, 1, "", "")
            Path(args[5]).write_text(json.dumps({"result": "still thinking"}))
            return subprocess.CompletedProcess(args, 0, "", "")

        p = patch.object(module, runner, side_effect=run)
        p.start()
        self.addCleanup(p.stop)

    def sandbox(self, module, **extra):
        """The checkout, credentials and comments of `module`'s pipeline, none of them real."""
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        workdir = Path(root.name)

        def output_path(prefix):
            return Path(tempfile.mkdtemp(dir=root.name)) / f"{prefix}.json"

        fakes = {
            "checkout_pr": lambda *a, **k: workdir,
            "checkout_pr_branch": lambda *a, **k: workdir,
            "checkout_new_branch": lambda *a, **k: (workdir, "fleet/issue-7"),
            "checkout_and_start_merge": lambda *a, **k: (workdir, True),
            "list_conflicted_files": lambda *a, **k: ["a.py"],
            "agent_output_path": output_path,
            "cleanup": lambda *a, **k: None,
            "write_dispatch_status": lambda *a, **k: None,
            "install_dependencies": lambda *a, **k: "",
            "env_for": lambda *a, **k: {},
            "agent_env_for": lambda *a, **k: {},
            "with_browser": lambda env: env,
            "harden_agent_env": lambda env, *a: env,
            "owner_input": lambda *a, **k: self.no_owner_input,
            "pr_owner_input_section": lambda *a, **k: "",
            **extra,
        }
        for name, fake in fakes.items():
            if hasattr(module, name):
                p = patch.object(module, name, side_effect=fake)
                p.start()
                self.addCleanup(p.stop)
        return workdir

    def closer(self, cause, calls):
        from consumer import closure

        self.sandbox(closure, default_branch_ci_evidence=lambda *a: "")
        self.agent_process(closure, "_run", cause, calls)
        self.stub("consumer.closure.post_issue_comment")
        return Item(REPO, PR), lambda: closure.check_issue_closure(
            REPO, PR, "t", "b", "main"
        )

    def triage(self, cause, calls):
        from consumer import triage

        self.sandbox(
            triage,
            default_branch_ci_evidence=lambda *a: "",
            fetch_referenced_specs_section=lambda *a: "",
            route_to_open_pr=lambda *a, **k: None,
            load_enabled_repos=lambda **k: set(),
        )
        self.agent_process(triage, "_run", cause, calls)
        p = patch("consumer.discard_pr.resolved_discards", return_value=[])
        p.start()
        self.addCleanup(p.stop)
        return Item(REPO, PR), lambda: triage.check_ready_for_triage(
            REPO, PR, "t", "b", "main"
        )

    def planner(self, cause, calls):
        from consumer import epic

        self.sandbox(
            epic,
            find_latest_plan_comment=lambda *a: None,
            resolve_target_repos=lambda *a: [],
            open_referenced_issues=lambda *a: {},
        )
        self.agent_process(epic, "_run", cause, calls)
        return Item(REPO, PR, "epic"), lambda: epic.dispatch_planner(
            REPO, PR, "t", "b", "main"
        )

    def implementer(self, cause, calls):
        from consumer import implement

        self.sandbox(
            implement,
            route_to_open_pr=lambda *a, **k: None,
            fetch_referenced_specs_section=lambda *a: "",
            fetch_gaps_section=lambda *a: "",
            fetch_requeued_gaps=lambda *a: [],
            _prior_failure_section=lambda *a: "",
            _saved_work_section=lambda *a: "",
            default_branch_ci_evidence=lambda *a: "",
        )
        self.agent_process(implement, "_run", cause, calls)
        return Item(REPO, PR), lambda: implement.implement_issue(
            REPO, PR, "t", "b", "main"
        )

    def builder(self, cause, calls):
        from consumer import build

        self.sandbox(build, update_from_base=lambda *a: None, _head_of=lambda *a: HEAD)
        self.agent_process(build, "_run", cause, calls)
        return ITEM, lambda: build.fix_broken_pr(REPO, PR, "agent/1", "t", "findings")

    def rebaser(self, cause, calls):
        from consumer import build, rebase

        self.sandbox(rebase)
        self.agent_process(rebase, "_run", cause, calls)
        p = patch.object(build, "_head_of", return_value=HEAD)
        p.start()
        self.addCleanup(p.stop)
        return ITEM, lambda: rebase.resolve_conflict(REPO, PR, "agent/1", "main", "t")

    def decider(self, cause, calls):
        from consumer import decision

        workdir = self.sandbox(decision)
        self.agent_process(decision, "run_bounded", cause, calls)
        return Item(REPO, PR), lambda: decision.post_decision_proposal(
            REPO, PR, "context", "reserved", workdir=workdir
        )

    def verifier(self, cause, calls):
        from consumer import verify

        self.sandbox(
            verify,
            delivery_gate=lambda *a: None,
            fleet_evidence_for=lambda *a: "",
        )
        self.agent_process(verify, "run_bounded", cause, calls)
        body = "## Done when\n- [ ] the live run on dev passes\n"
        return Item(REPO, PR), lambda: verify.verify_live_issue(
            REPO, PR, "t", body, "main"
        )

    def core_upgrade(self, cause, calls):
        """The implementer's classified run: the CLI leaves a conflict, so the rebaser is the agent launched."""
        from consumer import implement, rebase
        from consumer.extensions.biffo import core_upgrade

        item, drive = self.implementer(cause, calls)
        workdir = self.sandbox(
            core_upgrade, make_fleet_dir=lambda *a: "template", cleanup=lambda *a: None
        )
        (workdir / "a.py").write_text("<<<<<<< ours\na\n=======\nb\n>>>>>>> theirs\n")
        self.sandbox(rebase)
        self.agent_process(rebase, "_run", cause, calls)

        def run_bounded(args, cwd=None, env=None, timeout=None):
            if args[0] == "npx":
                return subprocess.CompletedProcess(args, 1, "conflict  a.py\n", "")
            out = "biffo/core-upgrade-1-to-2\n" if "for-each-ref" in args else ""
            return subprocess.CompletedProcess(args, 0, out, "")

        for p in (
            patch.object(implement, "checkout_new_branch", return_value=(workdir, "b")),
            patch.object(core_upgrade, "run_bounded", side_effect=run_bounded),
            patch.object(core_upgrade, "wait_on_open_upgrade_pr", return_value=None),
        ):
            p.start()
            self.addCleanup(p.stop)
        title = f"core staleness: {REPO.split('/')[-1]} is behind biffo-template"
        return item, lambda: implement.implement_issue(REPO, PR, title, "b", "main")

    def prosecutor(self, cause, calls):
        fake = self.fake
        self.sandbox(
            dispatch,
            fetch_claim_text=lambda *a: "claim",
            build_brief=lambda *a, **k: "brief",
            post_comment=lambda *a: True,
            dispatch_prosecutor_defects=lambda *a: None,
            dispatch_prosecutor_remaining_scope=lambda *a: None,
        )
        self.agent_process(dispatch, "_run", cause, calls)
        pr = {
            "state": "OPEN",
            "headRefOid": HEAD,
            "headRefName": "agent/1",
            "title": "t",
            "body": "",
            "baseRefName": "main",
        }

        def fetch_pr(repo, number):
            labels = [{"name": n} for n in fake.labels.get((repo, number), ())]
            return {**pr, "labels": labels}

        for p in (
            patch("consumer.ci_evidence.pr_head_ci_evidence", return_value=""),
            patch("consumer.decide.pr_diff", return_value=""),
            patch("consumer.decide.current_head_sha", return_value=HEAD),
            patch.object(poll, "pr_diff", return_value="diff"),
            patch.object(poll, "fetch_pr", side_effect=fetch_pr),
        ):
            p.start()
            self.addCleanup(p.stop)
        return ITEM, lambda: poll.dispatch_pr(
            REPO, PR, HEAD, "agent/1", "t", "", "main"
        )

    def test_every_agent_and_every_cause_take_the_same_route(self):
        from consumer import no_verdict

        agents_on_disk = sorted(
            p.stem
            for p in (Path(__file__).resolve().parents[1] / ".claude" / "agents").glob(
                "*.md"
            )
        )
        self.assertEqual(sorted(no_verdict.AGENTS), agents_on_disk)
        # (the row's method, the agent type its runs count under, the agent process it launches). A new agent
        # type needs a row (a method here).
        rows = [(agent, agent, agent) for agent in no_verdict.AGENTS]
        rows.append(("core_upgrade", "implementer", "rebaser"))
        for row, agent, launched in rows:
            for cause in no_verdict.CAUSES:
                with self.subTest(row=row, cause=cause):
                    fake, calls = Fake(self), []
                    self.fake = fake
                    item, drive = getattr(self, row)(cause, calls)
                    drive()
                    key = (item.repo, item.number)
                    # One automatic retry with more time, then a wait on the one gap; nobody is asked.
                    self.assertEqual(calls, [(launched, 600), (launched, 900)])
                    self.assertEqual(fake.labels.get(key), {"waiting"})
                    record = fake.find_record(item)[1]
                    self.assertEqual(record["targets"], [(FLEET_REPO, 900)])
                    self.assertEqual(record["no_verdict"][agent]["runs"], 2)
                    self.assertIn(f"({cause})", record["reason"])
                    self.assertEqual(list(fake.gaps), [900])
                    self.assertEqual(fake.needs_human, [])
                    self.doCleanups()
                    self.setUp()


class AfterTheGapClosesTest(unittest.TestCase):
    """An issue or epic released from its gap takes the step that got no verdict, not the ordinary release."""

    ISSUE = Item(REPO, PR)

    def setUp(self):
        self.fake = Fake(self)
        view = patch(
            "consumer.waiting.current_issue_view",
            side_effect=lambda repo, n: (False, self.fake.labels.get((repo, n), set())),
        )
        view.start()
        self.addCleanup(view.stop)
        for p in (  # the gap's fix is in the running poller
            patch("consumer.waiting._fleet_issue_delivery", return_value=[]),
            patch("consumer.waiting._running_all", return_value=True),
        ):
            p.start()
            self.addCleanup(p.stop)

    def stalled(self, item, agent, resume):
        from consumer import no_verdict

        for _ in range(2):
            no_verdict.after_no_verdict(
                item, agent, no_verdict.TIMEOUT, "k", lambda: None, resume
            )

    def test_a_triage_without_a_verdict_is_triaged_again_not_released_to_ready(self):
        from consumer import no_verdict

        self.stalled(self.ISSUE, "triage", no_verdict.RESUME_TRIAGE)
        with (
            patch(
                "consumer.closure.fetch_issue",
                return_value={"title": "t", "body": "b"},
            ),
            patch("consumer.escalate._default_branch", return_value="main"),
            patch(
                "consumer.triage.check_ready_for_triage", return_value="READY: x"
            ) as run,
        ):
            self.assertIn("still waiting", waiting.recheck(self.ISSUE))
            run.assert_not_called()  # a re-check alone changes nothing
            self.fake.gaps[900]["state"] = "closed"
            self.assertEqual(waiting.recheck(self.ISSUE), "READY: x")
        run.assert_called_once_with(REPO, PR, "t", "b", "main")
        self.assertNotIn("ready", self.fake.labels[(REPO, PR)])

    def test_an_epics_gap_wait_is_not_one_of_its_milestones(self):
        from consumer import epic, no_verdict

        item = Item(REPO, PR, "epic")
        self.stalled(item, "planner", no_verdict.RESUME_PLANNER)
        self.assertFalse(epic.has_milestones(REPO, PR))


class ReprosecutionTest(unittest.TestCase):
    def test_a_reprosecution_that_leaves_the_pr_waiting_routes_nothing_more(self):
        def prosecute(*a, result, **k):
            result["waiting"] = "NO_VERDICT: waits"

        with (
            patch("consumer.decide.filed_issue_links", return_value=None),
            patch("consumer.decide.prosecute_pr", side_effect=prosecute),
            patch("consumer.decide.pr_diff", return_value=""),
            patch("consumer.decide.merge") as merge,
            patch("consumer.decide._no_progress") as no_progress,
        ):
            decision = decide(REPO, PR, "SURVIVES-INCOMPLETE", HEAD)
        self.assertEqual(
            (decision.action, decision.reason), ("wait", "NO_VERDICT: waits")
        )
        merge.assert_not_called()
        no_progress.assert_not_called()


class UndecidedBriefTest(unittest.TestCase):
    """The triage and planner briefs must say what the fleet does with a run that ends without a verdict line, and
    must give a run that did finish a verdict to end on."""

    SECTION = "## When you cannot reach a verdict"
    stub = EveryAgentTableTest.stub
    sandbox = EveryAgentTableTest.sandbox
    triage = EveryAgentTableTest.triage
    planner = EveryAgentTableTest.planner

    def setUp(self):
        EveryAgentTableTest.setUp(self)
        self.fake = Fake(self)

    def brief(self, agent):
        path = Path(__file__).resolve().parents[1] / ".claude" / "agents"
        return (path / f"{agent}.md").read_text()

    def section(self, agent):
        text = self.brief(agent)
        self.assertIn(self.SECTION, text)
        return " ".join(text.split(self.SECTION, 1)[1].split("\n## ", 1)[0].split())

    def agent_process(self, module, runner, message, calls):
        """The agent's process ends with `message`; the real verdict extractor reads it."""

        def run(args, cwd=None, env=None, timeout=None, **_):
            if "consumer.runner" in args:
                calls.append(args[3])
                Path(args[5]).write_text(json.dumps({"result": message}))
                return subprocess.CompletedProcess(args, 0, "", "")
            return subprocess.run(args, cwd=cwd, capture_output=True, text=True)

        p = patch.object(module, runner, side_effect=run)
        p.start()
        self.addCleanup(p.stop)

    def test_omitting_the_verdict_does_what_the_brief_says(self):
        from consumer import no_verdict

        for agent in ("triage", "planner"):
            with self.subTest(agent=agent):
                self.setUp()
                said = self.section(agent)
                self.assertIn("Write no `VERDICT:` line", said)
                self.assertIn("runs you once more", said)
                self.assertIn("`waiting`", said)
                self.assertIn(no_verdict.GAP_TITLE, said)
                self.assertNotIn("exactly as if you had never", self.brief(agent))
                calls = []
                item, drive = getattr(self, agent)("The checkout is unusable.", calls)
                self.assertTrue(no_verdict.waited(drive()))
                self.assertEqual(calls, [agent, agent])
                self.assertEqual(
                    self.fake.labels[(item.repo, item.number)], {"waiting"}
                )
                self.assertEqual(
                    [g["title"] for g in self.fake.gaps.values()],
                    [no_verdict.GAP_TITLE],
                )
                self.doCleanups()

    def test_a_finished_run_with_doubts_ends_once_with_no_gap(self):
        from consumer import no_verdict

        for agent, token in (("triage", "READY"), ("planner", "PLAN")):
            with self.subTest(agent=agent):
                self.setUp()
                said = self.section(agent)
                self.assertIn("A run that did finish ends with a verdict", said)
                self.assertIn(f"`{token}`", said)
                self.stub(
                    "consumer.triage.apply_route",
                    "consumer.triage._held_wait",
                    "consumer.budget.record_triaged_ready",
                    "consumer.epic.post_issue_comment",
                    "consumer.epic._advance",
                    value=None,
                )
                self.stub("consumer.triage.epic_issue_labels", value=set())  # unreadable labels now defer
                calls = []
                _, drive = getattr(self, agent)(
                    f"Some doubts remain.\n\nVERDICT: {token}", calls
                )
                outcome = drive()
                self.assertTrue(outcome.startswith(token), outcome)
                self.assertFalse(no_verdict.waited(outcome))
                self.assertEqual(calls, [agent])
                self.assertEqual(self.fake.gaps, {})
                self.doCleanups()


BLOCKER = (REPO, 3)
PR_AGENTS = ("prosecutor", "closer", "builder", "rebaser", "decider")
# (agent, the step its entry resumes), as each pipeline records it.
ISSUE_AGENTS = (
    ("implementer", None),
    ("closer", "closer"),
    ("closer", "intake"),
    ("triage", "triage"),
    ("planner", "planner"),
    ("verifier", "closer"),
    ("decider", "decider"),
    ("decider", None),
)


class World:
    """What GitHub holds of one PR or issue's inputs, held in memory."""

    def __init__(self, test: unittest.TestCase, fake: Fake):
        self.fake = fake
        self.head, self.base = HEAD, "1" * 40
        self.title, self.body, self.claim = "t", "Refs #12", "the claim"
        self.comments: dict[int, list] = {}
        self.closed: set = set()
        labels = lambda repo, n: set(fake.labels.get((repo, n), ()))
        for p in (
            patch("consumer.waiting._gh_json", side_effect=self.gh_json),
            patch(
                "consumer.owner_comments.fetch_raw_comments",
                side_effect=lambda repo, n: list(self.comments.get(n, ())),
            ),
            patch("consumer.waiting.read_target", side_effect=self.read_target),
            patch("consumer.waiting._fleet_issue_delivery", return_value=[]),
            patch("consumer.waiting._running_all", return_value=True),
            patch("consumer.waiting.enter_stateless"),
            patch(
                "consumer.waiting.current_issue_view",
                side_effect=lambda r, n: (False, labels(r, n)),
            ),
            patch("consumer.poll.current_issue_labels", side_effect=labels),
            patch(
                "consumer.poll.current_issue_view",
                side_effect=lambda r, n: (False, labels(r, n)),
            ),
            patch("consumer.decide.current_labels", side_effect=labels),
        ):
            p.start()
            test.addCleanup(p.stop)

    def gh_json(self, repo, args):
        parts = args[1].split("/")
        if parts[3] == "commits":
            return {"sha": self.base}
        if parts[3] == "pulls":
            return {
                "head": {"sha": self.head, "ref": "agent/1"},
                "base": {"ref": "main"},
                "title": self.title,
                "body": self.body,
            }
        if int(parts[4]) == 12:
            return {"title": "the issue", "body": self.claim}
        return {"title": self.title, "body": self.body}

    def read_target(self, target):
        if target in self.closed:
            return {"state": "closed", "labels": [], "is_pr": False}
        return self.fake.read_target(target)

    def comment(self, number=PR, body="try again", login="someone"):
        comment = {
            "id": len(self.comments.get(number, ())) + 1,
            "body": body,
            "authorAssociation": "OWNER",
            "author": {"login": login},
        }
        self.comments.setdefault(number, []).append(comment)
        return comment

    def new_base(self):
        self.base = "2" * 40

    def edit_body(self):
        self.body += "\nand more"

    def edit_title(self):
        self.title += " again"

    def close_blocker(self):
        self.closed.add(BLOCKER)


class ChangedInputsTableTest(unittest.TestCase):
    """Every agent's hold after two runs without a verdict ends when an input changes, and only then."""

    CHANGES = ("new_base", "comment", "edit_body", "edit_title", "close_blocker")

    def held(self, item, agent, resume):
        """The agent killed twice on `item`, which also waits on a blocker."""
        fake = Fake(self)
        world = World(self, fake)
        fake.records[(item.repo, item.number)] = waiting.format_record(
            [BLOCKER], "blocked"
        )
        runs: list = []

        def launch(timeout, result):
            runs.append(timeout)
            result["cause"] = no_verdict.TIMEOUT
            return None, ""

        def drive():
            return no_verdict.settle(item, agent, "k", launch, resume=resume)

        self.assertTrue(no_verdict.waited(drive().waiting))
        self.assertEqual(runs, [600, 900])
        return fake, world, runs, drive

    def restart(self):
        loop_breaker.reset()
        no_verdict.reset()
        pool.clear_deferred()

    def check(self, item, agent, resume, change):
        fake, world, runs, drive = self.held(item, agent, resume)
        key = (item.repo, item.number)
        steps: list = []

        def step(*a, **k):
            steps.append(a)
            return "ran"

        with (
            patch("consumer.poll.redispatch_pr", side_effect=step),
            patch("consumer.no_verdict._run_resume", side_effect=step),
        ):
            # A restart and a re-check of unchanged inputs, a fleet comment included, change nothing.
            world.comments[PR] = [
                {"id": 9, "body": "noted", "author": {"login": "biffo-fleet[bot]"}}
            ]
            for _ in range(2):
                self.restart()
                waiting.recheck(item)
                self.assertTrue(no_verdict.waited(drive().waiting))
            self.assertEqual((runs, steps), ([600, 900], []))
            getattr(world, change)()
            self.restart()
            waiting.recheck(item)
            record = fake.find_record(item)[1]
            if change != "close_blocker":  # the other blocker still holds the item
                self.assertEqual((steps, fake.labels[key]), ([], {"waiting"}))
                self.assertTrue(
                    no_verdict.is_released(record, (FLEET_REPO, 900)), record
                )
                world.closed.add(BLOCKER)
                waiting.recheck(item)
        if item.kind == "pr" or resume:
            self.assertEqual(len(steps), 1)
        else:
            self.assertEqual(fake.labels[key], {"ready"})
        record = fake.find_record(item)[1] or {}
        if not resume:
            self.assertEqual(record.get("targets"), [])
        # The run the change allows starts a fresh count: one retry, then the wait again.
        self.assertTrue(no_verdict.waited(drive().waiting))
        self.assertEqual(runs, [600, 900, 600, 900])
        self.assertIn((FLEET_REPO, 900), fake.find_record(item)[1]["targets"])
        self.restart()
        self.assertTrue(no_verdict.waited(drive().waiting))
        self.assertEqual((len(runs), fake.needs_human), (4, []))

    def test_every_pr_agent(self):
        for agent in PR_AGENTS:
            for change in self.CHANGES:
                with self.subTest(agent=agent, change=change):
                    self.check(ITEM, agent, None, change)
                    self.doCleanups()

    def test_every_issue_agent(self):
        for agent, resume in ISSUE_AGENTS:
            for change in self.CHANGES:
                with self.subTest(agent=agent, resume=resume, change=change):
                    self.check(Item(REPO, PR), agent, resume, change)
                    self.doCleanups()

    def test_the_table_covers_every_agent(self):
        covered = set(PR_AGENTS) | {agent for agent, _ in ISSUE_AGENTS}
        self.assertEqual(covered, set(no_verdict.AGENTS))

    def test_a_new_head_or_an_edit_of_the_referenced_issue_is_a_change(self):
        for name, change in {
            "head": lambda w: setattr(w, "head", "b" * 40),
            "referenced issue": lambda w: setattr(w, "claim", "a new claim"),
            "comment on it": lambda w: w.comment(12),
        }.items():
            with self.subTest(name):
                fake, world, runs, drive = self.held(ITEM, "prosecutor", None)
                change(world)
                self.assertTrue(no_verdict.waited(drive().waiting))
                self.assertEqual(runs, [600, 900, 600, 900])
                self.doCleanups()

    def test_unread_inputs_are_not_a_change_and_a_wait_without_them_takes_them(self):
        fake, world, runs, drive = self.held(ITEM, "prosecutor", None)
        with patch("consumer.owner_comments.fetch_raw_comments", return_value=None):
            world.new_base()
            self.assertTrue(no_verdict.waited(drive().waiting))
        self.assertEqual(len(runs), 2)
        record = fake.find_record(ITEM)[1]
        entries = record["no_verdict"]
        del entries["prosecutor"]["seen"]  # as a wait recorded before inputs were
        waiting.update_record(ITEM, no_verdict=entries)
        with patch("consumer.poll.redispatch_pr") as redispatch:
            self.restart()
            waiting.recheck(ITEM)
            redispatch.assert_not_called()
            self.assertIn("seen", fake.find_record(ITEM)[1]["no_verdict"]["prosecutor"])
            world.comment()
            world.closed.add(BLOCKER)
            waiting.recheck(ITEM)
            redispatch.assert_called_once()

    def test_a_resumed_step_deferred_by_a_drain_still_runs_after_the_restart(self):
        item = Item(REPO, PR)
        fake, world, runs, drive = self.held(item, "triage", "triage")
        world.closed.add(BLOCKER)
        world.new_base()
        steps: list = []

        def step(*a):
            steps.append(a)
            if len(steps) == 1:
                raise pool.AgentDeferred("self-deploy draining")
            return "ran"

        with patch("consumer.no_verdict._run_resume", side_effect=step):
            waiting.recheck(item)
            self.restart()
            waiting.recheck(item)
        self.assertEqual(len(steps), 2)


class ChangeDuringTheRunTest(unittest.TestCase):
    def test_a_comment_made_while_the_first_run_ran_allows_a_new_run(self):
        fake = Fake(self)
        world = World(self, fake)
        runs: list = []

        def launch(timeout, result):
            runs.append(timeout)
            if len(runs) == 1:
                world.comment()  # after the brief both of these runs carry
            result["cause"] = no_verdict.TIMEOUT
            return None, ""

        item = Item(REPO, PR)
        no_verdict.settle(item, "triage", "k", launch, resume="triage")
        with patch("consumer.no_verdict._run_resume", return_value="ran") as step:
            waiting.recheck(item)
        step.assert_called_once()


class ChangedInputsProsecutorPathTest(unittest.TestCase):
    """The prosecutor's own pipeline: an owner comment, or a forced dispatch, on an unchanged head."""

    run_agent = ProsecutorPathTest.run_agent
    fetch_pr = ProsecutorPathTest.fetch_pr
    dispatch = ProsecutorPathTest.dispatch

    def setUp(self):
        ProsecutorPathTest.setUp(self)
        self.world = World(self, self.fake)
        self.dispatch()
        self.assertEqual(self.timeouts, [600, 900])

    def test_an_owner_comment_on_the_waiting_pr_runs_it_once_more(self):
        poll.owner_reply(ITEM, self.world.comment())
        self.assertEqual(self.timeouts, [600, 900, 600, 900])
        self.assertEqual(self.fake.labels[(REPO, PR)], {"waiting"})
        poll.owner_reply(ITEM, {"body": "the same comment, redelivered"})
        waiting.recheck(ITEM)
        self.assertEqual(len(self.timeouts), 4)
        self.assertEqual(self.fake.needs_human, [])

    def test_a_forced_dispatch_runs_only_on_changed_inputs(self):
        poll.redispatch_pr(REPO, PR, "forced", force_prosecute=True)
        self.assertEqual(len(self.timeouts), 2)
        self.world.comment()
        self.world.edit_body()
        poll.redispatch_pr(REPO, PR, "forced", force_prosecute=True)
        self.assertEqual(self.timeouts, [600, 900, 600, 900])

    def test_a_new_base_commit_is_found_by_a_check_pass_and_a_restart_is_not(self):
        loop_breaker.reset()
        no_verdict.reset()
        waiting.recheck(ITEM)
        self.assertEqual(len(self.timeouts), 2)
        self.world.new_base()
        waiting.recheck(ITEM)
        self.assertEqual(self.timeouts, [600, 900, 600, 900])


class ChangedInputsPipelineTest(unittest.TestCase):
    """The builder, rebaser and second-opinion closer on an unchanged PR head, through their own pipelines."""

    stub = EveryAgentTableTest.stub
    agent_process = EveryAgentTableTest.agent_process
    sandbox = EveryAgentTableTest.sandbox
    builder = EveryAgentTableTest.builder
    rebaser = EveryAgentTableTest.rebaser

    def second_opinion(self, cause, calls):
        from consumer import closure

        workdir = self.sandbox(dispatch)
        self.sandbox(closure)
        self.agent_process(closure, "_run", cause, calls)
        return ITEM, lambda: dispatch.verify_broken_verdict_independently(
            REPO, "claim", workdir, pr_number=PR, head_sha=HEAD, result={}
        )

    def test_a_new_base_commit_or_an_owner_comment_allows_one_new_run(self):
        for row in ("builder", "rebaser", "second_opinion"):
            for change in ("new_base", "comment"):
                with self.subTest(row=row, change=change):
                    EveryAgentTableTest.setUp(self)
                    fake, calls = Fake(self), []
                    world = World(self, fake)
                    _, drive = getattr(self, row)(no_verdict.TIMEOUT, calls)
                    drive()
                    no_verdict.reset()
                    drive()
                    self.assertEqual(len(calls), 2)
                    getattr(world, change)()
                    drive()
                    self.assertEqual([t for _, t in calls], [600, 900, 600, 900])
                    drive()
                    self.assertEqual((len(calls), fake.needs_human), (4, []))
                    self.doCleanups()


class ChangedInputsImplementerPathTest(unittest.TestCase):
    """An issue whose implementer was killed twice: an owner comment or an edited body releases it to `ready`."""

    stub = EveryAgentTableTest.stub
    agent_process = EveryAgentTableTest.agent_process
    sandbox = EveryAgentTableTest.sandbox
    implementer = EveryAgentTableTest.implementer

    ISSUE = Item(REPO, PR)

    def setUp(self):
        EveryAgentTableTest.setUp(self)
        self.fake = Fake(self)
        self.world = World(self, self.fake)
        self.calls: list = []
        _, self.drive = self.implementer(no_verdict.TIMEOUT, self.calls)
        self.drive()
        self.assertEqual(len(self.calls), 2)

    def issue(self):
        return {
            "number": PR,
            "title": self.world.title,
            "body": self.world.body,
            "labels": sorted(self.fake.labels[(REPO, PR)]),
        }

    def edited(self):
        payload = {
            "action": "edited",
            "changes": {"body": {"from": "x"}},
            "issue": {
                **self.issue(),
                "labels": [{"name": n} for n in self.issue()["labels"]],
            },
            "repository": {"full_name": REPO, "default_branch": "main"},
            "sender": {"login": "someone", "type": "User"},
        }
        attributes = {"x-github-event": {"StringValue": "issues"}}
        with (
            patch("consumer.poll.verify", return_value=True),
            patch("consumer.poll.load_enabled_repos", return_value=[REPO]),
        ):
            return poll.handle_issue_message("s", json.dumps(payload), attributes)

    def assert_released_once(self):
        self.assertEqual(self.fake.labels[(REPO, PR)], {"ready"})
        self.assertEqual(self.fake.find_record(self.ISSUE)[1]["targets"], [])
        self.drive()  # the dispatch the release leads to
        self.assertEqual([t for _, t in self.calls], [600, 900, 600, 900])
        self.assertEqual(self.fake.needs_human, [])

    def test_an_owner_comment(self):
        out = poll.owner_reply(self.ISSUE, self.world.comment(), issue=self.issue())
        self.assertEqual(out, "released to ready")
        self.assert_released_once()

    def test_an_edited_body(self):
        self.assertIn("still waiting", self.edited())  # nothing GitHub holds changed
        self.world.edit_body()
        self.assertEqual(self.edited(), "released to ready")
        self.assert_released_once()

    def test_the_fleets_own_wait_reason_is_not_a_changed_input(self):
        no_verdict.reset()
        self.assertTrue(no_verdict.waited(self.drive()))
        self.assertEqual(len(self.calls), 2)


class ChangedInputsEpicWithMilestonesTest(unittest.TestCase):
    """A verifier or decider killed twice inside the completion check of an epic with milestones: a changed input
    drops its gap wait and the real completion check runs the step once."""

    # The completion check's world; its closer stub launches the agent under test through that agent's own pipeline.
    read_target = EpicCloserPathTest.read_target
    gh_json = EpicCloserPathTest.gh_json
    open_waiting = EpicCloserPathTest.open_waiting
    targets = EpicCloserPathTest.targets
    restart_and_check_pass = EpicCloserPathTest.restart_and_check_pass
    keep_flag = EpicCloserOutsideTheCompletionCheckTest.keep_flag
    comment = EpicCloserOutsideTheCompletionCheckTest.comment
    stub = EveryAgentTableTest.stub
    agent_process = EveryAgentTableTest.agent_process
    sandbox = EveryAgentTableTest.sandbox

    AGENTS = ("verifier", "decider")
    CHANGES = ("owner_comment", "edited_body", "new_base")

    def run_agent(self, args, cwd=None, env=None, timeout=None):
        raise AssertionError("the closer's own process is not what this drives")

    def closer(self, repo, number):
        self.closer_runs += 1
        return f"closer: {self.step()}" if self.launches else "closer: left open"

    def held(self, agent):
        """The epic's only milestone is closed, and the completion check's step launched `agent`, killed twice."""
        EpicCloserPathTest.setUp(self)
        EveryAgentTableTest.setUp(self)
        self.closer_runs, self.launches, self.calls = 0, True, []
        for name, fake in {
            "consumer.owner_comments.fetch_raw_comments": lambda *a: list(
                self.comments
            ),
            "consumer.waiting.transition": self.keep_flag,
            "consumer.transition.transition": self.keep_flag,
            "consumer.waiting.current_issue_labels": lambda r, n: set(
                self.fake.labels[(r, n)]
            ),
            "consumer.poll.current_issue_labels": lambda r, n: set(
                self.fake.labels[(r, n)]
            ),
        }.items():
            p = patch(name, fake)
            p.start()
            self.addCleanup(p.stop)
        self.step = getattr(self, agent)()
        waiting.recheck(EPIC_ITEM)
        self.assertEqual((self.closer_runs, self.agent_timeouts()), (1, [600, 900]))
        self.assertEqual(self.targets(), [MILESTONE, (FLEET_REPO, 900)])

    def verifier(self):
        from consumer import verify

        self.sandbox(
            verify, delivery_gate=lambda *a: None, fleet_evidence_for=lambda *a: ""
        )
        self.agent_process(verify, "run_bounded", no_verdict.TIMEOUT, self.calls)
        done_when = "## Done when\n- [ ] the live run on dev passes\n"
        return lambda: verify.verify_live_issue(
            REPO, EPIC, "an epic", f"{self.body}\n{done_when}", "main"
        )

    def decider(self):
        from consumer import decision

        workdir = self.sandbox(decision)
        self.agent_process(decision, "run_bounded", no_verdict.TIMEOUT, self.calls)
        return lambda: decision.propose_decision(
            REPO, EPIC, "context", "reserved", workdir=workdir, kind="epic"
        )

    def agent_timeouts(self):
        return [timeout for _, timeout in self.calls]

    def owner_comment(self):
        self.comment()

    def edited_body(self):
        self.body += "\nand more"
        waiting.recheck(EPIC_ITEM)

    def new_base(self):
        self.head = "2" * 40
        waiting.check_pass()

    def assert_held(self):
        for _ in range(2):
            self.restart_and_check_pass()
            waiting.recheck(EPIC_ITEM)

    def test_a_changed_input_runs_the_step_once_and_a_restart_does_not(self):
        for agent in self.AGENTS:
            for change in self.CHANGES:
                with self.subTest(agent=agent, change=change):
                    self.held(agent)
                    self.assert_held()
                    self.assertEqual((self.closer_runs, len(self.calls)), (1, 2))
                    getattr(self, change)()
                    self.assertEqual(self.closer_runs, 2)
                    self.assertEqual(self.agent_timeouts(), [600, 900, 600, 900])
                    # Killed twice again on the new inputs: held again.
                    self.assertEqual(self.targets(), [MILESTONE, (FLEET_REPO, 900)])
                    self.assert_held()
                    self.assertEqual((self.closer_runs, len(self.calls)), (2, 4))
                    self.assertEqual(self.fake.needs_human, [])
                    self.doCleanups()

    def test_the_ended_gap_wait_is_dropped(self):
        for agent in self.AGENTS:
            for labels in ("waiting", "needs-human"):
                with self.subTest(agent=agent, labels=labels):
                    self.held(agent)
                    self.fake.labels[(REPO, EPIC)] = {labels, "epic"}
                    self.launches = False  # the closer needs no further agent
                    self.comment()
                    self.assertEqual(self.closer_runs, 2)
                    self.assertEqual(self.targets(), [MILESTONE])
                    self.doCleanups()

    def test_with_a_milestone_open_the_step_runs_when_it_closes(self):
        for agent in self.AGENTS:
            with self.subTest(agent=agent):
                self.held(agent)
                closed = self.closed.pop(MILESTONE)
                self.comment()
                self.assertEqual((self.closer_runs, len(self.calls)), (1, 2))
                self.closed[MILESTONE] = closed
                waiting.recheck(EPIC_ITEM)
                self.assertEqual(self.closer_runs, 2)
                self.assertEqual(self.agent_timeouts(), [600, 900, 600, 900])
                self.doCleanups()


class StaleCloserEntryOnASharedGapTest(unittest.TestCase):
    """The epic's closer held on the gap, a changed input, then a verifier or decider held on the same gap: the
    closer's entry still names it, and nothing is launched until an input changes or the gap closes."""

    # The completion check's world with the real recheck_closure(); only the agent processes are faked.
    read_target = EpicCloserPathTest.read_target
    gh_json = EpicCloserPathTest.gh_json
    open_waiting = EpicCloserPathTest.open_waiting
    targets = EpicCloserPathTest.targets
    restart_and_check_pass = EpicCloserPathTest.restart_and_check_pass
    closer = EpicCloserPathTest.closer
    keep_flag = EpicCloserOutsideTheCompletionCheckTest.keep_flag
    stub = EveryAgentTableTest.stub
    agent_process = EveryAgentTableTest.agent_process
    sandbox = EveryAgentTableTest.sandbox

    AGENTS = ("verifier", "decider")
    DONE_WHEN = "## Done when\n- [ ] the live run on dev passes\n"

    def run_agent(self, args, cwd=None, env=None, timeout=None):
        """The closer's process: killed, or (`judges`) a verdict that it could not verify."""
        if not self.judges:
            self.calls.append(("closer", timeout))
            raise subprocess.TimeoutExpired(args, timeout)
        if "consumer.runner" in args:
            self.calls.append(("closer", timeout))
            Path(args[5]).write_text(json.dumps({"result": "VERDICT: UNVERIFIED"}))
            return subprocess.CompletedProcess(args, 0, "", "")
        return subprocess.CompletedProcess(args, 0, "UNVERIFIED\n", "")

    def setup_world(self):
        EpicCloserOutsideTheCompletionCheckTest.setUp(self)
        EveryAgentTableTest.setUp(self)
        self.calls, self.judges = [], False
        self.body = f"the goal\n{self.DONE_WHEN}"
        p = patch(
            "consumer.owner_comments.fetch_raw_comments",
            lambda *a: list(self.comments),
        )
        p.start()
        self.addCleanup(p.stop)

    def verifier(self):
        from consumer import verify

        self.sandbox(
            verify, delivery_gate=lambda *a: None, fleet_evidence_for=lambda *a: ""
        )
        self.agent_process(verify, "run_bounded", no_verdict.TIMEOUT, self.calls)

    def decider(self):
        """The closer's verdict leads to the decider (recheck_closure() replaced for the runs after the first)."""
        from consumer import decision

        workdir = self.sandbox(decision)
        self.agent_process(decision, "run_bounded", no_verdict.TIMEOUT, self.calls)

        def closer_to_decider(repo, number):
            self.calls.append(("closer", None))
            return decision.propose_decision(
                repo, number, "context", "reserved", workdir=workdir, kind="epic"
            )

        p = patch("consumer.closure.recheck_closure", closer_to_decider)
        p.start()
        self.addCleanup(p.stop)

    def launched(self, since=0):
        return [agent for agent, _ in self.calls[since:]]

    def held(self, agent):
        """The closer killed twice, then a changed body: the closer judges and the agent it leads to is killed
        twice, on the same gap."""
        self.setup_world()
        waiting.recheck(EPIC_ITEM)
        self.assertEqual(self.launched(), ["closer", "closer"])
        self.assertEqual(self.targets(), [MILESTONE, (FLEET_REPO, 900)])
        getattr(self, agent)()
        self.judges = True
        self.body += "\nand more"
        waiting.recheck(EPIC_ITEM)
        self.assert_held_by(agent, since=2)

    def assert_held_by(self, agent, since):
        self.assertEqual(self.launched(since), ["closer", agent, agent])
        self.assertEqual(self.targets(), [MILESTONE, (FLEET_REPO, 900)])
        entries = self.fake.find_record(EPIC_ITEM)[1]["no_verdict"]
        self.assertEqual(entries["closer"], {"gap": 900})
        self.assertEqual((entries[agent]["runs"], entries[agent]["gap"]), (2, 900))

    def assert_nothing_is_launched(self):
        before = len(self.calls)
        for _ in range(3):
            waiting.check_pass()
        for _ in range(2):
            self.restart_and_check_pass()
            waiting.recheck(EPIC_ITEM)
        self.assertEqual(self.launched(before), [])
        self.assertEqual(self.targets(), [MILESTONE, (FLEET_REPO, 900)])
        self.assertEqual(self.fake.needs_human, [])

    def test_check_passes_and_restarts_launch_nothing(self):
        for agent in self.AGENTS:
            with self.subTest(agent=agent):
                self.held(agent)
                self.assert_nothing_is_launched()
                self.doCleanups()

    def test_a_closer_run_outside_the_completion_check_launches_nothing(self):
        from consumer import epic

        for agent in self.AGENTS:
            with self.subTest(agent=agent):
                self.held(agent)
                before = len(self.calls)
                out = epic.run_counted_epic_closure(REPO, EPIC)
                self.assertIn("another agent ended without a verdict", out)
                self.assertEqual(self.launched(before), [])
                self.assertEqual(self.targets(), [MILESTONE, (FLEET_REPO, 900)])
                self.doCleanups()

    def test_a_changed_input_runs_the_step_once(self):
        for agent in self.AGENTS:
            with self.subTest(agent=agent):
                self.held(agent)
                before = len(self.calls)
                self.head = "2" * 40
                waiting.check_pass()
                self.assert_held_by(agent, since=before)
                self.assert_nothing_is_launched()
                self.doCleanups()

    def test_the_gap_closing_runs_the_step_once(self):
        for agent in self.AGENTS:
            with self.subTest(agent=agent):
                self.held(agent)
                before = len(self.calls)
                self.fake.gaps[900]["state"] = "closed"
                waiting.recheck(EPIC_ITEM)
                self.assertEqual(self.launched(before), ["closer", agent, agent])
                before = len(self.calls)
                self.restart_and_check_pass()
                self.assertEqual(self.launched(before), [])
                self.doCleanups()

    def test_an_epic_with_no_milestones_is_held_too(self):
        for agent in self.AGENTS:
            with self.subTest(agent=agent):
                self.setup_world()
                self.fake.records[(REPO, EPIC)] = waiting.format_record(
                    [(FLEET_REPO, 900)],
                    "r",
                    no_verdict={
                        "closer": {"gap": 900},
                        agent: {
                            "input": "k",
                            "runs": 2,
                            "gap": 900,
                            "resume": "closer",
                        },
                    },
                )
                self.fake.gaps[900] = {"title": no_verdict.GAP_TITLE, "state": "open"}
                for _ in range(2):
                    self.restart_and_check_pass()
                self.assertEqual(self.calls, [])
                self.assertEqual(self.targets(), [(FLEET_REPO, 900)])
                self.doCleanups()


class ReleasedGapIsNotAnOpenWaitTest(unittest.TestCase):
    """The other readers of a record's targets: a gap a changed input released holds nothing there either."""

    def setUp(self):
        self.fake = Fake(self)
        self.fake.gaps[900] = {"title": no_verdict.GAP_TITLE, "state": "open"}
        self.fake.records[(REPO, PR)] = waiting.format_record(
            [(FLEET_REPO, 900)],
            "r",
            no_verdict={"verifier": {"gap": 900, "changed": True}},
            stall={"escalated_at": 1.0},
        )

    def test_it_is_not_an_open_wait(self):
        self.assertEqual(waiting.open_waits(Item(REPO, PR)), [])

    def test_a_stalled_escalation_is_not_held_by_it(self):
        self.fake.labels[(REPO, PR)] = {"needs-human"}
        with (
            patch("consumer.waiting._stall_is_current", return_value=True),
            patch(
                "consumer.epic_state.current_issue_labels", return_value={"needs-human"}
            ),
            patch("consumer.waiting._run"),
            patch("consumer.waiting.env_for", return_value={}),
        ):
            out = waiting._release_escalated(Item(REPO, PR))
        self.assertTrue(out.startswith("released to ready"), out)

    def test_a_gap_is_never_an_open_milestone_in_the_closers_brief(self):
        from consumer import closure

        with (
            patch("consumer.closure._is_epic", return_value=True),
            patch(
                "consumer.closure.fetch_issue",
                return_value={"title": "t", "body": "b"},
            ),
        ):
            self.assertEqual(closure._open_milestones(REPO, PR), [])


class UnattachedWithNoFleetRepoTest(unittest.TestCase):
    """With `[repos] fleet` empty no gap can ever be filed, so a deferred diagnosis would be re-run without limit."""

    def setUp(self):
        pool.clear_deferred()
        self.addCleanup(pool.clear_deferred)
        # As capability_gap.file_capability_gap() answers with no fleet repo.
        for p in (
            patch.object(capability_gap, "FLEET_REPO", ""),
            patch.object(capability_gap, "file_capability_gap", return_value=None),
            patch("consumer.fleet_events.run"),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_the_fault_is_logged_and_each_message_finishes_after_one_retry(self):
        runs: list = []

        def launch(timeout, result):
            runs.append(timeout)
            result["cause"] = no_verdict.TIMEOUT

        with patch.object(no_verdict, "log") as log:
            for delivery in (1, 2, 3):
                settled = no_verdict.settle_unattached(
                    REPO, "closer", "http://run", launch, missing=lambda v: v is None
                )
                self.assertTrue(no_verdict.waited(settled.waiting))
                self.assertIn("no `[repos] fleet` is set", settled.waiting)
                self.assertEqual(len(runs), 2 * delivery)
                line = log.call_args.args[0]
                for part in ("http://run", no_verdict.GAP_TITLE, no_verdict.TIMEOUT):
                    self.assertIn(part, line)
        self.assertFalse(pool.deferred_on_this_thread())
        capability_gap.file_capability_gap.assert_not_called()


if __name__ == "__main__":
    unittest.main()
