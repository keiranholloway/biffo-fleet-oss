"""One closer. When someone says an issue is done (triage LOOKS_DONE, implementer ALREADY_DONE) and the closer cannot
confirm it, the full closer handles it -- waits on what is missing, runs the live verifier, re-queues real gaps -- and
only an unobservable outcome reaches the owner. The closer also sees what CI found on the default branch.

Two issues went to needs-human as "LOOKS_DONE, the closer could not confirm".
The first asked the owner to confirm 9 pg tests the closer could not run; the default branch's RLS (real Postgres) check had
passed every one of them. 1542 asked the owner to deploy and run a brand-hq GET, which the deploy pipeline and the live
verifier already do.
"""
import json
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from consumer import run_item
from consumer import ci_evidence, closure, implement, poll, triage
from consumer.owner_comments import OwnerInput
from consumer.transition import Item
from consumer.test_no_verdict import Fake
from consumer import no_verdict

R = "owner/repo"
SHA = "e7e824e7" + "0" * 32
OLDER = "9e481b16" + "0" * 32


def _done(returncode=0, stdout=""):
    return MagicMock(returncode=returncode, stdout=stdout, stderr="")


class TriageLooksDoneUsesTheFullCloserTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.triage.epic_issue_labels", return_value=set())
        p.start()
        self.addCleanup(p.stop)

    def run_triage(self, closer_outcome):
        with patch("consumer.triage.route_to_open_pr", return_value=None), \
                patch("consumer.discard_pr.resolved_discards", return_value=()), \
                patch("consumer.triage.owner_input") as owner, \
                patch("consumer.triage.checkout_pr", return_value=Path("/w")), patch("consumer.triage.cleanup"), \
                patch("consumer.triage.run_triage_check", return_value=("LOOKS_DONE", "module 217 does this")), \
                patch("consumer.triage.check_issue_closure", return_value=closer_outcome) as closer, \
                patch("consumer.escalate.decide") as decide, \
                patch("consumer.transition._write_issue") as label, \
                patch("consumer.triage.post_issue_comment"):
            owner.return_value.section.return_value = ""
            out = triage.check_ready_for_triage(R, 1596, "t", "b", "dev")
        return out, closer, decide, label

    def test_a_closer_that_cannot_confirm_is_the_full_closer_and_triage_asks_nobody(self):
        for outcome in ("UNVERIFIED: dispatched verifier -- verified, evidence posted",
                        "UNVERIFIED: pending (1 item(s)), waiting on check(deploy_contains_commit)",
                        "NOT_CLOSE: 1 gap(s), re-queued as ready, left open"):
            with self.subTest(outcome):
                out, closer, decide, label = self.run_triage(outcome)
                closer.assert_called_once_with(R, 1596, "t", "b", "dev", extra_evidence="module 217 does this",
                                               trigger=run_item.LOOKS_DONE)
                decide.assert_not_called()  # the closer routes its own outcome; triage adds no decision
                label.assert_not_called()
                self.assertEqual(out, f"LOOKS_DONE: {outcome}")

    def test_a_confirmed_close_is_reported(self):
        out, _, _, _ = self.run_triage("CLOSE: closed, labelled closed-by-fleet")
        self.assertEqual(out, "LOOKS_DONE: CLOSE: closed, labelled closed-by-fleet")


class ImplementerAlreadyDoneUsesTheFullCloserTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.closure_gaps.fetch_raw_comments", return_value=[])
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.implement.owner_input", return_value=OwnerInput([], ''))
        p.start()
        self.addCleanup(p.stop)

    def run_implement(self, closer_outcome, labels_after):
        with patch("consumer.implement.route_to_open_pr", return_value=None), \
                patch("consumer.implement.checkout_new_branch", return_value=(Path("/w"), "fleet/issue-5")), \
                patch("consumer.implement.cleanup"), patch("consumer.implement.env_for", return_value={}), \
                patch("consumer.implement.run_implement", return_value=("ALREADY_DONE", "HEAD already has it")), \
                patch("consumer.implement.check_issue_closure", return_value=closer_outcome) as closer, \
                patch("consumer.transition._labels_of", return_value=labels_after), \
                patch("consumer.implement.apply_route") as route:
            out = implement.implement_issue(R, 5, "t", "b", "main")
        return out, closer, route

    def test_the_closer_is_given_the_implementers_evidence(self):
        _, closer, _ = self.run_implement("CLOSE: closed", set())
        closer.assert_called_once_with(R, 5, "t", "b", "main", extra_evidence="HEAD already has it",
                                               trigger=run_item.ALREADY_DONE)

    def test_a_closer_that_moved_the_issue_keeps_its_state(self):
        _, _, route = self.run_implement("UNVERIFIED: pending, waiting on check(deploy_contains_commit)", {"waiting"})
        route.assert_not_called()

    def test_an_issue_the_closer_left_claimed_is_released_to_ready(self):
        _, _, route = self.run_implement("NONE: left open", {"fleet-in-progress"})
        route.assert_called_once_with("implementer", "ALREADY_DONE", R, 5)


class NewIssueGoesToTriageTest(unittest.TestCase):
    """A newly opened issue: no closer runs first. One already done is closed through triage's LOOKS_DONE."""

    def patched(self, target, **kwargs):
        p = patch(target, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def test_an_already_done_issue_is_closed_through_looks_done(self):
        for target, value in (("consumer.poll._is_waiting", False), ("consumer.waiting.migrate_issue", False),
                              ("consumer.triage.route_to_open_pr", None), ("consumer.discard_pr.resolved_discards", ()),
                              ("consumer.triage.epic_issue_labels", set()), ("consumer.triage._existing_labels", set()),
                              ("consumer.triage.checkout_pr", Path("/w")), ("consumer.triage.cleanup", None),
                              ("consumer.triage.run_triage_check", ("LOOKS_DONE", "module 217 does this")),
                              ("consumer.triage.post_issue_comment", True), ("consumer.closure.checkout_pr", Path("/w")),
                              ("consumer.closure.cleanup", None), ("consumer.closure.write_dispatch_status", None),
                              ("consumer.closure.install_dependencies", ""), ("consumer.closure.env_for", {}),
                              ("consumer.closure.default_branch_ci_evidence", ""),
                              ("consumer.closure.live_instance_gate", None), ("consumer.closure.owner_blocks_close", None),
                              ("consumer.closure.unanswered_owner_scope", []),
                              ("consumer.closure.post_issue_comment", True), ("consumer.closure.apply_label", True)):
            self.patched(target, return_value=value)
        for target in ("consumer.triage.owner_input", "consumer.closure.owner_input"):
            self.patched(target).return_value.section.return_value = ""
        opened_closer = self.patched("consumer.poll.check_issue_closure")
        closer = self.patched("consumer.closure.run_closure_check", return_value=("CLOSE", "it is there"))
        route = self.patched("consumer.closure.apply_route", return_value=True)
        out = poll.dispatch_issue_triage(R, 9, "t", "b", "main", labels=[])
        opened_closer.assert_not_called()
        closer.assert_called_once()
        self.assertIn("module 217 does this", closer.call_args.args[1])  # triage's evidence is in the brief
        self.assertEqual(route.call_args.args[:2], ("closer", "CLOSE"))
        self.assertTrue(out.startswith("LOOKS_DONE: CLOSE:"), out)

    def test_the_old_cold_closer_is_gone(self):
        self.assertFalse(hasattr(closure, "check_if_secretly_done"))


class QuietModeTest(unittest.TestCase):
    """The quiet closer acts only on a clean CLOSE: no comment, no label, no decision otherwise."""

    def run_quiet(self, token, gate=None, owner_block=None):
        with patch("consumer.closure.checkout_pr", return_value=Path("/w")), patch("consumer.closure.cleanup"), \
                patch("consumer.closure.write_dispatch_status"), \
                patch("consumer.closure.install_dependencies", return_value=""), \
                patch("consumer.closure.env_for", return_value={}), \
                patch("consumer.closure.owner_input") as owner, \
                patch("consumer.closure.default_branch_ci_evidence", return_value=""), \
                patch("consumer.closure.run_closure_check", return_value=(token, "reasoning")), \
                patch("consumer.closure.live_instance_gate", return_value=gate), \
                patch("consumer.closure.owner_blocks_close", return_value=owner_block), \
                patch("consumer.closure.unanswered_owner_scope", return_value=[]), \
                patch("consumer.closure.post_issue_comment") as comment, \
                patch("consumer.escalate.decide") as decide, \
                patch("consumer.closure.apply_route") as route:
            owner.return_value.section.return_value = ""
            out = closure.check_issue_closure(R, 9, "t", "b", "main", quiet=True)
        return out, comment, decide, route

    def test_anything_but_close_is_untouched_and_silent(self):
        for token in ("NOT_CLOSE", "UNVERIFIED"):
            with self.subTest(token):
                out, comment, decide, route = self.run_quiet(token)
                self.assertTrue(out.endswith("left untouched"))
                comment.assert_not_called()
                decide.assert_not_called()
                route.assert_not_called()

    def test_no_verdict_is_retried_then_waits_silently(self):
        fake = Fake(self)
        out, comment, decide, route = self.run_quiet(None)
        self.assertTrue(no_verdict.waited(out), out)
        self.assertEqual(fake.labels[(R, 9)], {"waiting"})
        comment.assert_not_called()
        decide.assert_not_called()
        route.assert_not_called()

    def test_a_close_held_back_by_a_live_instance_or_the_owner_is_untouched(self):
        for kw in ({"gate": ["moved?"]}, {"owner_block": "not done"}):
            with self.subTest(kw):
                out, comment, _, route = self.run_quiet("CLOSE", **kw)
                self.assertTrue(out.endswith("left untouched"))
                comment.assert_not_called()
                route.assert_not_called()


class DefaultBranchCiEvidenceTest(unittest.TestCase):
    RUNS = [
        {"id": 11, "name": "RLS (real Postgres)", "status": "completed", "conclusion": "success",
         "app": {"slug": "github-actions"}},
        {"id": 12, "name": "Python (lint, types, test, security)", "status": "completed", "conclusion": "success",
         "app": {"slug": "github-actions"}},
        {"id": 13, "name": "Deploy", "status": "in_progress", "conclusion": None, "app": {"slug": "github-actions"}},
    ]
    LOG = "\n".join(
        [f"2031-10-09T08:44:01Z tests/test_provisioning_exclusion_lineage_pg.py::test_case_{i} PASSED" for i in range(7)]
        + ["2031-10-09T08:44:02Z tests/test_handler_grant_coverage_pg.py::test_known PASSED",
           "2031-10-09T08:44:02Z tests/test_handler_grant_coverage_pg.py::test_new FAILED"])

    def gh(self, calls):
        def run(args, **kw):
            calls.append(args)
            path = args[2]
            if "/commits?sha=dev" in path:
                return _done(stdout=json.dumps([{"sha": SHA}, {"sha": OLDER}]))
            if f"/commits/{SHA}/check-runs" in path:
                return _done(stdout=json.dumps({"check_runs": self.head_runs}))
            if f"/commits/{OLDER}/check-runs" in path:
                return _done(stdout=json.dumps({"check_runs": self.RUNS}))
            if path.endswith("/jobs/11/logs"):
                return _done(stdout=self.LOG)
            return _done(stdout="")
        return run

    def setUp(self):
        self.head_runs = self.RUNS

    def evidence(self, text):
        calls = []
        with patch("consumer.ci_evidence.run_bounded", side_effect=self.gh(calls)), \
                patch("consumer.ci_evidence.env_for", return_value={}):
            return ci_evidence.default_branch_ci_evidence(R, "dev", text), calls

    def test_checks_and_the_named_tests_results_are_given(self):
        out, _ = self.evidence("9 pg tests fail: test_provisioning_exclusion_lineage_pg, test_handler_grant_coverage_pg")
        self.assertIn("`dev` at `e7e824e7`", out)
        self.assertIn("- RLS (real Postgres): success", out)
        self.assertIn("- Deploy: in_progress", out)
        self.assertIn("- test_provisioning_exclusion_lineage_pg: 7 passed, 0 failed", out)
        self.assertIn("- test_handler_grant_coverage_pg: 1 passed, 1 failed", out)

    def test_while_the_heads_tests_run_the_newest_finished_commit_is_used_and_named(self):
        # A dev head's RLS checks still in progress.
        self.head_runs = [dict(r, status="in_progress", conclusion=None) if r["id"] == 11 else r for r in self.RUNS]
        out, _ = self.evidence("test_provisioning_exclusion_lineage_pg")
        self.assertIn("- RLS (real Postgres): in_progress", out)  # the head's own state, as it is
        self.assertIn("at `9e481b16` (1 commit(s) before the head", out)
        self.assertIn("have not finished", out)
        self.assertIn("- test_provisioning_exclusion_lineage_pg: 7 passed, 0 failed", out)

    def test_a_cancelled_head_run_is_not_a_result(self):
        self.head_runs = [dict(r, conclusion="cancelled") if r["id"] == 11 else r for r in self.RUNS]
        out, _ = self.evidence("test_provisioning_exclusion_lineage_pg")
        self.assertIn("at `9e481b16`", out)
        self.assertIn("- test_provisioning_exclusion_lineage_pg: 7 passed, 0 failed", out)

    def test_no_named_tests_reads_no_logs(self):
        out, calls = self.evidence("the Actions screen has no list")
        self.assertIn("- RLS (real Postgres): success", out)
        self.assertFalse([c for c in calls if c[2].endswith("/logs")])

    def test_an_unreadable_branch_gives_nothing(self):
        with patch("consumer.ci_evidence.run_bounded", return_value=_done(returncode=1)), \
                patch("consumer.ci_evidence.env_for", return_value={}):
            self.assertEqual(ci_evidence.default_branch_ci_evidence(R, "dev", "test_x"), "")

    def test_the_closer_brief_carries_it(self):
        with patch("consumer.closure.checkout_pr", return_value=Path("/w")), patch("consumer.closure.cleanup"), \
                patch("consumer.closure.write_dispatch_status"), \
                patch("consumer.closure.install_dependencies", return_value=""), \
                patch("consumer.closure.env_for", return_value={}), \
                patch("consumer.closure.owner_input") as owner, \
                patch("consumer.closure.default_branch_ci_evidence", return_value="\n\nCI-ON-DEV-SECTION") as ci, \
                patch("consumer.closure.run_closure_check", return_value=("NOT_CLOSE", "")) as run:
            owner.return_value.section.return_value = ""
            closure.check_issue_closure(R, 1596, "t", "b", "dev", quiet=True)
        ci.assert_called_once()
        self.assertIn("CI-ON-DEV-SECTION", run.call_args[0][1])


if __name__ == "__main__":
    unittest.main()
