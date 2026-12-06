import unittest
from unittest.mock import MagicMock, patch

from consumer import no_verdict, poll, retry, transition as tr
from consumer.escalate import decide as REAL_DECIDE
from consumer.test_budget import BudgetBase
from consumer.test_no_verdict import Fake
from consumer.transition import Item

R, N = "o/r", 7
LIVE = "Done when:\n- [ ] A live E2E run passes\n- [ ] #16 closed"


class NoopReadyWriteTest(unittest.TestCase):
    def _write(self, before):
        with patch("consumer.transition._labels_of", return_value=before), \
             patch("consumer.transition._write_issue", return_value=True), \
             patch("consumer.poll.dispatch_ready") as dr:
            tr.transition(Item(R, N), "ready")
        return dr

    def test_ready_on_ready_dispatches_nothing(self):
        self._write({"ready"}).assert_not_called()

    def test_ready_on_other_dispatches_once(self):
        self._write({"needs-human"}).assert_called_once_with(R, N)


class PreClaimRetriageTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.closure_gaps.fetch_raw_comments", return_value=[])
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.triage.epic_issue_labels", return_value=set())
        p.start()
        self.addCleanup(p.stop)

    def _dispatch(self, labels, triage_outcome="READY: x"):
        with patch("consumer.live_done_when.needs_live_retriage", return_value=True), \
             patch("consumer.live_done_when.is_live_only", return_value=False), \
             patch.object(poll, "current_issue_labels", return_value=labels), \
             patch.object(poll.budget, "allow", return_value=True) as allow, \
             patch("consumer.triage.check_ready_for_triage", return_value=triage_outcome) as triage, \
             patch.object(poll, "claim_ready_issue", return_value=True) as claim, \
             patch.object(poll, "is_live_only_body", return_value=False), \
             patch.object(poll, "implement_issue", return_value="PR_OPENED") as impl, \
             patch("consumer.transition.transition") as write, \
             patch.object(poll, "log"):
            out = poll.dispatch_issue(R, N, "t", LIVE, "main", handoff=False)
        return out, allow, triage, claim, impl, write

    def test_needs_human_issue_runs_no_triage_and_dispatches_nothing(self):
        out, allow, triage, claim, impl, _ = self._dispatch({"needs-human"})
        self.assertEqual(out, "not claimed")
        for m in (allow, triage, claim, impl):
            m.assert_not_called()

    @patch("consumer.budget.triaged_ready", new=lambda *a, **k: False)  # the triage record is read: not triaged
    def test_ready_issue_claims_in_same_call_and_writes_no_label(self):
        out, allow, triage, claim, impl, write = self._dispatch({"ready"})
        allow.assert_not_called()
        self.assertTrue(triage.call_args.kwargs["keep_ready"])
        claim.assert_called_once()
        impl.assert_called_once()
        write.assert_not_called()

    @patch("consumer.budget.triaged_ready", new=lambda *a, **k: False)  # the triage record is read: not triaged
    def test_a_triage_outcome_other_than_ready_never_claims(self):
        for outcome in ("NONE: anything", "NO_VERDICT: the triage ended without a verdict twice"):
            with self.subTest(outcome=outcome):
                out, _, _, claim, impl, _ = self._dispatch({"ready"}, outcome)
                self.assertEqual(out, outcome)
                claim.assert_not_called()
                impl.assert_not_called()

    def test_not_ready_without_an_ask_waits_and_never_claims(self):
        fake = Fake(self)
        fake.labels[(R, N)] = {"ready"}
        # Started one by one: a single `with` this long exceeds Python 3.11's nested-block limit.
        for stub in (
            patch("consumer.live_done_when.needs_live_retriage", return_value=True),
            patch("consumer.live_done_when.is_live_only", return_value=False),
            patch.object(poll, "current_issue_labels", return_value={"ready"}),
            patch.object(poll.budget, "triaged_ready", return_value=False),
            patch("consumer.closure_gaps.fetch_requeued_gaps", return_value=[]),
            patch("consumer.discard_pr.resolved_discards", return_value=[]),
            patch("consumer.triage.route_to_open_pr", return_value=None),
            patch("consumer.triage.checkout_pr", return_value="/w"),
            patch("consumer.triage.write_dispatch_status"),
            patch("consumer.triage.fetch_referenced_specs_section", return_value=""),
            patch("consumer.triage.find_bare_repo_mentions", return_value=[]),
            patch("consumer.triage.load_enabled_repos", return_value=[]),
            patch("consumer.triage.default_branch_ci_evidence", return_value=""),
            patch("consumer.triage.build_triage_brief", return_value="b"),
            patch("consumer.triage.epic_issue_labels", return_value={"ready"}),
            patch("consumer.triage.cleanup"),
            patch.object(poll, "log"),
        ):
            stub.start()
            self.addCleanup(stub.stop)
        with patch("consumer.triage.owner_input") as owner, \
             patch("consumer.triage.run_triage_check", return_value=("NOT_READY", "no ask")) as run, \
             patch.object(poll, "claim_ready_issue") as claim, \
             patch.object(poll, "implement_issue") as impl:
            owner.return_value.section.return_value = ""
            out = poll.dispatch_issue(R, N, "t", LIVE, "main", handoff=False)
        self.assertTrue(no_verdict.waited(out), out)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(fake.labels[(R, N)], {"waiting"})
        claim.assert_not_called()
        impl.assert_not_called()

    def test_ready_verdict_writes_no_label(self):
        from consumer import triage as t
        with patch("consumer.triage.route_to_open_pr", return_value=None), \
             patch("consumer.discard_pr.resolved_discards", return_value=[]), \
             patch("consumer.live_done_when.is_live_only", return_value=False), \
             patch("consumer.triage.checkout_pr", return_value="/w"), \
             patch("consumer.triage.write_dispatch_status"), \
             patch("consumer.triage.owner_input"), \
             patch("consumer.triage.fetch_referenced_specs_section", return_value=""), \
             patch("consumer.triage.find_bare_repo_mentions", return_value=[]), \
             patch("consumer.triage.build_triage_brief", return_value="b"), \
             patch("consumer.triage.run_triage_check", return_value=("READY", "READY")), \
             patch("consumer.triage.cleanup"), \
             patch("consumer.triage.apply_route") as route, \
             patch("consumer.routes.finish_route"):
            out = t.check_ready_for_triage(R, N, "t", "b", "main", keep_ready=True)
        self.assertTrue(out.startswith("READY"))
        route.assert_not_called()


class BlockedOnUnrecordedWaitTest(unittest.TestCase):
    """A pre-claim re-triage whose BLOCKED_ON wait cannot be written keeps it on the retry path: no question for the
    owner, and the issue is not claimed meanwhile."""

    def _triage(self, answer=None):
        retry.reset()
        self.addCleanup(retry.reset)
        fake = Fake(self)
        fake.labels[(R, N)] = {"ready"}
        fake.write_ok = False
        posted = []
        for stub in (
            patch("consumer.waiting.load_enabled_repos", return_value=[R]),
            patch("consumer.waiting.unacted_answer", return_value=answer),
            patch("consumer.waiting.is_met", return_value=False),
            patch("consumer.waiting._validate"),
            # Fake() replaces decide() with a recorder; the real one is what routes here.
            patch("consumer.triage.decide", REAL_DECIDE),
            patch("consumer.decision._propose", return_value=no_verdict.Settled(None, None)),
            patch("consumer.issue_state.current_issue_labels", side_effect=lambda r, n: fake.labels[(r, n)]),
            patch("consumer.open_pr_dependency._pr_held_live", return_value=False),
            patch("consumer.open_pr_dependency._run"),
            patch("consumer.open_pr_dependency.env_for", return_value={}),
            patch("consumer.live_done_when.is_live_only", return_value=False),
            patch("consumer.discard_pr.resolved_discards", return_value=[]),
            patch("consumer.triage.route_to_open_pr", return_value=None),
            patch("consumer.triage.checkout_pr", return_value="/w"),
            patch("consumer.triage.write_dispatch_status"),
            patch("consumer.triage.owner_input"),
            patch("consumer.triage.fetch_referenced_specs_section", return_value=""),
            patch("consumer.triage.find_bare_repo_mentions", return_value=[]),
            patch("consumer.triage.load_enabled_repos", return_value=[]),
            patch("consumer.triage.default_branch_ci_evidence", return_value=""),
            patch("consumer.triage.build_triage_brief", return_value="b"),
            patch("consumer.triage.epic_issue_labels", return_value={"ready"}),
            patch("consumer.triage.run_triage_check", return_value=("BLOCKED_ON", "### Blocked on: #8")),
            patch("consumer.triage.cleanup"),
            patch("consumer.triage.post_issue_comment", side_effect=lambda r, n, b: posted.append(b) or True),
        ):
            stub.start()
            self.addCleanup(stub.stop)
        from consumer import triage as t
        out = t.check_ready_for_triage(R, N, "t", "b", "main", keep_ready=True)
        return out, fake, posted

    def _assert_kept(self, out, fake, posted):
        self.assertTrue(out.startswith("BLOCKED_ON: #8"), out)
        self.assertNotIn("FAILED", out)
        self.assertEqual(fake.labels[(R, N)], {"ready"})
        self.assertTrue(retry.holds_wait(Item(R, N)))
        self.assertEqual(posted, [])
        from consumer import issue_state

        self.assertFalse(issue_state.claim_ready_issue(R, N))

    def test_a_ready_issue_keeps_its_wait_and_is_not_claimed(self):
        self._assert_kept(*self._triage())

    def test_an_unacted_owner_answer_keeps_the_wait_too(self):
        self._assert_kept(*self._triage(answer={"at": "2026-01-01T00:00:00Z"}))


class OpenPrUnrecordedWaitTest(unittest.TestCase):
    """The open-PR and missing-symbol routes, through poll.dispatch_issue with the fleet record write failing."""

    def _setup(self, pr_body):
        retry.reset()
        self.addCleanup(retry.reset)
        fake = Fake(self)
        fake.labels[(R, N)] = {"ready"}
        fake.write_ok = False
        posted = []
        prs = [{"number": 9, "headRefName": "feature", "body": pr_body, "labels": []}]

        def claim(r, n):
            if fake.labels[(r, n)] != {"ready"}:  # as claim_ready_issue() re-checks it
                return False
            fake.labels[(r, n)] = {"fleet-in-progress"}
            return True

        def git(args, env=None):
            if "grep" in args:
                return MagicMock(returncode=1, stdout="")
            return MagicMock(returncode=0, stdout="abc add foo\n")

        def labels(r, n):
            return fake.labels[(r, n)]
        for stub in (
            patch("consumer.waiting.load_enabled_repos", return_value=[R]),
            patch("consumer.waiting.unacted_answer", return_value=None),
            patch("consumer.waiting.is_met", return_value=False),
            patch("consumer.waiting._validate"),
            patch("consumer.triage.decide", REAL_DECIDE),
            patch("consumer.escalate.decide", REAL_DECIDE),
            patch("consumer.escalate._default_branch", return_value="main"),
            patch("consumer.decision._propose", return_value=no_verdict.Settled(None, None)),
            patch("consumer.issue_state.current_issue_labels", side_effect=labels),
            patch("consumer.open_pr_dependency.list_open_prs", return_value=prs),
            patch("consumer.open_pr_dependency._pr_held_live", return_value=False),
            patch("consumer.open_pr_dependency._run", side_effect=git),
            patch("consumer.open_pr_dependency.env_for", return_value={}),
            patch("consumer.closure_gaps.fetch_requeued_gaps", return_value=[]),
            patch("consumer.live_done_when.is_live_only", return_value=False),
            patch("consumer.discard_pr.resolved_discards", return_value=[]),
            patch("consumer.triage.checkout_pr", return_value="/w"),
            patch("consumer.triage.write_dispatch_status"),
            patch("consumer.triage.owner_input"),
            patch("consumer.triage.fetch_referenced_specs_section", return_value=""),
            patch("consumer.triage.find_bare_repo_mentions", return_value=[]),
            patch("consumer.triage.load_enabled_repos", return_value=[]),
            patch("consumer.triage.default_branch_ci_evidence", return_value=""),
            patch("consumer.triage.build_triage_brief", return_value="b"),
            patch("consumer.triage.epic_issue_labels", return_value={"ready"}),
            patch("consumer.triage.cleanup"),
            patch("consumer.triage.post_issue_comment", side_effect=lambda r, n, b: posted.append(b) or True),
            patch.object(poll, "current_issue_labels", side_effect=labels),
            patch.object(poll.budget, "triaged_ready", return_value=False),
            patch.object(poll, "claim_ready_issue", side_effect=claim),
            patch.object(poll, "is_live_only_body", return_value=False),
            patch.object(poll, "_loop_tripped", return_value=False),
            patch.object(poll, "_wake_spent_waits"),
            patch.object(poll, "log"),
        ):
            stub.start()
            self.addCleanup(stub.stop)
        return fake, posted

    def _two_passes(self, retriage, pr_body, agent=("READY", "READY")):
        fake, posted = self._setup(pr_body)
        with patch("consumer.live_done_when.needs_live_retriage", return_value=retriage), \
             patch("consumer.triage.run_triage_check", return_value=agent) as run:
            outs = [poll.dispatch_issue(R, N, "t", LIVE, "main", handoff=False) for _ in range(2)]
        self.assertNotIn("FAILED", outs[0])
        self.assertEqual(outs[1], "not claimed")
        self.assertTrue(retry.holds_wait(Item(R, N)))
        self.assertNotIn("needs-human", fake.labels[(R, N)])
        self.assertEqual(posted, [])
        return run

    def test_missing_symbol_route_keeps_its_wait(self):
        run = self._two_passes(True, "", ("BLOCKED_ON", "### Blocked on: #9\n### Missing symbol: foo"))
        self.assertEqual(run.call_count, 1)

    def test_missing_symbol_without_a_target_keeps_its_wait(self):
        run = self._two_passes(True, "", ("BLOCKED_ON", "### Missing symbol: foo"))
        self.assertEqual(run.call_count, 1)

    def test_open_pr_route_in_pre_claim_retriage_keeps_its_wait(self):
        run = self._two_passes(True, f"Closes #{N}")
        run.assert_not_called()

    def test_open_pr_route_in_the_implementer_keeps_its_wait(self):
        self._two_passes(False, f"Closes #{N}")


class RetriageBudgetTest(BudgetBase):
    def setUp(self):
        super().setUp()
        p = patch("consumer.closure_gaps.fetch_raw_comments", return_value=[])
        p.start()
        self.addCleanup(p.stop)

    def _dispatch_n(self, n, view, triage_side_effect):
        with patch("consumer.live_done_when.needs_live_retriage", return_value=True), \
             patch("consumer.live_done_when.is_live_only", return_value=False), \
             patch.object(poll, "current_issue_labels", side_effect=lambda r, n: self.labels), \
             patch("consumer.issue_state.current_issue_view", side_effect=view), \
             patch("consumer.triage.route_to_open_pr", return_value=None), \
             patch("consumer.triage.check_ready_for_triage", side_effect=triage_side_effect), \
             patch.object(poll, "log"):
            return [poll.dispatch_issue(R, N, "t", LIVE, "main", handoff=False) for _ in range(n)]

    def test_ready_issue_with_a_ready_record_is_not_retriaged_when_the_claim_fails(self):
        from consumer import budget
        calls = []
        budget.record_triaged_ready(R, N, LIVE)
        outs = self._dispatch_n(1, lambda r, n: None, lambda *a, **k: calls.append(1) or "READY: x")
        self.assertEqual(outs, ["not claimed"])
        self.assertEqual(calls, [])
        self.assertEqual(self.labels, {"ready"})

    def test_failed_claims_charge_nothing_and_the_issue_stays_ready(self):
        from consumer import budget
        calls = []

        def triage(*a, **k):
            from consumer import pool
            with pool.agent_slot():
                calls.append(1)
            budget.record_triaged_ready(R, N, LIVE)
            return "READY: x"

        mode = {"unreadable": True}
        view = lambda r, n: None if mode["unreadable"] else (False, {"ready"})  # noqa: E731
        outs = self._dispatch_n(1, view, triage)
        mode["unreadable"] = False
        with patch("consumer.issue_state.repo_at_capacity", return_value=True):
            outs += self._dispatch_n(2, view, triage)
        self.assertEqual(outs, ["not claimed"] * 3)
        self.assertEqual(len(calls), 1)  # triaged once, never again
        self.assertEqual(self.routed, [])
        self.assertEqual(self.labels, {"ready"})
        self.assertTrue(budget.allow(R, N, "implementer"))


if __name__ == "__main__":
    unittest.main()
