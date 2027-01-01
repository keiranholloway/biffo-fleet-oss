"""One "could not read" result (consumer/reads.py) and the one capped retry path (consumer/retry.py)."""

from __future__ import annotations

import contextlib
import io
import json
import unittest
from unittest.mock import MagicMock, patch

from consumer import budget, config, epic, escalate, pool, reads, retry, waiting
from consumer.capability_gap import FLEET_REPO
from consumer.transition import Item

REPO = "o/r"
ITEM = Item(REPO, 1)
GAP = 900
TARGET = (REPO, 3)
REAL_FAIL = escalate.fail  # Base fakes escalate.fail; the fleet-fault tests run the real one


def ok(data=""):
    return MagicMock(returncode=0, stdout=data if isinstance(data, str) else json.dumps(data), stderr="")


def bad(stderr="HTTP 502: Bad Gateway"):
    return MagicMock(returncode=1, stdout="", stderr=stderr)


class Fake:
    """GitHub behind waiting._gh and the label writer: records, issue states and labels in memory.
    `down` holds ("comments"|"state", repo, number) reads that fail."""

    def __init__(self):
        self.records: dict[tuple[str, int], str] = {}
        self.states: dict[tuple[str, int], str] = {}
        self.labels: dict[tuple[str, int], set] = {(REPO, 1): {"waiting"}}
        self.down: set = set()
        self.reads: list = []
        self.writes: list = []
        self.transitions: list = []
        self.filed: list = []

    def gh(self, repo, args):
        body = next((a[5:] for a in args if a.startswith("body=")), None)
        if body is not None:
            path = args[3] if args[1] == "-X" else args[1]
            number = int(path.split("/")[-1]) // 10 if args[1] == "-X" else int(path.split("/")[4])
            self.records[(repo, number)] = body
            self.writes.append((repo, number, body))
            return ok("{}")
        if args[:1] != ["api"]:
            return ok("[]")
        comments = args[1] == "--paginate"
        parts = args[2 if comments else 1].split("/")
        if len(parts) < 5:
            return ok({"default_branch": "main"})
        node = (f"{parts[1]}/{parts[2]}", int(parts[4]))
        kind = "comments" if comments else "state"
        self.reads.append((kind, *node))
        if (kind, *node) in self.down:
            return bad()
        if comments:
            if node not in self.records:
                return ok("")
            return ok(
                {"id": node[1] * 10, "body": self.records[node], "user": {"login": "biffo-fleet[bot]", "type": "Bot"}}
            )
        return ok(
            {
                "state": self.states.get(node, "open"),
                "title": "t",
                "body": "b",
                "labels": [{"name": n} for n in self.labels.get(node, ())],
            }
        )

    def transition(self, item, state, *a, **k):
        self.transitions.append((item.repo, item.number, state))
        self.labels[(item.repo, item.number)] = {state} if state else set()
        return True

    def file_gap(self, title, body, instance=None, filed=None, **k):
        self.filed.append((title, body, instance))
        return GAP

    def record(self, node=(REPO, 1)):
        return waiting.parse_record(self.records[node])


class Base(unittest.TestCase):
    def patched(self, target, **kw):
        p = patch(target, **kw)
        mock = p.start()
        self.addCleanup(p.stop)
        return mock

    def setUp(self):
        retry.reset()
        waiting._unreadable_targets.clear()
        self.addCleanup(retry.reset)
        self.addCleanup(waiting._unreadable_targets.clear)
        self.addCleanup(pool.clear_deferred)
        self.fake = fake = Fake()
        fake.records[(REPO, 1)] = waiting.format_record([TARGET], "orig")
        self.patched("consumer.waiting._gh", new=fake.gh)
        self.sleeps = self.patched("consumer.reads.sleep")
        self.patched("consumer.waiting.transition", side_effect=fake.transition)
        self.patched("consumer.transition.transition", side_effect=fake.transition)
        self.patched("consumer.capability_gap.file_capability_gap", side_effect=fake.file_gap)
        self.patched("consumer.waiting.load_enabled_repos", return_value=[REPO, FLEET_REPO])
        self.patched(
            "consumer.waiting.current_issue_view", side_effect=lambda r, n: (False, set(fake.labels.get((r, n), ())))
        )
        self.patched("consumer.waiting._ensure_waiting_label")
        self.patched("consumer.waiting.enter_stateless")
        self.patched("consumer.waiting._fleet_issue_delivery", return_value=[])
        self.patched("consumer.waiting._running_all", return_value=True)
        # The listings return nothing: only the retry path can bring an item back.
        self.patched("consumer.waiting.waiting_with_checks", return_value=[])
        self.patched("consumer.waiting._open_escalated", return_value=[])
        self.patched("consumer.waiting._open_waiting", side_effect=lambda r: [(1, [TARGET])] if r == REPO else [])
        self.patched("consumer.extensions.check_pass_repo")
        self.patched("consumer.owner_only.post_missing_checklists", return_value=[])
        self.patched("consumer.stall.escalate_stalled", return_value=[])
        self.escalate_fail = self.patched("consumer.escalate.fail")
        self.decider = self.patched("consumer.escalate._decider_proposal")
        self.comment = self.patched("consumer.waiting._run")

    def assert_never_a_persons(self):
        self.escalate_fail.assert_not_called()
        self.decider.assert_not_called()
        self.comment.assert_not_called()
        self.assertNotIn("needs-human", [state for _, _, state in self.fake.transitions])


class StartupTest(Base):
    def test_a_waiting_item_whose_record_read_fails_is_left_and_rechecked_at_the_next_pass(self):
        self.fake.down = {("comments", REPO, 1)}
        outcomes = waiting.recheck_all_waiting()
        self.assertIn("could not be read", outcomes[0])
        self.assertEqual(self.fake.reads.count(("comments", REPO, 1)), reads.TRIES)
        self.assertEqual((self.fake.transitions, self.fake.writes), ([], []))
        self.assertEqual(self.fake.labels[(REPO, 1)], {"waiting"})
        self.assert_never_a_persons()
        self.fake.down = set()
        self.fake.states[TARGET] = "closed"
        self.assertEqual(waiting.check_pass(), ["o/r#1: released to ready"])
        self.assertIsNone(retry.get(ITEM))

    def test_an_unparseable_record_is_not_refused_or_released(self):
        self.fake.records[(REPO, 1)] = '<!-- fleet-record {"conditions": [, } -->'
        self.assertIn("could not be read", waiting.recheck_all_waiting()[0])
        self.assertEqual((self.fake.transitions, self.fake.writes), ([], []))
        self.assert_never_a_persons()


class RetryPathTest(Base):
    def test_table(self):
        cap = retry.cap()
        # (failed re-checks, retries counted on the item afterwards or None once it waits on the gap, gap filings)
        table = [(1, 1, 0), (cap, cap, 0), (cap + 1, None, 1), (cap + 4, None, 1)]
        for runs, counted, filings in table:
            with self.subTest(failed_rechecks=runs):
                retry.reset()
                self.fake.records = {(REPO, 1): waiting.format_record([TARGET], "orig")}
                self.fake.labels[(REPO, 1)] = {"waiting"}
                self.fake.filed.clear()
                self.fake.down = {("state", *TARGET)}
                for _ in range(runs):
                    waiting.recheck(ITEM)
                entry = retry.get(ITEM)
                self.assertEqual(entry.failures if entry else None, counted)
                self.assertEqual(len(self.fake.filed), filings)
                rec = self.fake.record()
                self.assertEqual(rec["reason"], "orig")  # its next step is kept
                self.assertEqual(rec["targets"], [TARGET, (FLEET_REPO, GAP)] if filings else [TARGET])
                self.assertEqual(rec.get("retry_gap"), GAP if filings else None)
                self.assertEqual(self.fake.labels[(REPO, 1)], {"waiting"})
                self.assert_never_a_persons()

    def spend(self):
        self.fake.down = {("state", *TARGET)}
        for _ in range(retry.cap() + 1):
            waiting.recheck(ITEM)

    def test_the_closed_gap_releases_the_item_without_the_item_closing_first(self):
        self.spend()
        self.assertEqual(self.fake.filed[0][2], "o/r#1")
        self.assertIn("does not require any item waiting on this issue to close", self.fake.filed[0][1])
        self.assertIn("still waiting on fleet gap", waiting.recheck(ITEM))
        self.fake.down = set()
        self.fake.states.update({TARGET: "closed", (FLEET_REPO, GAP): "closed"})
        self.assertEqual(waiting.recheck(ITEM), "released to ready")
        self.assertNotIn("retry_gap", self.fake.record())
        self.assert_never_a_persons()

    def test_a_closed_gap_with_the_target_still_unread_gives_fresh_retries(self):
        self.spend()
        self.fake.states[(FLEET_REPO, GAP)] = "closed"
        self.assertIn("still waiting on o/r#3", waiting.recheck(ITEM))
        self.assertEqual(retry.get(ITEM).failures, 1)
        self.assertEqual(self.fake.record()["targets"], [TARGET])

    def test_the_cap_is_the_config_key(self):
        self.patched("consumer.config.get", return_value=config.from_dict({"retries": {"per_item": 0}}))
        self.fake.down = {("state", *TARGET)}
        waiting.recheck(ITEM)
        self.assertEqual(len(self.fake.filed), 1)
        self.assertEqual(config.from_dict({}).item_retries, 3)
        with self.assertRaises(config.ConfigError):
            config.from_dict({"retries": {"per_item": -1}})

    def test_a_record_unread_at_the_cap_is_never_overwritten_and_retries_stop(self):
        before = dict(self.fake.records)
        self.fake.down = {("comments", REPO, 1)}
        waiting.recheck_all_waiting()
        for _ in range(retry.cap()):
            waiting.check_pass()
        self.assertTrue(retry.get(ITEM).spent)
        recheck = self.patched("consumer.waiting.recheck", wraps=waiting.recheck)
        self.patched("consumer.waiting.waiting_with_checks", side_effect=lambda r: [ITEM] if r == REPO else [])
        for _ in range(3):
            waiting.check_pass()
        recheck.assert_not_called()
        self.assertEqual([(t, i) for t, _, i in self.fake.filed], [(retry.GAP_TITLE, "o/r#1")])
        self.assertEqual((self.fake.writes, self.fake.records), ([], before))
        self.assertEqual(self.fake.labels[(REPO, 1)], {"waiting"})
        self.assertEqual([t for t in self.fake.transitions if t[:2] == (REPO, 1)], [])
        self.assert_never_a_persons()
        # An event re-check meanwhile files nothing more.
        waiting._recheck_one(ITEM, "something")
        self.assertEqual(len(self.fake.filed), 1)
        # The gap closes while the item is still open and unchanged: it is retried again.
        self.fake.down = set()
        self.fake.states.update({TARGET: "closed", (FLEET_REPO, GAP): "closed"})
        recheck.reset_mock()
        waiting.check_pass()
        self.assertIn((REPO, 1, "ready"), self.fake.transitions)
        self.assertIsNone(retry.get(ITEM))

    def test_a_gap_that_cannot_be_filed_is_filed_at_a_later_pass(self):
        self.patched("consumer.capability_gap.file_capability_gap", side_effect=[None, GAP])
        self.spend()
        self.assertTrue(retry.get(ITEM).spent)
        waiting.check_pass()
        self.assertIsNone(retry.get(ITEM))
        self.assertEqual(self.fake.record()["retry_gap"], GAP)

    def test_a_label_write_that_keeps_failing_reaches_the_cap(self):
        pr = Item(REPO, 1, "pr")
        self.patched("consumer.lease.held_since", return_value=None)
        self.patched("consumer.decide.current_labels", return_value=["waiting"])
        self.patched("consumer.waiting.transition", return_value=False)
        self.fake.states[TARGET] = "closed"
        for _ in range(retry.cap() + 1):
            waiting.recheck(pr)
        self.assertTrue(retry.get(pr).spent)
        self.assertEqual(len(self.fake.filed), 1)
        self.assert_never_a_persons()

    def test_a_stateless_issue_past_the_cap_waits_on_the_gap_then_is_triaged(self):
        target = Item(REPO, 3)
        self.fake.labels[TARGET] = set()
        broken = self.patched("consumer.waiting._gh_json", return_value=None)
        for _ in range(retry.cap() + 1):
            waiting._triage_stateless(TARGET)
        self.assertEqual(self.fake.record(TARGET)["reason"], waiting.STATELESS_RETRY_REASON)
        self.assertEqual(self.fake.labels[TARGET], {"waiting"})
        self.assert_never_a_persons()
        self.fake.states[(FLEET_REPO, GAP)] = "closed"
        broken.return_value = {"title": "t", "body": "b", "default_branch": "main"}
        trusted = self.patched("consumer.poll.issue_author_trusted", return_value=(True, ""))
        triage = self.patched("consumer.poll.dispatch_issue_triage", return_value="READY")
        self.assertIn("triage: READY", waiting.recheck(target))
        trusted.assert_called_once()
        triage.assert_called_once()
        self.assertNotIn((REPO, 3, "ready"), self.fake.transitions)  # never released untriaged

    def test_a_stateless_issue_with_leftover_conditions_is_still_triaged_after_the_gap(self):
        target = Item(REPO, 3)
        self.fake.labels[TARGET] = set()
        self.fake.records[TARGET] = waiting.format_record([(REPO, 4)], "stale")
        self.fake.states[(REPO, 4)] = "closed"
        broken = self.patched("consumer.waiting._gh_json", return_value=None)
        for _ in range(retry.cap() + 1):
            waiting._triage_stateless(TARGET)
        rec = self.fake.record(TARGET)
        self.assertEqual((rec["targets"], rec["depends"]), ([(FLEET_REPO, GAP)], ["o/r#4"]))
        self.fake.states[(FLEET_REPO, GAP)] = "closed"
        broken.return_value = {"title": "t", "body": "b", "default_branch": "main"}
        self.patched("consumer.poll.issue_author_trusted", return_value=(True, ""))
        triage = self.patched("consumer.poll.dispatch_issue_triage", return_value="READY")
        self.assertIn("triage: READY", waiting.recheck(target))
        triage.assert_called_once()
        self.assertNotIn((REPO, 3, "ready"), self.fake.transitions)

    def test_a_restart_while_a_stateless_gap_wait_is_ending_does_not_refuse_it(self):
        # The gap condition was dropped, then the poller stopped before the issue was sent back into the flow.
        self.fake.records[(REPO, 1)] = waiting.format_record([], waiting.STATELESS_RETRY_REASON)
        self.patched("consumer.transition._labels_of", return_value=["waiting"])
        self.patched("consumer.waiting._gh_json", return_value={"title": "t", "body": "b", "default_branch": "main"})
        self.patched("consumer.poll.issue_author_trusted", return_value=(True, ""))
        triage = self.patched("consumer.poll.dispatch_issue_triage", return_value="READY")
        self.assertIn("triage: READY", waiting.recheck_all_waiting()[0])
        triage.assert_called_once()
        self.assert_never_a_persons()

    def test_the_retry_gap_is_not_an_epic_milestone(self):
        self.fake.records[(REPO, 1)] = waiting.format_record([(FLEET_REPO, GAP)], "why", retry_gap=GAP)
        self.assertFalse(epic.has_milestones(REPO, 1))


class FleetFaultTest(Base):
    """#1162: a fault in the fleet's own bookkeeping waits on the reused fault gap (retry.fault()): no decider runs,
    nothing is put to the owner, and the item is never `needs-human`."""

    def assert_waits_on_the_fault_gap(self, item=ITEM):
        rec = self.fake.record((item.repo, item.number))
        self.assertEqual(rec["retry_gap"], GAP)
        self.assertIn((FLEET_REPO, GAP), rec["targets"])
        self.assertEqual(self.fake.transitions[-1], (item.repo, item.number, "waiting"))
        self.assertEqual(self.fake.filed[0][0], retry.FAULT_GAP_TITLE)
        self.assert_never_a_persons()

    def test_each_fleet_fault_waits_on_the_gap_with_no_decider_and_no_needs_human(self):
        for agent, outcome in sorted(escalate.BOOKKEEPING_FAULTS):
            with self.subTest(fault=f"{agent} {outcome}"):
                self.setUp()
                with patch("consumer.escalate._post") as post:
                    self.assertTrue(REAL_FAIL(ITEM, agent, outcome, "the fleet's own step failed", "detail"))
                post.assert_not_called()
                self.assert_waits_on_the_fault_gap()

    def test_a_budget_spent_on_attempts_that_all_succeeded_waits_on_the_gap(self):
        attempts = [{"at": "t", "agent": "implementer", "outcome": "PR_OPENED"}] * 3
        with patch("consumer.issue_state.current_issue_labels", return_value={"waiting"}), \
                patch("consumer.routes.apply_route") as route:
            budget._escalate(REPO, 1, attempts, 3, "issue", "implementer")
        route.assert_not_called()
        self.assert_waits_on_the_fault_gap()

    def test_a_budget_spent_on_a_failed_attempt_is_still_the_failure_route(self):
        attempts = [{"at": "t", "agent": "implementer", "outcome": "PR_OPENED"},
                    {"at": "t", "agent": "implementer", "outcome": "RETRIES_EXHAUSTED"}]
        self.assertFalse(budget.all_succeeded(attempts))
        self.assertFalse(budget.all_succeeded([{"at": "t", "agent": "prosecutor", "outcome": "BROKEN"}]))
        self.assertFalse(budget.all_succeeded([{"at": "t", "agent": "implementer", "outcome": None}]))
        self.assertTrue(budget.all_succeeded([{"at": "t", "agent": "prosecutor", "outcome": "builder FIXED"}]))
        self.assertTrue(budget.all_succeeded([{"at": "t", "agent": "rebaser", "outcome": "RESOLVED"}] * 2
                                             + [{"at": "t", "agent": "builder", "outcome": "FIXED"}]))

    def test_a_pr_sent_back_after_every_builder_fix_is_a_failure_not_a_fleet_fault(self):
        attempts = [{"at": "t", "agent": "builder", "outcome": "FIXED"}] * 3
        for agent in ("builder", "rebaser"):  # the rebaser is refused on the same spent budget
            with self.subTest(refused=agent), patch("consumer.retry.fault") as fault, \
                    patch("consumer.decide.current_labels", return_value=set()), \
                    patch("consumer.waiting.find_record", return_value=(1, {})), \
                    patch("consumer.routes.apply_route") as route:
                budget._escalate(REPO, 2, attempts, 3, "pr", agent)
            fault.assert_not_called()
            self.assertEqual(route.call_args.args[:2], ("budget", "SPENT"))
            self.assertIn("3 builder runs did not get the PR through", route.call_args.kwargs["cause"])
        self.assertFalse(escalate.is_fleet_fault({"agent": "budget", "outcome": "SPENT"}, attempts))

    def test_a_refused_wait_never_offers_redesign_or_close(self):
        with patch("consumer.escalate._post") as post:
            waiting._refuse(ITEM, "`#99` does not exist")
        post.assert_not_called()
        self.assertFalse([w for w in self.fake.writes if escalate.REDESIGN_OPTION in w[2] or escalate.CLOSE_OPTION in w[2]])
        self.assert_waits_on_the_fault_gap()

    def test_closing_the_fault_gap_releases_the_item_without_the_item_closing_first(self):
        retry.fault(ITEM, "its wait could not be recorded")
        self.assertIn("does not require any item waiting on this issue to close", self.fake.filed[0][1])
        self.assertIn("still waiting on fleet gap", waiting.recheck(ITEM))
        self.fake.states.update({TARGET: "closed", (FLEET_REPO, GAP): "closed"})
        self.assertEqual(waiting.recheck(ITEM), "released to ready")
        self.assertNotIn("retry_gap", self.fake.record())
        self.assert_never_a_persons()


class UnreadableDiffTest(Base):
    """#1162: the timed diff re-read is on the one capped path: never merged, and at the cap it waits on a gap."""

    PR = Item(REPO, 2, "pr")

    def setUp(self):
        super().setUp()
        self.fake.labels[(REPO, 2)] = {"waiting"}
        self.patched("consumer.decide.current_labels", side_effect=lambda r, n: set(self.fake.labels.get((r, n), ())))
        self.diff = self.patched("consumer.decide.pr_diff", return_value=None)
        self.patched("consumer.decide.take_unservable_diff", return_value=None)
        self.released = self.patched("consumer.waiting._release_pr", return_value="released")
        self.patched("consumer.waiting._pr_head_sha", return_value="abc1234")
        self.assertTrue(waiting.wait_for_diff_retry(self.PR, "the PR diff could not be read"))
        rec = self.fake.record((REPO, 2))
        rec["recheck_at"] = 1.0  # already due
        self.fake.records[(REPO, 2)] = waiting.format_record(rec.get("targets", []), rec["reason"],
                                                             recheck_at=1.0)

    def test_a_diff_that_stays_unreadable_is_never_released_and_waits_on_the_gap_at_the_cap(self):
        for _ in range(config.get().item_retries):
            self.assertIn("diff still cannot be read", waiting.recheck(self.PR))
            self.assertNotIn("retry_gap", self.fake.record((REPO, 2)))
        waiting.recheck(self.PR)
        rec = self.fake.record((REPO, 2))
        self.assertEqual(rec["retry_gap"], GAP)
        self.assertIn((FLEET_REPO, GAP), rec["targets"])
        self.assertEqual(self.fake.filed[0][0], retry.GAP_TITLE)
        self.released.assert_not_called()  # never run, so never merged, on a diff that was not read
        self.assert_never_a_persons()

    def test_a_diff_that_reads_again_releases_the_pr_and_ends_its_retries(self):
        waiting.recheck(self.PR)
        self.diff.return_value = "diff --git a/x b/x"
        self.assertEqual(waiting.recheck(self.PR), "released")
        self.assertIsNone(retry.get(self.PR))


class ReadsTest(Base):
    def log_of(self, run):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            result = run()
        return result, out.getvalue()

    def test_the_log_line_holds_reader_item_exit_code_and_first_error_line_and_no_token(self):
        token = "ghs_" + "a1B2" * 9
        opaque = "z9" * 20
        self.patched(
            "consumer.waiting._gh", return_value=bad(f"HTTP 401: Bad credentials {token} Bearer {opaque}\nsecond line")
        )
        for reader, run in (
            ("find_record", lambda: waiting.find_record(ITEM)[1]),
            ("read_target", lambda: waiting.read_target((REPO, 1))),
        ):
            with self.subTest(reader):
                result, text = self.log_of(run)
                self.assertIs(result, reads.COULD_NOT_READ)
                line = text.splitlines()[0]
                for part in (
                    f"reader=waiting.{reader}",
                    "item=o/r#1",
                    "gh_exit=1",
                    "error=HTTP 401: Bad credentials [redacted] Bearer [redacted]",
                ):
                    self.assertIn(part, line)
                self.assertNotIn("second line", text)
                self.assertNotIn(token, text)
                self.assertNotIn(opaque, text)

    def test_an_app_id_jwt_installation_token_is_redacted_whole(self):
        # ghs_<appid>_<header>.<payload>.<signature>, with no keyword before it to redact it by
        header, payload, signature = "eyJ" + "hbGci" * 4, "eyJ" + "pc3Mi" * 6, "Sig9" * 5 + "-tail" * 3 + "-"
        token = f"ghs_123456_{header}.{payload}.{signature}"
        self.patched("consumer.waiting._gh", return_value=bad(f"HTTP 401: rejected {token}. Try again"))
        result, text = self.log_of(lambda: waiting.read_target(TARGET))
        self.assertIs(result, reads.COULD_NOT_READ)
        self.assertIn("error=HTTP 401: rejected [redacted]. Try again (try 1 of 3)", text)
        for part in (header, payload, signature, "-tail"):
            self.assertNotIn(part, text)

    def test_no_token_for_the_owner_is_logged_without_one(self):
        self.patched("consumer.waiting._gh", new=ORIGINAL_GH)
        self.patched("consumer.waiting.env_for", side_effect=RuntimeError("mint failed: token ghp_abcdef123456"))
        result, text = self.log_of(lambda: waiting.read_target((REPO, 1)))
        self.assertIs(result, reads.COULD_NOT_READ)
        self.assertIn("gh_exit=none error=mint failed: token [redacted]", text)
        self.assertNotIn("ghp_abcdef", text)

    def test_a_failed_read_is_tried_three_times_with_a_backoff(self):
        gh = self.patched("consumer.waiting._gh", side_effect=[bad(), bad(), ok({"state": "OPEN"})])
        self.assertEqual(waiting.read_target(TARGET)["state"], "open")
        self.assertEqual(gh.call_count, 3)
        self.assertEqual([c.args[0] for c in self.sleeps.call_args_list], [0.5, 1.0])
        gh.reset_mock(side_effect=True)
        gh.return_value = bad()
        self.assertIs(waiting.read_target(TARGET), reads.COULD_NOT_READ)
        self.assertEqual(gh.call_count, 3)

    def test_a_real_404_is_absent_and_not_retried(self):
        gh = self.patched("consumer.waiting._gh", return_value=bad("gh: Not Found (HTTP 404)"))
        self.assertEqual(waiting.read_target(TARGET), waiting.NOT_FOUND)
        self.assertEqual(gh.call_count, 1)

    def test_could_not_read_cannot_be_taken_for_absent_or_no(self):
        for value in (reads.COULD_NOT_READ,):
            with self.assertRaises(TypeError):
                bool(value)
        self.assertIsNot(reads.COULD_NOT_READ, None)
        self.assertNotEqual(reads.COULD_NOT_READ, waiting.NOT_FOUND)


class ReplacedRegistriesTest(unittest.TestCase):
    def test_the_replaced_registries_are_gone(self):
        for name in (
            "_read_retries",
            "_unrestored",
            "_unmarked_spent",
            "_triage_retry",
            "_triage_failures",
            "MAX_UNREADABLE_RECHECKS",
            "CHAIN_READ_TRIES",
            "READ_FAILED",
        ):
            with self.subTest(name):
                self.assertFalse(hasattr(waiting, name))


ORIGINAL_GH = waiting._gh


if __name__ == "__main__":
    unittest.main()
