import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from consumer._testing import no_decider
from consumer import budget, bounds, pool, waiting
from consumer.routes import apply_route as real_apply_route

R, N = "o/r", 7


class FakeComments:
    """In-memory issue comments behind waiting._gh: the fleet-record comment is read and
    PATCHed in place, so the tests see exactly what GitHub would hold."""

    def __init__(self):
        self.comments = {}  # id -> body
        self.creates = 0

    def __call__(self, repo, args):
        out = MagicMock(returncode=0, stderr="", stdout="")
        if "--paginate" in args:
            out.stdout = "\n".join(json.dumps({"id": i, "body": b, "user": {"login": "biffo-fleet[bot]"}})
                                   for i, b in self.comments.items())
        else:
            body = args[args.index("-f") + 1][len("body="):]
            if "PATCH" in args:
                self.comments[int(args[3].rsplit("/", 1)[1])] = body
            else:
                self.creates += 1
                self.comments[100 + self.creates] = body
        return out

    def record(self):
        recs = [waiting.parse_record(b) for b in self.comments.values()]
        return [r for r in recs if r][-1] if any(recs) else None


class BudgetBase(unittest.TestCase):
    def setUp(self):
        self.addCleanup(pool.clear_deferred)  # an allowed dispatch whose agent never starts leaves its charge pending
        self.gh = FakeComments()
        g = patch("consumer.waiting._gh", side_effect=self.gh)
        g.start()
        self.addCleanup(g.stop)
        self.progress = None
        p = patch("consumer.budget.latest_progress", side_effect=lambda r, n, k="issue": self.progress)
        p.start()
        self.addCleanup(p.stop)
        self.labels = {"ready"}
        e = patch("consumer.budget.env_for", return_value={})
        e.start()
        self.addCleanup(e.stop)
        for target, fn in (("consumer.issue_state.current_issue_labels", lambda r, n: self.labels),
                           ("consumer.issue_state.current_issue_view", lambda r, n: (False, self.labels))):
            q = patch(target, side_effect=fn)
            q.start()
            self.addCleanup(q.stop)
        self.routed = []
        self.comments = []

        def route(agent, outcome, repo, number, **kw):  # the real route: a spent budget is needs-human (escalate.fail)
            self.routed.append((agent, outcome))
            return real_apply_route(agent, outcome, repo, number, **kw)

        def write(item, state):
            self.labels = {state}
            return True

        for target, fn in (("consumer.routes.apply_route", route),
                           ("consumer.transition.transition", write),
                           ("consumer.escalate._post", lambda item, body: self.comments.append(["gh", "--body", body]) or True)):
            q = patch(target, side_effect=fn)
            q.start()
            self.addCleanup(q.stop)

    def _run(self, agent, kind="issue"):
        """One automatic run: allowed, its agent started (which charges it), and returned."""
        self.assertTrue(budget.allow(R, N, agent, kind))
        with pool.agent_slot():
            pass
        budget.returned(R, N, agent, kind)


@no_decider
class BudgetTest(BudgetBase):
    def test_three_allowed_fourth_refused_one_comment_fifth_silent(self):
        agents = ["implementer", "verifier", "closer"]
        self._run("implementer")
        self._run("verifier")
        self.assertTrue(budget.allow(R, N, "closer"))
        with pool.agent_slot():
            pass
        budget.record_outcome(R, N, "closer", "GAPS")
        self.assertFalse(budget.allow(R, N, "implementer"))
        self.assertEqual(self.routed, [("budget", "SPENT")])
        self.assertEqual(len(self.comments), 1)
        body = self.comments[0][-1]
        for a in agents:
            self.assertIn(a, body)
        self.assertIn("GAPS", body)
        self.assertFalse(budget.allow(R, N, "implementer"))
        self.assertEqual(len(self.comments), 1)
        self.assertEqual(len(self.routed), 1)

    def test_triage_runs_are_never_charged(self):
        for _ in range(5):
            self.assertTrue(budget.allow(R, N, "triage"))
            with pool.agent_slot():
                pass
            budget.returned(R, N, "triage")
        self.assertTrue(budget.allow(R, N, "implementer"))
        self.assertEqual(self.routed, [])

    def test_triaged_ready_is_tied_to_the_body(self):
        self.assertFalse(budget.triaged_ready(R, N, "body"))
        budget.record_triaged_ready(R, N, "body")
        self.assertTrue(budget.triaged_ready(R, N, "body"))
        self.assertFalse(budget.triaged_ready(R, N, "edited body"))

    def test_migration_entry_does_not_count_against_the_budget(self):
        self.assertTrue(budget.allow(R, N, "implementer"))
        self.assertTrue(budget.allow(R, N, "verifier"))
        item = waiting.Item(R, N)
        cid, rec, attempts = budget._load(item)
        attempts.append({"at": budget._now().isoformat(), "agent": "template-ownership-migration", "outcome": "retriaged"})
        budget._save(item, cid, rec, attempts)
        self.assertTrue(budget.allow(R, N, "implementer"))  # two prior attempts + the pass entry: still one left
        self.assertIn("template-ownership-migration", [a["agent"] for a in self.gh.record()["attempts"]])

    def test_attempts_round_trip_through_the_record(self):
        for a in ("implementer", "verifier", "closer"):
            self._run(a)
        rec = self.gh.record()
        self.assertEqual([x["agent"] for x in rec["attempts"]], ["implementer", "verifier", "closer"])
        self.assertEqual(set(rec["attempts"][0]), {"at", "agent", "outcome"})
        self.assertEqual(self.gh.creates, 1)
        body = next(iter(self.gh.comments.values()))
        self.assertIn("Automatic attempts since the last progress: 3 of 3", body)

    def test_attempts_keep_existing_wait_condition(self):
        waiting._write_record(waiting.Item(R, N), None, [("o/other", 5)], "why")
        self.assertTrue(budget.allow(R, N, "implementer"))
        with pool.agent_slot():
            pass
        budget.record_outcome(R, N, "implementer", "DONE")
        rec = self.gh.record()
        self.assertEqual(rec["targets"], [("o/other", 5)])
        self.assertEqual(rec["reason"], "why")
        self.assertEqual(rec["attempts"][0]["outcome"], "DONE")
        self.assertEqual(self.gh.creates, 1)
        # and a wait written afterwards keeps the attempts
        waiting._write_record(waiting.Item(R, N), 101, rec["targets"], rec["reason"], **waiting._extras(rec))
        self.assertEqual(len(self.gh.record()["attempts"]), 1)

    def _spend(self):
        for _ in range(3):
            self._run("implementer")

    def test_owner_progress_after_spent_attempts_allows_next(self):
        self._spend()
        self.progress = datetime.now(timezone.utc) + timedelta(seconds=5)
        self.assertTrue(budget.allow(R, N, "implementer"))
        self.assertEqual(self.routed, [])

    def test_progress_before_attempts_does_not_help(self):
        self.progress = datetime.now(timezone.utc) - timedelta(hours=1)
        self._spend()
        self.assertFalse(budget.allow(R, N, "implementer"))

    def _attempt(self, agent, outcome):
        at = datetime.now(timezone.utc).isoformat()
        _id, rec = waiting.find_record(waiting.Item(R, N))
        attempts = list((rec or {}).get("attempts") or []) + [{"at": at, "agent": agent, "outcome": outcome}]
        waiting.update_record(waiting.Item(R, N), attempts=attempts)

    def test_release_marker_is_not_an_attempt_and_earlier_attempts_are_not_charged(self):
        self._attempt("verifier", "NOT_READY")
        self._attempt("verifier", "NOT_READY")
        self._attempt("verifier", budget.ANSWER_RELEASE)  # the startup release of the answered item
        self._attempt("verifier", "READY")
        self.assertTrue(budget.allow(R, N, "implementer"))
        self.assertEqual(self.routed, [])
        # the marker stays in the record, so the release stays once-only; one more attempt fits, the next does not
        outcomes = [a["outcome"] for a in self.gh.record()["attempts"]]
        self.assertIn(budget.ANSWER_RELEASE, outcomes)
        with pool.agent_slot():  # the implementer allowed above starts
            pass
        self._run("implementer")
        self.assertFalse(budget.allow(R, N, "implementer"))

    def test_refused_claim_is_needs_human_at_once_and_no_decision(self):
        self._spend()
        with patch("consumer.escalate.decide") as decide:
            self.assertFalse(budget.allow(R, N, "implementer"))
        decide.assert_not_called()
        self.assertEqual(self.labels, {"needs-human"})
        self.assertEqual(len(self.comments), 1)
        failure = self.gh.record()["failure"]
        self.assertEqual((failure["agent"], failure["outcome"]), ("budget", "SPENT"))
        self.assertTrue(failure["cause"].startswith("implementer:"))

    def test_limit_comes_from_manifest(self):
        with tempfile.TemporaryDirectory() as d:
            text = Path(bounds.REPO_ROOT, bounds.MANIFEST_NAME).read_text().replace(
                "max_recheck_attempts: 3", "max_recheck_attempts: 1")
            Path(d, bounds.MANIFEST_NAME).write_text(text)
            with patch("consumer.bounds.REPO_ROOT", d):
                self.assertEqual(budget.limit(), 1)
                self._run("implementer")
                self.assertFalse(budget.allow(R, N, "implementer"))
        self.assertEqual(budget.limit(), 3)


class ProgressTest(unittest.TestCase):
    def test_owner_comment_edit_label_and_merged_pr_are_progress(self):
        t = lambda m: (datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=m)).isoformat()
        comments = [{"author": {"login": "example-owner"}, "authorAssociation": "OWNER", "createdAt": t(1)},
                    {"author": {"login": "biffo-fleet[bot]"}, "authorAssociation": "NONE", "createdAt": t(50)}]
        graph = {"data": {"repository": {"issue": {
            "userContentEdits": {"nodes": [{"editor": {"login": "example-owner"}, "createdAt": t(2)}]},
            "timelineItems": {"nodes": [{"actor": {"login": "example-owner"}, "createdAt": t(3)}]}}}}}
        prs = [{"title": "x", "body": "Fixes #7", "mergedAt": t(4)}, {"title": "y", "body": "#70", "mergedAt": t(99)}]

        def gh(args, repo):
            return graph if "graphql" in args else prs

        with patch("consumer.owner_comments.fetch_raw_comments", return_value=comments), \
                patch("consumer.budget._gh_json", side_effect=gh):
            self.assertEqual(budget.latest_progress(R, 7).isoformat(), t(4))
            prs.pop(0)
            self.assertEqual(budget.latest_progress(R, 7).isoformat(), t(3))
            graph["data"]["repository"]["issue"]["timelineItems"]["nodes"] = []
            self.assertEqual(budget.latest_progress(R, 7).isoformat(), t(2))


class DispatchPointsTest(unittest.TestCase):
    """Each automatic dispatch point asks the budget first and starts no agent when refused."""

    def test_claim_ready_issue(self):
        from consumer import issue_state
        with patch("consumer.issue_state.current_issue_view", return_value=(False, {"ready"})), \
                patch("consumer.issue_state.repo_at_capacity", return_value=False), \
                patch("consumer.budget.allow", return_value=False) as allow, \
                patch("consumer.transition.transition") as tr:
            self.assertFalse(issue_state.claim_ready_issue(R, N))
        allow.assert_called_once_with(R, N, "implementer")
        tr.assert_not_called()

    def test_waiting_release_dispatch_asks_budget(self):
        """A re-check that releases a waiter to ready dispatches through claim_ready_issue(),
        which asks the budget first; a refusal starts no agent."""
        from consumer import issue_state, poll, waiting
        from consumer.transition import Item

        def dispatch(repo, number, *a, **k):
            return "claimed" if issue_state.claim_ready_issue(repo, number) else "not claimed"

        with patch("consumer.waiting.current_issue_view", return_value=(False, {"waiting"})), \
                patch("consumer.transition._labels_of", return_value={"waiting"}), \
                patch("consumer.waiting.find_record", return_value=(1, {"targets": []})), \
                patch("consumer.waiting._clear"), \
                patch("consumer.transition._write_issue", return_value=True), \
                patch("consumer.pool._DISPATCHER", object()), \
                patch.object(poll, "submit_background", side_effect=lambda fn, *a, **k: fn(*a, **k)), \
                patch("consumer.escalate._view", return_value={"title": "t", "body": "b"}), \
                patch.object(poll, "repo_at_capacity", return_value=False), \
                patch.object(poll, "_default_branch", return_value="main"), \
                patch.object(poll, "dispatch_issue", side_effect=dispatch), \
                patch("consumer.issue_state.current_issue_view", return_value=(False, {"ready"})), \
                patch("consumer.issue_state.repo_at_capacity", return_value=False), \
                patch("consumer.budget.allow", return_value=False) as allow:
            self.assertEqual(waiting.recheck(Item(R, N)), "released to ready")
        allow.assert_called_with(R, N, "implementer")


@no_decider
class PrBudgetTest(BudgetBase):
    """The loop budget covers PRs (ADR-0020 path 6): four automatic builder dispatches on one PR,
    the fourth refused and the PR at needs-human."""

    def setUp(self):
        super().setUp()
        q = patch("consumer.decide.current_labels", side_effect=lambda r, n: self.labels)
        q.start()
        self.addCleanup(q.stop)

    def test_fourth_builder_dispatch_on_a_pr_is_refused_and_routed(self):
        for _ in range(3):
            self._run("builder", "pr")
        self.assertFalse(budget.allow(R, N, "builder", "pr"))
        self.assertEqual(self.routed, [("budget", "SPENT")])
        self.assertIn("PR", self.comments[0][-1])
        self.assertEqual(self.labels, {"needs-human"})
        self.assertFalse(budget.allow(R, N, "builder", "pr"))  # already needs-human: silent
        self.assertEqual(len(self.comments), 1)

    def test_a_human_push_resets_the_count(self):
        for _ in range(3):
            self._run("builder", "pr")
        self.progress = datetime.now(timezone.utc) + timedelta(seconds=5)
        self.assertTrue(budget.allow(R, N, "builder", "pr"))
        self.assertEqual(self.routed, [])

    def test_latest_progress_counts_a_non_fleet_push_but_not_a_fleet_one(self):
        def commit(date, login):
            return {"commit": {"committedDate": date, "authors": {"nodes": [
                {"name": login, "user": {"login": login, "databaseId": 5}}]}}}
        pr = {"commits": {"nodes": [commit("2031-10-04T10:00:00Z", "someone"),
                                    commit("2031-10-04T11:00:00Z", "biffo-fleet[bot]")]}}
        pr["commits"]["nodes"].append(commit("2031-10-04T12:00:00Z", "biffo-fleet"))  # a user named after the slug
        pr["commits"]["nodes"].append({"commit": {"committedDate": "2031-10-04T13:00:00Z", "authors": {"nodes": [
            {"name": "biffo-fleet[bot]", "user": None}]}}})
        times = budget._human_push_times(pr, "biffo-fleet[bot]")
        self.assertEqual([t.isoformat() for t in times], ["2031-10-04T10:00:00+00:00", "2031-10-04T12:00:00+00:00"])


@no_decider
class FleetFaultAttemptTest(BudgetBase):
    """An attempt that ended in a fleet fault is not an attempt at the work. An
    implementer's attempt was charged, then its agent was deferred by a self-deploy drain and never started; with
    a triage attempt deferred the same way, the issue was parked "budget spent (3)" after one real run."""

    def setUp(self):
        super().setUp()
        q = patch("consumer.decide.current_labels", side_effect=lambda r, n: self.labels)
        q.start()
        self.addCleanup(q.stop)

    def tearDown(self):
        pool.clear_deferred()

    def _deferred(self, reason="self-deploy draining"):
        with self.assertRaises(pool.AgentDeferred):
            pool.defer(reason)
        pool.clear_deferred()

    def _ran(self):
        with pool.agent_slot():
            pass

    def test_an_attempt_deferred_before_its_agent_started_is_not_charged(self):
        """A dispatch deferred by a self-deploy drain before its agent started records nothing."""
        self.assertTrue(budget.allow(R, N, "implementer"))
        self._deferred()
        for _ in range(3):
            self._run("implementer")
        self.assertFalse(budget.allow(R, N, "implementer"))
        self.assertEqual(len(self.gh.record()["attempts"]), 3)  # the deferred dispatch left no entry
        self.assertEqual(self.comments[0][-1].count("implementer -- "), 3)

    def test_a_run_that_started_and_was_cut_off_is_charged(self):
        """A run that kills the poller every time is a loop: it is bounded."""
        for _ in range(3):
            self.assertTrue(budget.allow(R, N, "builder", "pr"))
            with pool.agent_slot():
                pass  # started; the process dies before the run returns: no outcome is ever filled in
        self.assertFalse(budget.allow(R, N, "builder", "pr"))
        self.assertEqual(self.routed, [("budget", "SPENT")])

    def test_a_run_the_fleet_cut_short_with_its_own_deferral_is_not_charged(self):
        """The implementer started, then the same dispatch's next agent was deferred
        by a self-deploy drain ("claim_next_ready error ... AgentDeferred('self-deploy draining')"); with frequent
        self-deploys, runs the fleet itself stopped spent the budget. A deferral un-charges the attempt."""
        for _ in range(3):
            self.assertTrue(budget.allow(R, N, "implementer"))
            with pool.agent_slot():
                pass  # the first agent started (charged) ...
            self._deferred()  # ... and the dispatch was then cut short by the drain
        self.assertTrue(budget.allow(R, N, "implementer"))
        attempts = self.gh.record()["attempts"]
        self.assertEqual(len(attempts), 3)
        self.assertTrue(all(a.get("fault") for a in attempts))
        self.assertTrue(all(a["outcome"] == "cut short by the fleet (self-deploy draining)" for a in attempts))

    def test_a_deferral_never_un_charges_an_attempt_that_already_has_its_outcome(self):
        self.assertTrue(budget.allow(R, N, "builder", "pr"))
        with pool.agent_slot():
            pass
        budget.record_outcome(R, N, "builder", "FIXED", "pr")
        self._deferred()
        attempt = self.gh.record()["attempts"][0]
        self.assertEqual(attempt["outcome"], "FIXED")
        self.assertNotIn("fault", attempt)

    def test_a_disk_headroom_deferral_is_the_fleet_too(self):
        self.assertTrue(budget.allow(R, N, "implementer"))
        with pool.agent_slot():
            pass
        self._deferred("disk headroom")
        attempt = self.gh.record()["attempts"][0]
        self.assertTrue(attempt["fault"])
        self.assertEqual(attempt["outcome"], "cut short by the fleet (disk headroom)")

    def test_three_started_runs_spend_the_budget(self):
        for _ in range(3):
            self._run("builder", "pr")
        self.assertFalse(budget.allow(R, N, "builder", "pr"))
        self.assertEqual(self.routed, [("budget", "SPENT")])

    def test_one_allowed_dispatch_is_charged_once_however_many_agents_it_starts(self):
        """The builder's self-correction retry runs a second agent in the same dispatch: one attempt."""
        self.assertTrue(budget.allow(R, N, "builder", "pr"))
        for _ in range(2):
            with pool.agent_slot():
                pass
        self.assertEqual(len(self.gh.record()["attempts"]), 1)

    def test_an_allowed_dispatch_that_starts_no_agent_records_nothing(self):
        self.assertTrue(budget.allow(R, N, "builder", "pr"))
        self.assertIsNone(self.gh.record())

    def test_returned_never_overwrites_a_routed_outcome(self):
        self.assertTrue(budget.allow(R, N, "builder", "pr"))
        with pool.agent_slot():
            pass
        budget.record_outcome(R, N, "builder", "FIXED", "pr")
        budget.returned(R, N, "builder", "pr")
        self.assertEqual([a["outcome"] for a in self.gh.record()["attempts"]], ["FIXED"])

    def test_the_record_shows_the_charged_attempts_not_every_entry(self):
        """A record reading "4 of 3" or "5 of 3" is wrong: releases were counted."""
        self._attempt_entry({"agent": "reeval", "outcome": budget.ANSWER_RELEASE})
        self._run("builder", "pr")
        body = next(iter(self.gh.comments.values()))
        self.assertIn("Automatic attempts since the last progress: 1 of 3", body)

    def _attempt_entry(self, entry):
        item = waiting.Item(R, N, "pr")
        cid, rec, attempts = budget._load(item)
        budget._save(item, cid, rec, attempts + [{"at": budget._now().isoformat(), **entry}])

    def test_an_interrupted_implementer_attempt_is_charged(self):
        """A child killed by a signal may be the OOM killer on every run: charged, so the loop is bounded."""
        from consumer import implement
        self.labels = {"fleet-in-progress"}
        with patch.object(implement, "post_comment_on_issue"), patch("consumer.transition.transition"):
            for _ in range(3):
                self.assertTrue(budget.allow(R, N, "implementer"))
                with pool.agent_slot():
                    pass
                implement.requeue_interrupted(R, N, "the agent run")
        self.assertFalse(budget.allow(R, N, "implementer"))
        self.assertTrue(all("interrupted" in a["outcome"] for a in self.gh.record()["attempts"][:3]))

    def test_an_attempt_routed_as_an_environment_fault_is_not_charged(self):
        from consumer.escalate import exception_fault
        with patch("consumer.escalate.fail_on_fault", return_value=True):
            for _ in range(3):
                self.assertTrue(budget.allow(R, N, "implementer"))
                with pool.agent_slot():
                    pass
                real_apply_route("implementer", "ERROR", R, N, fault=exception_fault(RuntimeError("clone failed")))
        self.assertTrue(budget.allow(R, N, "implementer"))
        self.assertEqual(self.gh.record()["attempts"][0]["outcome"], "ERROR")

    def test_a_judgement_is_still_charged(self):
        for _ in range(3):
            self._run("builder", "pr")
            budget.record_outcome(R, N, "builder", "COULD_NOT_FIX", "pr")
        self.assertFalse(budget.allow(R, N, "builder", "pr"))

class UpdateFromBaseIsProgressTest(BudgetBase):
    """A PR BEHIND with a failed required check is updated from its base (decide); the
    update is progress, so a spent builder budget does not park the PR when the checks fail again."""

    def setUp(self):
        super().setUp()
        q = patch("consumer.decide.current_labels", side_effect=lambda r, n: self.labels)
        q.start()
        self.addCleanup(q.stop)

    def test_spent_budget_then_update_from_base_then_failing_again_gets_the_builder(self):
        for _ in range(3):
            self._run("builder", "pr")
        details = [{"name": "Dependency Audit", "runner_lost": None, "attempt": 2}]
        from consumer import decide
        with patch("consumer.decide.current_head_sha", return_value="old"), \
                patch("consumer.decide.pr_diff", return_value="diff --git a/x b/x\n"), \
                patch("consumer.decide.env_for", return_value={}), \
                patch("consumer.decide.merge", return_value=False), \
                patch("consumer.decide.open_high_severity_codeql_alerts", return_value=[]), \
                patch("consumer.decide.read_merge_state", return_value=("BLOCKED", "")), \
                patch("consumer.decide.standing_rejections", return_value=[]), \
                patch("consumer.decide.failed_check_details", return_value=details), \
                patch("consumer.decide.base_branch_name", return_value="dev"), \
                patch("consumer.decide.required_check_contexts", return_value=["Dependency Audit"]), \
                patch("consumer.decide.behind_base", return_value=True), \
                patch("consumer.decide.collect_trailers", return_value=[]), \
                patch("consumer.merge_order.ahead_of", return_value=None), \
                patch("consumer.decide.head_after_update", return_value="new"), \
                patch("consumer.decide.update_branch", return_value=True) as update, \
                patch("consumer.decide.post_comment"), \
                patch("consumer.poll.carry_verdict"), \
                patch("consumer.waiting.wait_on", return_value=True):
            decide.decide(R, N, "SURVIVES", "old")
        update.assert_called_once_with(R, N)
        entry = self.gh.record()["attempts"][-1]
        self.assertTrue(entry["progress"])
        # the checks fail again on the new head: the builder is dispatched, not parked at needs-human
        self.assertTrue(budget.allow(R, N, "builder", "pr"))
        self.assertEqual(self.routed, [])


@no_decider
class ClosedBlockerIsProgressTest(BudgetBase):
    """A blocker the item waited on closing is progress, like an owner comment: a PR waited on
    its out-of-scope blocker; when the blocker closed the PR was re-dispatched with the attempt that
    found the blocker still charged, and was parked "budget spent (3)" two runs later."""

    def setUp(self):
        super().setUp()
        q = patch("consumer.decide.current_labels", side_effect=lambda r, n: self.labels)
        q.start()
        self.addCleanup(q.stop)

    def _wait_on_blocker(self, item):
        cid, rec, attempts = budget._load(item)
        waiting._write_record(item, cid, [(R, 1596)], "out-of-scope blocker", attempts=attempts)

    def _release(self, item):
        self.labels = {"waiting"}
        with patch("consumer.waiting.is_met", return_value=True), \
             patch("consumer.waiting.transition", return_value=True), \
             patch("consumer.poll.redispatch_pr", return_value="SURVIVES"):
            waiting.recheck_pr(item)
        self.labels = set()

    def test_a_closed_blocker_resets_the_count(self):
        item = waiting.Item(R, N, "pr")
        for _ in range(3):
            self._run("builder", "pr")
        self._wait_on_blocker(item)
        self._release(item)
        self.assertTrue(budget.allow(R, N, "builder", "pr"))
        self.assertEqual(self.routed, [])
        self.assertFalse(any(a.get("progress") for a in self.gh.record().get("attempts", [])))  # pruned with what it reset

    def test_the_progress_entry_is_not_an_attempt(self):
        item = waiting.Item(R, N, "pr")
        self._run("builder", "pr")
        self._wait_on_blocker(item)
        self._release(item)
        entry = self.gh.record()["attempts"][-1]
        self.assertTrue(entry["progress"])
        self.assertIn(f"{R}#1596", entry["outcome"])
        for _ in range(3):  # the attempt before it is no longer charged, and the entry itself is not one
            self._run("builder", "pr")
        self.assertFalse(budget.allow(R, N, "builder", "pr"))

    def test_a_wait_with_no_blocker_is_not_progress(self):
        """A PR waiting only on its own check suite has not been unblocked by anything."""
        item = waiting.Item(R, N, "pr")
        for _ in range(3):
            self._run("builder", "pr")
        cid, rec, attempts = budget._load(item)
        waiting._write_record(item, cid, [], "", attempts=attempts, events=[("check_suite", "abc")])
        self.labels = {"waiting"}
        with patch("consumer.waiting._events_met", return_value=True), \
             patch("consumer.waiting.transition", return_value=True), \
             patch("consumer.poll.redispatch_pr", return_value="SURVIVES"):
            waiting.recheck_pr(item)
        self.labels = set()
        self.assertFalse(budget.allow(R, N, "builder", "pr"))


if __name__ == "__main__":
    unittest.main()
