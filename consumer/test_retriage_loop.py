import unittest
from unittest.mock import MagicMock, patch

from consumer import poll, transition as tr
from consumer.test_budget import BudgetBase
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

    def test_ready_issue_claims_in_same_call_and_writes_no_label(self):
        out, allow, triage, claim, impl, write = self._dispatch({"ready"})
        allow.assert_not_called()
        self.assertTrue(triage.call_args.kwargs["keep_ready"])
        claim.assert_called_once()
        impl.assert_called_once()
        write.assert_not_called()

    def test_ready_verdict_writes_no_label(self):
        from consumer import triage as t
        with patch("consumer.triage.route_to_open_pr", return_value=None), \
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


class RetriageBudgetTest(BudgetBase):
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
