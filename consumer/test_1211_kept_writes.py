"""A record write that did not happen is detected, then kept on the one retry path or handled so that nothing is taken
as done: a fleet-cut attempt stays uncharged, and an unwritten blocker wait never becomes the implementer's failure."""

from __future__ import annotations

import json
import unittest
from unittest.mock import MagicMock, patch

from consumer import (
    budget,
    epic,
    implement,
    no_verdict,
    pool,
    precondition,
    retry,
    stall,
    waiting,
)
from consumer.capability_gap import FLEET_REPO
from consumer.transition import Item

REPO = "o/r"
ITEM = Item(REPO, 1)
PR = Item(REPO, 2, "pr")
BLOCKER = (REPO, 3)
GAP = 900
BLOCKED = f"Blocked.\n\n### Blocked by\n{REPO}#3\n\nVERDICT: COULD_NOT_COMPLETE"
CHECK = ("issue_closed", ("o/r#5",))


class Fake:
    """GitHub behind waiting._gh and the label writer. `read_down` / `write_down`: items (repo, number) whose record
    comment cannot be read / written."""

    def __init__(self):
        self.records: dict[tuple[str, int], str] = {}
        self.labels: dict[tuple[str, int], set] = {(REPO, 1): {"fleet-in-progress"}}
        self.read_down: set = set()
        self.write_down: set = set()
        self.transitions: list = []

    def gh(self, repo, args):
        def ok(data=""):
            return MagicMock(
                returncode=0,
                stdout=data if isinstance(data, str) else json.dumps(data),
                stderr="",
            )

        bad = MagicMock(returncode=1, stdout="", stderr="HTTP 502")
        body = next((a[5:] for a in args if a.startswith("body=")), None)
        if body is not None:
            path = args[3] if args[1] == "-X" else args[1]
            number = (
                int(path.split("/")[-1]) // 10
                if args[1] == "-X"
                else int(path.split("/")[4])
            )
            if (repo, number) in self.write_down:
                return bad
            self.records[(repo, number)] = body
            return ok("{}")
        if args[:1] != ["api"]:
            return ok("[]")
        comments = args[1] == "--paginate"
        parts = args[2 if comments else 1].split("/")
        if len(parts) < 5:
            return ok({"default_branch": "main"})
        node = (f"{parts[1]}/{parts[2]}", int(parts[4]))
        if not comments:
            return ok(
                {
                    "state": "open",
                    "labels": [{"name": n} for n in self.labels.get(node, ())],
                }
            )
        if node in self.read_down:
            return bad
        if node not in self.records:
            return ok("")
        return ok(
            {
                "id": node[1] * 10,
                "body": self.records[node],
                "user": {"login": "biffo-fleet[bot]", "type": "Bot"},
            }
        )

    def transition(self, item, state, **kw):
        self.transitions.append((item.number, state))
        self.labels[(item.repo, item.number)] = {state} if state else set()
        return True

    def record(self, item=ITEM):
        return waiting.parse_record(self.records.get((item.repo, item.number))) or {}


class Base(unittest.TestCase):
    def patched(self, target, **kw):
        p = patch(target, **kw)
        mock = p.start()
        self.addCleanup(p.stop)
        return mock

    def setUp(self):
        retry.reset()
        self.addCleanup(retry.reset)
        self.addCleanup(pool.clear_deferred)
        self.fake = fake = Fake()
        self.patched("consumer.waiting._gh", new=fake.gh)
        self.patched("consumer.reads.sleep")
        self.patched("consumer.waiting.transition", side_effect=fake.transition)
        self.patched("consumer.transition.transition", side_effect=fake.transition)
        self.patched(
            "consumer.waiting.load_enabled_repos", return_value=[REPO, FLEET_REPO]
        )
        self.patched(
            "consumer.waiting.current_issue_view",
            side_effect=lambda r, n: (False, set(fake.labels.get((r, n), ()))),
        )
        self.patched("consumer.waiting._ensure_waiting_label")
        self.patched("consumer.waiting.enter_stateless")
        self.patched("consumer.waiting.waiting_with_checks", return_value=[])
        self.patched("consumer.waiting._open_escalated", return_value=[])
        self.patched("consumer.extensions.check_pass_repo")
        self.patched("consumer.owner_only.post_missing_checklists", return_value=[])
        self.patched("consumer.stall.escalate_stalled", return_value=[])
        self.escalate_fail = self.patched("consumer.escalate.fail")
        self.file_gap = self.patched(
            "consumer.capability_gap.file_capability_gap", return_value=GAP
        )

    def attempts(self, item=ITEM):
        """The item's attempts as the budget reads them."""
        return budget._load(item)[2]

    def charged(self, item=ITEM):
        return len(budget._since_release(self.attempts(item)))

    def start(self, agent="implementer", item=ITEM):
        budget._start(item, agent)

    def recover(self):
        """GitHub answers again and the check pass runs."""
        self.fake.read_down.clear()
        self.fake.write_down.clear()
        waiting.check_pass()


class BudgetWritesTest(Base):
    def cut(self, down):
        self.start()
        getattr(self.fake, down).add((REPO, 1))
        with self.assertRaises(pool.AgentDeferred):
            pool.defer("self-deploy draining")

    def test_a_cut_attempt_whose_write_fails_is_not_charged(self):
        self.cut("write_down")
        self.assertEqual(self.charged(), 0)
        retry.restart()  # a self-deploy: the kept write is read back
        self.assertEqual(self.charged(), 0)
        self.recover()
        self.assertTrue(self.fake.record()["attempts"][0]["fault"])
        self.assertIsNone(retry.get(ITEM))

    def test_a_cut_attempt_whose_read_fails_is_not_charged(self):
        self.cut("read_down")
        self.recover()
        self.assertEqual(self.charged(), 0)

    def test_a_fault_outcome_that_cannot_be_written_or_read_is_not_charged(self):
        for down in ("write_down", "read_down"):
            with self.subTest(down=down):
                retry.reset()
                self.fake.records.clear()
                self.start()
                getattr(self.fake, down).add((REPO, 1))
                budget.record_outcome(REPO, 1, "implementer", "ERROR", fault=True)
                self.recover()
                self.assertEqual(self.charged(), 0)
                self.assertEqual(self.fake.record()["attempts"][0]["outcome"], "ERROR")
                self.assertIsNone(retry.get(ITEM))

    def test_a_return_kept_after_a_fault_outcome_never_overtakes_it(self):
        self.start()
        self.fake.read_down.add((REPO, 1))
        budget.record_outcome(REPO, 1, "implementer", "ERROR", fault=True)
        budget.returned(REPO, 1, "implementer")
        self.recover()
        self.assertEqual(self.charged(), 0)
        (attempt,) = self.fake.record()["attempts"]
        self.assertEqual((attempt["outcome"], attempt["fault"]), ("ERROR", True))
        self.assertIsNone(retry.get(ITEM))

    def test_a_kept_outcome_never_marks_a_later_attempt(self):
        self.fake.read_down.add((REPO, 1))
        budget.record_outcome(REPO, 1, "implementer", "ERROR", fault=True)
        self.fake.read_down.clear()
        self.start()  # started after the outcome: it is not that outcome's attempt
        waiting.check_pass()
        self.assertEqual(self.charged(), 1)
        self.assertIsNone(retry.get(ITEM))

    def test_a_resolved_rebase_whose_write_fails_still_counts(self):
        self.fake.write_down.add((REPO, 2))
        budget.record_progress(REPO, 2, "RESOLVED: pushed", agent="rebaser")
        self.assertEqual(budget.consecutive_rebases(REPO, 2, 5), 1)
        self.recover()
        self.assertEqual(
            [a["outcome"] for a in self.fake.record(PR)["attempts"]],
            ["RESOLVED: pushed"],
        )
        self.assertIsNone(retry.get(PR))

    def test_the_end_of_a_rebase_run_and_the_return_and_triage_marks_are_kept(self):
        budget.record_progress(REPO, 2, "RESOLVED: pushed", agent="rebaser")
        self.start("builder", PR)
        self.fake.write_down.add((REPO, 2))
        budget.end_rebase_run(REPO, 2)
        budget.returned(REPO, 2, "builder", kind="pr")
        self.assertEqual(budget.consecutive_rebases(REPO, 2, 5), 0)
        self.fake.write_down.add((REPO, 1))
        budget.record_triaged_ready(REPO, 1, "body")
        self.assertTrue(budget.triaged_ready(REPO, 1, "body"))
        self.recover()
        rebased, built = self.fake.record(PR)["attempts"]
        self.assertTrue(rebased["capped"])
        self.assertEqual(built["outcome"], "returned with no routed outcome")
        self.assertTrue(self.fake.record()["attempts"][0]["triaged"])

    def test_the_end_of_a_release_is_kept(self):
        self.assertTrue(budget.begin_release(ITEM, "k"))
        self.fake.write_down.add((REPO, 1))
        budget.finish_release(ITEM, "k")
        self.assertFalse(budget.begin_release(ITEM, "k"))
        self.recover()
        self.assertTrue(self.fake.record()["attempts"][0]["done"])

    def test_a_write_that_keeps_failing_past_the_cap_takes_the_gap_wait(self):
        recorded = self.patched(
            "consumer.waiting.record_gap_wait", wraps=waiting.record_gap_wait
        )
        self.start()
        self.fake.write_down.add((REPO, 1))
        budget.record_outcome(REPO, 1, "implementer", "ERROR", fault=True)
        for _ in range(retry.cap() + 1):
            waiting.check_pass()
        recorded.assert_called_once()
        self.file_gap.assert_called_once()
        self.assertTrue(retry.get(ITEM).spent)
        self.assertEqual(self.charged(), 0)
        self.escalate_fail.assert_not_called()
        self.assertNotIn((1, "needs-human"), self.fake.transitions)

    def test_an_item_whose_other_writes_work_waits_on_the_gap(self):
        self.start()
        retry.keep(ITEM, {"kind": "unwritable"}, "x")
        self.patched("consumer.waiting.write_kept", return_value=False)
        for _ in range(retry.cap() + 1):
            waiting.check_pass()
        self.assertIn((FLEET_REPO, GAP), self.fake.record()["targets"])
        self.assertEqual(self.fake.labels[(REPO, 1)], {"waiting"})


class BlockedByTest(Base):
    def setUp(self):
        super().setUp()
        self.release = self.patched("consumer.implement.apply_route")
        self.patched(
            "consumer.issue_state.current_issue_labels",
            side_effect=lambda r, n: self.fake.labels.get((r, n), set()),
        )

    def run_blocked(self, down="write_down"):
        """The implementer ran and named its blocker; the record then fails (`down`; None: it does not)."""
        self.start()
        if down:
            getattr(self.fake, down).add((REPO, 1))
        return implement._route_blocked_by(REPO, 1, BLOCKED)

    def assert_waits_after_a_retry(self):
        self.assertEqual(
            self.fake.labels[(REPO, 1)], {"fleet-in-progress"}
        )  # held, never claimed again meanwhile
        self.recover()
        self.assertEqual(self.fake.labels[(REPO, 1)], {"waiting"})
        self.assertIn(BLOCKER, self.fake.record()["targets"])
        self.assertEqual(self.charged(), 0)
        self.assertNotIn((1, "needs-human"), self.fake.transitions)
        self.release.assert_not_called()
        self.escalate_fail.assert_not_called()
        self.assertIsNone(retry.get(ITEM))

    def test_a_wait_that_cannot_be_written_is_retried_and_is_not_the_implementers_failure(
        self,
    ):
        for down in ("write_down", "read_down"):
            with self.subTest(down=down):
                retry.reset()
                self.fake.records.clear()
                self.fake.labels[(REPO, 1)] = {"fleet-in-progress"}
                out = self.run_blocked(down)
                self.assertIn("retried by the check pass", out)
                self.assert_waits_after_a_retry()

    def test_a_held_claim_is_neither_released_nor_claimed_nor_recovered(self):
        self.run_blocked()
        from consumer import issue_state, poll

        implement._release_claim("BLOCKED", REPO, 1)
        self.assertFalse(issue_state.claim_ready_issue(REPO, 1))
        with (
            patch("consumer.poll.load_enabled_repos", return_value=[REPO]),
            patch("consumer.poll.in_progress_issue_numbers", return_value=[1]),
        ):
            poll.recover_leaked_claims()
        self.assertEqual(self.fake.transitions, [])
        self.release.assert_not_called()

    def test_a_return_after_an_unreadable_blocker_wait_leaves_it_uncharged(self):
        self.run_blocked("read_down")
        budget.returned(REPO, 1, "implementer")
        self.assert_waits_after_a_retry()

    def test_a_blocker_that_cannot_be_read_waits_on_the_redelivery_uncharged(self):
        self.start()
        with (
            patch("consumer.waiting.read_target", return_value=waiting.COULD_NOT_READ),
            self.assertRaises(pool.RecordUnread),
        ):
            implement._route_blocked_by(REPO, 1, BLOCKED)
        pool.clear_deferred()
        self.assertEqual(self.charged(), 0)
        self.run_blocked(down=None)
        self.assertEqual(self.fake.labels[(REPO, 1)], {"waiting"})
        self.assertNotIn((1, "needs-human"), self.fake.transitions)

    def test_a_wait_that_keeps_failing_past_the_cap_takes_the_gap_wait_end_state(self):
        self.run_blocked()
        for _ in range(retry.cap() + 1):
            waiting.check_pass()
        self.assertTrue(retry.get(ITEM).spent)
        self.assertEqual(retry.get(ITEM).gap, GAP)
        self.assertTrue(retry.holds_wait(ITEM))  # still owed once the gap closes
        self.assertNotIn((1, "needs-human"), self.fake.transitions)
        self.escalate_fail.assert_not_called()


class OtherWritersTest(Base):
    def seed(self, targets=(), reason="why", item=ITEM, **extras):
        self.fake.records[(item.repo, item.number)] = waiting.format_record(
            list(targets), reason, **extras
        )

    def test_an_unwritten_wait_on_work_filed_elsewhere_is_not_a_fleet_step_failure(
        self,
    ):
        from consumer import closure

        self.fake.labels[(REPO, 1)] = {"waiting"}
        self.fake.write_down.add((REPO, 1))
        with (
            patch("consumer.closure._is_epic_or_defer", return_value=False),
            patch("consumer.repos.load_enabled_repos", return_value=[REPO]),
            patch(
                "consumer.cross_repo.file_elsewhere", return_value=([f"{REPO}#3"], [])
            ),
            patch("consumer.closure._fleet_step_failed") as failed,
        ):
            out = closure._route_elsewhere(
                REPO, 1, "t", "b", "main", "text", "", [(REPO, "t", "b")]
            )
        failed.assert_not_called()
        self.assertIn("waiting on it", out)
        self.recover()
        self.assertIn(BLOCKER, self.fake.record()["targets"])

    def test_a_refusal_is_not_kept(self):
        refusals: list[str] = []
        self.assertIs(
            waiting.wait_or_keep(ITEM, ["nonsense"], "r", on_refusal=refusals.append),
            False,
        )
        self.assertEqual((len(refusals), retry.get(ITEM)), (1, None))

    def test_a_blocker_that_cannot_be_marked_used_releases_nothing(self):
        self.seed()
        self.fake.write_down.add((REPO, 1))
        with (
            patch(
                "consumer.waiting.read_target",
                return_value={"state": "closed", "labels": []},
            ),
            patch("consumer.waiting.is_met", return_value=True),
            self.assertRaises(pool.RecordUnread),
        ):
            precondition.release_closed_blocker(
                ITEM, "why", None, f"blocked by {REPO}#3", ""
            )
        self.assertEqual(self.fake.transitions, [])

    def test_a_blocker_mark_that_cannot_be_rolled_back_is_kept(self):
        self.seed(item=PR)

        def limit(*a, **k):
            self.fake.write_down.add((REPO, 2))
            raise pool.UsageLimited("limit")

        with (
            patch(
                "consumer.waiting.read_target",
                return_value={"state": "closed", "labels": []},
            ),
            patch("consumer.waiting.is_met", return_value=True),
            patch("consumer.precondition._return_to_flow", side_effect=limit),
            self.assertRaises(pool.UsageLimited),
        ):
            precondition.release_closed_blocker(
                PR, "why", None, f"blocked by {REPO}#3", ""
            )
        self.recover()
        self.assertEqual(self.fake.record(PR)["stall"].get("released_blockers", []), [])

    def test_a_reroute_that_cannot_be_marked_does_not_run(self):
        self.seed(failure={"agent": "implementer", "outcome": "X", "cause": "c"})
        self.fake.write_down.add((REPO, 1))
        with (
            patch("consumer.precondition._reroute_failure") as reroute,
            patch("consumer.precondition._deployed_sha", return_value="abc"),
        ):
            self.assertEqual(
                precondition.reroute_item(ITEM, []), precondition._UNMARKED
            )
        reroute.assert_not_called()

    def test_a_reroute_mark_that_cannot_be_rolled_back_is_kept(self):
        self.seed(failure={"agent": "implementer", "outcome": "X", "cause": "c"})

        def limit(*a, **k):
            self.fake.write_down.add((REPO, 1))
            raise pool.UsageLimited("limit")

        with (
            patch("consumer.precondition._reroute_failure", side_effect=limit),
            patch("consumer.precondition._deployed_sha", return_value="abc"),
            self.assertRaises(pool.UsageLimited),
        ):
            precondition.reroute_item(ITEM, [])
        self.recover()
        self.assertNotIn("rerouted", self.fake.record())

    def test_a_forgotten_no_verdict_count_that_cannot_be_written_is_kept(self):
        for down in ("write_down", "read_down"):
            with self.subTest(down=down):
                retry.reset()
                self.seed(no_verdict={"closer": {"input": "a", "runs": 1}})
                getattr(self.fake, down).add((REPO, 1))
                no_verdict.forget(ITEM, "closer")
                self.recover()
                self.assertNotIn("no_verdict", self.fake.record())

    def test_a_resume_step_that_cannot_be_taken_does_not_run(self):
        entry = {
            "input": "a",
            "runs": 2,
            "gap": GAP,
            "resume": no_verdict.RESUME_PLANNER,
        }
        record = {"targets": [(FLEET_REPO, GAP)], "no_verdict": {"planner": entry}}
        self.seed(record["targets"], no_verdict=record["no_verdict"])
        self.fake.write_down.add((REPO, 1))
        with (
            patch("consumer.no_verdict._run_resume") as run,
            self.assertRaises(pool.RecordUnread),
        ):
            no_verdict.resume_step(ITEM, record, epic=False)()
        run.assert_not_called()

    def test_the_evidence_of_a_run_that_cannot_be_written_is_kept_and_the_newest_wins(
        self,
    ):
        self.seed()
        self.fake.write_down.add((REPO, 1))
        precondition.record_evidence(ITEM, "builder", "first")
        precondition.record_evidence(ITEM, "builder", "second")
        self.recover()
        self.assertEqual(
            self.fake.record()["evidence"]["fingerprint"],
            precondition.fingerprint("second"),
        )

    def test_an_owner_choice_that_cannot_be_written_is_kept(self):
        self.seed()
        self.fake.write_down.add((REPO, 1))
        self.assertFalse(waiting.record_choice(ITEM, "A", "do A"))
        self.recover()
        self.assertEqual(self.fake.record()["choice"]["option"], "A")

    def test_a_met_wait_that_cannot_be_cleared_is_cleared_later_and_still_counts_as_progress(
        self,
    ):
        self.seed([BLOCKER])
        self.fake.labels[(REPO, 1)] = {"ready"}
        self.fake.write_down.add((REPO, 1))
        waiting._clear(ITEM, met=True)
        self.recover()
        record = self.fake.record()
        self.assertEqual(record["targets"], [])
        self.assertTrue(record["attempts"][0]["progress"])

    def test_a_step_whose_met_checks_cannot_be_dropped_does_not_run(self):
        self.seed(checks=[CHECK])
        self.fake.write_down.add((REPO, 1))
        step = MagicMock()
        self.assertIn(
            "could not be dropped", waiting._next_step(ITEM, self.fake.record(), step)
        )
        step.assert_not_called()
        self.assertEqual(retry.get(ITEM).failures, 1)

    def test_a_spent_timed_wait_whose_marker_cannot_be_removed_is_not_woken(self):
        self.seed(stall={"timed_exhausted": True})
        self.fake.write_down.add((REPO, 1))
        with (
            patch("consumer.waiting._open_waiting", return_value=[(1, [])]),
            patch("consumer.waiting.current_issue_labels", return_value={"waiting"}),
            patch("consumer.closure.recheck_closure") as closer,
        ):
            self.assertEqual(waiting.wake_spent_waits(REPO), [])
        closer.assert_not_called()

    def test_a_wait_that_cannot_be_put_back_is_kept_and_not_refused_meanwhile(self):
        before = {"targets": [BLOCKER], "reason": "orig"}
        self.seed(reason="")
        self.fake.labels[(REPO, 1)] = {"waiting"}
        self.fake.write_down.add((REPO, 1))
        self.assertFalse(waiting.restore_waits(ITEM, before))
        with patch("consumer.waiting._refuse") as refuse:
            self.assertIn("not yet written", waiting._revalidate(ITEM))
        refuse.assert_not_called()
        self.fake.write_down.clear()
        retry.flush(ITEM)
        self.assertEqual(self.fake.record()["targets"], [BLOCKER])

    def test_a_retargeted_check_that_cannot_be_written_is_kept(self):
        old, new = (
            ("workflow_succeeded", (REPO, "a.yml", "a" * 40)),
            ("workflow_succeeded", (REPO, "b.yml", "b" * 40)),
        )
        self.seed(checks=[old])
        self.fake.write_down.add((REPO, 1))
        with patch("consumer.waiting._runnable_checks", return_value=([new], True, "")):
            waiting._retarget_unrunnable(ITEM, self.fake.record(), [old])
        self.fake.write_down.clear()
        retry.flush(ITEM)
        self.assertEqual(self.fake.record()["checks"], [new])

    def test_a_depth_refusal_whose_wait_cannot_be_written_stays_retryable(self):
        failure = {
            "agent": "waiting",
            "outcome": "REFUSED",
            "cause": f"the dependency chain through {REPO}#3 would exceed max_wait_chain",
        }
        self.seed(failure=failure)
        rows = [
            {
                "number": 1,
                "comments": [
                    {
                        "id": 10,
                        "body": self.fake.records[(REPO, 1)],
                        "user": {"login": "biffo-fleet[bot]", "type": "Bot"},
                    }
                ],
            }
        ]

        def unwritten(*a, **k):
            return waiting.UNWRITTEN

        with (
            patch("consumer.waiting._listing", return_value=rows),
            patch(
                "consumer.waiting.with_comments", side_effect=lambda repo, found: found
            ),
            patch("consumer.waiting.wait_on", side_effect=unwritten),
        ):
            waiting.retry_depth_refusals()
        self.assertEqual(self.fake.record()["failure"]["cause"], failure["cause"])

    def test_a_stall_dispatch_and_an_epic_timer_that_cannot_be_written(self):
        node = {
            "repo": REPO,
            "number": 1,
            "labels": set(),
            "rec": {"targets": [BLOCKER]},
        }
        self.seed([BLOCKER])
        self.fake.write_down.add((REPO, 1))
        with (
            patch("consumer.stall._load", return_value={(REPO, 1): node}),
            patch("consumer.stall.roots", return_value={(REPO, 1): set()}),
            patch("consumer.stall._parked_targets", return_value=set()),
            patch("consumer.stall.last_progress", return_value=(0.0, None)),
            patch(
                "consumer.stall.assess", return_value=("dispatch", f"{REPO}#3", BLOCKER)
            ),
            patch("consumer.stall._dispatch_ready") as dispatch,
        ):
            REAL_ESCALATE_STALLED([REPO])
        dispatch.assert_not_called()
        self.fake.write_down.clear()
        self.seed(recheck_at=1.0)
        self.fake.labels[(REPO, 1)] = {"waiting"}

        def closer(item, key, **kwargs):
            self.fake.write_down.add((REPO, 1))
            return "ran"

        with (
            patch("consumer.epic._gate_closer", return_value=("k", "")),
            patch("consumer.epic._run_counted_closure", side_effect=closer),
            patch("consumer.epic.closure_ran", return_value=True),
        ):
            epic._run_timed_closure(ITEM, self.fake.record())
        self.recover()
        self.assertNotIn("recheck_at", self.fake.record())


class KeptWaitReplayTest(Base):
    """A closer's wait kept after its write failed is replayed by the check pass. It was accepted when it was made, so a
    condition that is met by then is recorded, never refused as already met onto the fleet fault gap."""

    SHA = "abc123def4567"
    CHECK = ("delivered", (REPO, SHA))

    def keep_delivery_wait(self):
        """verify.delivery_gate()'s wait on delivered(): not yet delivered, so accepted; its write fails and is kept."""
        self.delivered = {"ok": False, "failed": False, "evidence": "deploy pending"}
        self.patched("consumer.checks.delivered", side_effect=lambda repo, sha: dict(self.delivered))
        self.fault = self.patched("consumer.retry.fault")
        self.fake.write_down.add((REPO, 1))
        refusals: list = []
        self.assertTrue(
            waiting.wait_or_keep(
                ITEM, [], waiting.CLOSER_PENDING_REASON, checks=[self.CHECK], on_refusal=refusals.append
            )
        )
        self.assertEqual(refusals, [])
        self.assertTrue(retry.holds_wait(ITEM))

    def test_a_kept_delivery_wait_met_by_the_replay_is_recorded_not_refused(self):
        self.keep_delivery_wait()
        self.delivered.update(ok=True, evidence="delivered")  # the deploy landed before the next check pass
        self.recover()
        self.fault.assert_not_called()
        self.assertEqual(self.fake.labels[(REPO, 1)], {"waiting"})
        self.assertEqual(self.fake.record()["checks"], [self.CHECK])
        self.assertFalse(retry.holds_wait(ITEM))
        self.assertIsNone(retry.get(ITEM))
        self.assertNotIn((1, "needs-human"), self.fake.transitions)

    def test_a_kept_wait_refused_for_another_reason_still_takes_the_fault_gap(self):
        self.keep_delivery_wait()
        self.delivered.update(failed=True, evidence="the delivery path is broken")  # can never be met
        self.fake.write_down.clear()
        retry.flush(ITEM)
        self.fault.assert_called_once()
        self.assertIn("can never be met", self.fault.call_args.args[1])
        self.assertNotIn((REPO, 1), self.fake.records)

    def test_a_new_closer_wait_on_a_met_check_is_still_refused(self):
        self.keep_delivery_wait()
        retry.reset()
        self.delivered.update(ok=True, evidence="delivered")
        refusals: list = []
        self.assertFalse(
            waiting.wait_or_keep(
                ITEM, [], waiting.CLOSER_PENDING_REASON, checks=[self.CHECK], on_refusal=refusals.append
            )
        )
        self.assertIn("already met", refusals[0])


REAL_ESCALATE_STALLED = stall.escalate_stalled


if __name__ == "__main__":
    unittest.main()
