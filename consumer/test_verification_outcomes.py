"""Verification outcomes: what the closer, the live verifier or the prosecutor could not verify.

The live verifier runs when it has the ability the closer lacks; otherwise the item goes to `needs-human` with the
failure, never as a decision (no decider proposal). An ability no fleet agent has (`### Missing capability`, a finite
vocabulary in consumer/abilities.py) is the cause when one is named. There is no retry.

Cases: terraform apply and CloudTrail asked of the owner, a
rendered dev page asked of the owner, another repo's half asked of the owner, and a wait
on `deploy.yml`, which does not exist: the deploy is `deploy-app.yml`, "Deploy Application").
"""
import json
import os
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

from consumer import run_item
from consumer._testing import no_decider, no_review_open_module
from consumer import abilities, closure, decide as D, escalate, poll, routes, verify, waiting
from consumer.owner_comments import OwnerInput
from consumer.routes import FAILURE, ROUTES
from consumer.test_needs_human import FailBase, R
from consumer.transition import Item

ROOT = Path(__file__).resolve().parent.parent
VERIFICATION_ROUTES = (("closer", "UNVERIFIED"), ("closer", "NOT_CLOSE"), ("verifier", "NONE"), ("prosecutor", "UNVERIFIED"))


def missing(line: str) -> str:
    return f"\n\n### Missing capability\n{line}\n"


def setUpModule():
    no_review_open_module()


class RouteTableTest(unittest.TestCase):
    def test_verification_outcomes_are_failure_routes_that_take_a_detected_fault(self):
        for key in VERIFICATION_ROUTES:
            self.assertEqual((ROUTES[key].state, ROUTES[key].human), ("needs-human", FAILURE), key)

    def test_the_decision_routes_are_owner_policy_choices_only(self):
        self.assertEqual({k for k, r in ROUTES.items() if r.human == "DECISION"}, {
            ("builder", "BOUNDS_EXTENSION_NEEDED"), ("rebaser", "BOUNDS_EXTENSION_NEEDED"),
            ("planner", "BOUNDS_EXTENSION_NEEDED"), ("planner", "PLAN"), ("planner", "NEEDS_DECISION"),
            ("triage", "NOT_READY")})

    def test_the_decision_paths_are_gone(self):
        self.assertFalse(hasattr(closure, "_not_close_decision"))
        self.assertFalse(hasattr(poll, "_verifier_none_decision"))
        self.assertFalse(hasattr(D, "decision_hold"))
        for module in ("closure", "verify", "poll", "decide"):
            text = (ROOT / "consumer" / f"{module}.py").read_text()
            self.assertNotIn("escalate import decide", text, module)
            self.assertNotIn("escalate_decide", text, module)


class AbilitiesTest(unittest.TestCase):
    def test_the_vocabulary_is_finite_and_names_what_todays_items_lacked(self):
        self.assertEqual(set(abilities.ABILITIES),
                         {"browser", "dev-write", "aws-read", "infra-apply", "cross-account-read"})
        self.assertEqual(abilities.ABILITIES["browser"].holders, {"verifier"})
        self.assertEqual(abilities.ABILITIES["dev-write"].holders, {"verifier"})
        self.assertEqual(abilities.ABILITIES["aws-read"].holders, {"verifier"})

    def test_the_last_section_is_parsed_into_ability_and_observation(self):
        m = abilities.parse_missing("x" + missing("old: y") + "more" + missing("`AWS-Read`: per-zone launches from CloudTrail")
                                    + "VERDICT: UNVERIFIED")
        self.assertEqual((m.name, m.observe), ("aws-read", "per-zone launches from CloudTrail"))
        self.assertIs(m.ability, abilities.ABILITIES["aws-read"])
        self.assertIsNone(abilities.parse_missing("no section"))
        self.assertIsNone(abilities.parse_missing(missing("no colon here")))
        self.assertIsNone(abilities.parse_missing("### Missing capability\n\nVERDICT: UNVERIFIED"))

    def test_a_gap_is_a_known_ability_no_agent_of_the_lane_holds(self):
        aws, browser, odd = (abilities.parse_missing(missing(x)) for x in ("infra-apply: a", "browser: b", "telepathy: c"))
        self.assertEqual(abilities.gap_ability(aws, ("closer", "verifier")).name, "infra-apply")
        self.assertIsNone(abilities.gap_ability(browser, ("closer", "verifier")))  # the verifier has one
        self.assertEqual(abilities.gap_ability(browser, ("prosecutor",)).name, "browser")
        self.assertIsNone(abilities.gap_ability(odd, ("closer",)))  # outside the vocabulary
        self.assertIsNone(abilities.gap_ability(None, ("closer",)))

    def test_one_identity_per_ability(self):
        ability = abilities.ABILITIES["infra-apply"]
        f1 = abilities.fault(ability, abilities.parse_missing(missing("infra-apply: the plan")), "closer", "a")
        f2 = abilities.fault(ability, abilities.parse_missing(missing("infra-apply: other")), "verifier", "b")
        self.assertEqual(escalate.gap_identity(f1), "missing ability: infra-apply")
        self.assertEqual(escalate.gap_identity(f1), escalate.gap_identity(f2))
        self.assertIn("the plan", f1.detail)

    def test_every_lane_is_told_the_section_and_the_vocabulary(self):
        from consumer import dispatch
        briefs = {
            "closer": closure.build_closure_brief("t", "b", Path("/tmp/none"), repo_full_name=R),
            "verifier": verify.build_verifier_brief("t", "b", ["item"], Path("/tmp/none")),
            "prosecutor": dispatch.build_brief("t", Path("/tmp/none"), repo_full_name=R),
        }
        for agent, brief in briefs.items():
            self.assertIn("### Missing capability", brief, agent)
            for name in abilities.ABILITIES:
                self.assertIn(f"`{name}`", brief, (agent, name))
            text = (ROOT / ".claude" / "agents" / f"{agent}.md").read_text()
            self.assertIn("### Missing capability", text, agent)
        self.assertIn("you have this", briefs["verifier"])
        self.assertIn("verifier has this", briefs["closer"])


class CloserBase(FailBase):
    """The closure pipeline around a scripted closer, with the fleet record, labels and comments in memory."""

    def setUp(self):
        super().setUp()
        self.posted: list = []
        self.background: list = []
        for target, value in (
            ("consumer.closure.env_for", {}), ("consumer.closure.install_dependencies", ""),
            ("consumer.closure.cleanup", None), ("consumer.closure.checkout_pr", Path("/tmp/w")),
            ("consumer.closure.owner_input", OwnerInput([], "")), ("consumer.closure.write_dispatch_status", None),
            ("consumer.closure.default_branch_ci_evidence", ""), ("consumer.closure.fetch_pending_items", []),
            ("consumer.closure.live_instance_gate", None), ("consumer.closure.owner_blocks_close", None), ("consumer.closure.unanswered_owner_scope", []),
            ("consumer.routes.finish_route", None),
            ("consumer.epic_state.current_issue_labels", set()),  # not an epic; unreadable labels now defer
        ):
            p = patch(target, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        for target, fn in (
            ("consumer.closure.post_issue_comment", lambda r, n, b: self.posted.append(b) or True),
            ("consumer.pool.submit_background", lambda fn, *a, **k: self.background.append((fn.__name__, a))),
            ("consumer.pool.get_dispatcher", lambda: object()),
        ):
            p = patch(target, side_effect=fn)
            p.start()
            self.addCleanup(p.stop)
        self.decide = patch("consumer.escalate.decide").start()
        self.addCleanup(patch.stopall)
        self.gap = patch("consumer.escalate.fail_on_fault", return_value=True).start()
        self.verifier = patch("consumer.verify.verify_live_issue", return_value="NONE: verifier produced no parseable record").start()

    def close(self, text, token=None, body="prose only", evidence=""):
        token = token or text.rsplit("VERDICT: ", 1)[-1].strip()
        with patch("consumer.closure.run_closure_check", return_value=(token, text)):
            return closure.check_issue_closure(R, 5, "t", body, "main", extra_evidence=evidence)

    def assert_no_decision(self):
        """The failure is not the decider's DECISION (escalate.decide never runs); fail() writes its one comment, a
        question with its fixed options (a failure no condition resolves is a DECISION, ADR-0020 §1)."""
        self.decide.assert_not_called()
        for _, body in self.comments:
            self.assertEqual(body.count("### Option:"), 2, body)
            self.assertIn("### Option: Redesign **Recommended**", body)
        self.assertEqual(self.posted, [])  # the one comment is fail()'s


@no_decider
class CloserUnverifiedTest(CloserBase):
    def setUp(self):
        super().setUp()
        for target, value in (("consumer.closure.fetch_pending_items", []), ("consumer.closure._covering_item", None)):
            p = patch(target, return_value=value)  # no closer Pending items; no open item covers a missing input
            p.start()
            self.addCleanup(p.stop)

    def test_no_missing_ability_is_needs_human_at_once_with_no_retry(self):
        text = "Could not tell whether the panel renders.\nVERDICT: UNVERIFIED"
        first = self.close(text)
        self.assertEqual(self.states(Item(R, 5)), ["needs-human"])
        self.assertEqual(self.background, [])
        self.assertIn("needs-human", first)
        self.close(text)
        self.assertEqual(self.states(Item(R, 5)), ["needs-human", "needs-human"])
        self.assertEqual(len(self.comments), 1)
        self.assertIn("Could not tell whether the panel renders", self.comments[0][1])
        self.gap.assert_not_called()
        self.assert_no_decision()

    def test_the_cause_is_stable_across_runs_so_the_second_run_is_silent(self):
        self.close("First wording of the same limit.\nVERDICT: UNVERIFIED")
        self.close("Second, different wording.\nVERDICT: UNVERIFIED")
        self.assertEqual(len(self.comments), 1)

    def test_an_ability_no_agent_has_is_the_cause(self):
        # The per-zone launch count is in CloudTrail.
        out = self.close("Zone spread unmeasured." + missing("infra-apply: RunInstances per zone over 24h") + "VERDICT: UNVERIFIED")
        self.gap.assert_called_once()
        item, agent, outcome, fault = self.gap.call_args.args
        self.assertEqual((item, agent, outcome), (Item(R, 5), "closer", "UNVERIFIED"))
        self.assertEqual((fault.kind, fault.key), (escalate.FAULT_MISSING_ABILITY, "infra-apply"))
        self.assertIn("RunInstances per zone", fault.detail)
        self.assertIn("infra-apply", out)
        self.assert_no_decision()

    def test_an_ability_the_verifier_has_sends_the_item_to_the_verifier(self):
        # The closer cannot render a dev page; the verifier has a browser.
        self.verifier.return_value = "VERIFY: verified, evidence posted; closer: CLOSE: closed"
        out = self.close("Need a rendered page." + missing("browser: column left edges on the onboarding dashboard")
                         + "VERDICT: UNVERIFIED")
        self.verifier.assert_called_once()
        self.assertEqual(self.verifier.call_args.kwargs["fallback_items"], ["column left edges on the onboarding dashboard"])
        self.assertIn("dispatched verifier", out)
        self.gap.assert_not_called()
        self.assertEqual(self.writes, [])
        self.assert_no_decision()

    def test_when_the_verifier_cannot_either_it_is_needs_human(self):
        out = self.close("Need a rendered page." + missing("browser: the dashboard") + "VERDICT: UNVERIFIED")
        self.verifier.assert_called_once()
        self.gap.assert_not_called()
        self.assertEqual(self.states(Item(R, 5)), ["needs-human"])
        self.assertIn("needs-human", out)

    def test_the_verifiers_own_missing_ability_is_the_cause(self):
        def run(*a, result=None, **k):
            result["full_text"] = "no record" + missing("infra-apply: the launch template after apply")
            return "NONE: verifier produced no parseable record"
        self.verifier.side_effect = run
        self.close("Live items not observed.\nVERDICT: UNVERIFIED", body="## Done when\n- [ ] A live E2E run passes on dev\n")
        self.verifier.assert_called_once()
        self.assertEqual(self.gap.call_args.args[3].key, "infra-apply")

    def test_a_missing_ability_carried_with_the_verifiers_record_is_the_cause(self):
        from consumer.live_done_when import RECORD_MARKER
        evidence = f"{RECORD_MARKER}\n- [unverifiable] spread\n\nThe verifier's missing capability:" + missing("infra-apply: launches")
        self.close("Not observable.\nVERDICT: UNVERIFIED", evidence=evidence)
        self.verifier.assert_not_called()  # it already ran: its record is the evidence
        self.assertEqual(self.gap.call_args.args[3].key, "infra-apply")

    def test_an_ability_outside_the_vocabulary_is_named(self):
        self.close("x" + missing("telepathy: the owner's intent") + "VERDICT: UNVERIFIED")
        self.gap.assert_not_called()
        self.assertEqual(self.states(Item(R, 5)), ["needs-human"])
        self.assertIn("telepathy", self.rec.failure(Item(R, 5))["cause"])

    def test_pending_on_nothing_observable_is_a_timed_recheck_not_needs_human(self):
        # Supersedes an earlier behaviour: see test_closer_waits_on_what_changes.py.
        text = "### Pending\n- deploy -- waits on: the next deploy\nVERDICT: UNVERIFIED"
        with patch("consumer.waiting.wait_on") as wait, patch("consumer.waiting.wait_until", return_value=True) as timed:
            out = self.close(text)
        wait.assert_not_called()
        timed.assert_called_once()
        self.assertEqual(self.states(Item(R, 5)), [])
        self.assertNotIn("needs-human", out)


@no_decider
class CloserNotCloseTest(CloserBase):
    BLOCK = ("\n\n### Out-of-scope blocker\nService: title audit cards\nRepo: example-org/example-service\n"
             "Evidence: FieldAuditRunner reads templateNames\nProposed fix: render audit.template_name\n")

    def test_remaining_work_in_another_enabled_repo_is_filed_there_and_the_issue_waits_on_it(self):
        # Owner: "file an issue". A real defect whose fix belongs in another repo the fleet runs is filed
        # there, and this issue waits on it with the closer as its next step.
        with patch("consumer.repos.load_enabled_repos", return_value={R, "example-org/example-service"}), \
                patch("consumer.cross_repo.file_elsewhere", return_value=(["example-org/example-service#900"], [])) as filed, \
                patch("consumer.waiting.wait_on", return_value=True) as wait:
            out = self.close("Platform half done; the service half is not." + self.BLOCK + "VERDICT: NOT_CLOSE")
        (repo, title, _body), = filed.call_args.args[2]
        self.assertEqual((repo, title), ("example-org/example-service", "Service: title audit cards"))
        self.assertEqual(wait.call_args.args[:3], (Item(R, 5), ["example-org/example-service#900"], waiting.CLOSER_PENDING_REASON))
        self.gap.assert_not_called()
        self.assertNotIn("needs-human", self.states(Item(R, 5)))
        self.assert_no_decision()

    def test_remaining_work_in_a_repo_the_fleet_does_not_run_is_needs_human_naming_it(self):
        with patch("consumer.repos.load_enabled_repos", return_value={R}), \
                patch("consumer.cross_repo.file_cross_repo_issue") as filed:
            self.close("Platform half done; the service half is not." + self.BLOCK + "VERDICT: NOT_CLOSE")
        filed.assert_not_called()
        self.gap.assert_not_called()
        self.assertEqual(self.states(Item(R, 5)), ["needs-human"])
        self.assertIn("example-org/example-service", self.rec.failure(Item(R, 5))["detail"])
        self.assert_no_decision()

    def test_the_closers_reason_reruns_the_closer_when_the_blocker_closes(self):
        rec = {"targets": [("example-org/example-service", 799)], "reason": waiting.CLOSER_PENDING_REASON}
        with patch("consumer.waiting.current_issue_view", return_value=(False, {"waiting"})), \
                patch("consumer.waiting.find_record", return_value=(1, rec)), \
                patch("consumer.waiting.is_met", return_value=True), patch("consumer.waiting._clear"), \
                patch("consumer.waiting.transition", return_value=True), \
                patch("consumer.closure.recheck_closure", return_value="CLOSE: closed") as rerun:
            waiting.recheck(Item(R, 5))
        rerun.assert_called_once_with(R, 5, trigger=run_item.MET_WAIT)

    def test_a_missing_ability_is_the_cause(self):
        self.close("Not applied." + missing("infra-apply: the fleet request across 3 subnets") + "VERDICT: NOT_CLOSE")
        self.assertEqual(self.gap.call_args.args[1:3], ("closer", "NOT_CLOSE"))
        self.assertEqual(self.gap.call_args.args[3].key, "infra-apply")
        self.assert_no_decision()

    def test_otherwise_it_is_needs_human(self):
        self.close("The second half is missing.\nVERDICT: NOT_CLOSE")
        self.assertEqual(self.states(Item(R, 5)), ["needs-human"])
        self.verifier.assert_not_called()  # a NOT_CLOSE is a confirmed gap, not something to observe
        self.gap.assert_not_called()
        self.assert_no_decision()

    def test_a_live_only_issues_remaining_gaps_go_to_the_implementer(self):
        # Owner: a gap found on the live system is implementer work, not a
        # needs-human park. A provisioning-only gap comes back from the implementer as COULD_NOT_COMPLETE.
        text = "### Gaps\n- Live click-through -- the panel never renders on dev\nVERDICT: NOT_CLOSE"
        with patch("consumer.closure.apply_route", wraps=routes.apply_route) as route:
            self.close(text, body="## Done when\n- [ ] A live E2E run passes on dev\n")
        self.assertEqual(route.call_args.args[:2], ("closer", "GAPS"))
        self.assertEqual(self.states(Item(R, 5)), ["ready"])
        self.decide.assert_not_called()
        self.assertEqual(len(self.posted), 1)  # the gap list the implementer is briefed with
        self.assertIn("re-queued as work (`ready`)", self.posted[0])


@no_decider
class VerifierNoneTest(FailBase):
    def setUp(self):
        super().setUp()
        p = patch("consumer.closure_gaps.fetch_raw_comments", return_value=[])
        p.start()
        self.addCleanup(p.stop)
        for target in ("consumer.routes.finish_route", "consumer.pool.submit_background"):
            p = patch(target)
            p.start()
            self.addCleanup(p.stop)
        self.decide = patch("consumer.escalate.decide").start()
        self.gap = patch("consumer.escalate.fail_on_fault", return_value=True).start()
        self.addCleanup(patch.stopall)

    def test_a_named_missing_ability_is_the_cause(self):
        out = verify.route_none(R, 5, "NONE: verifier produced no parseable record",
                                {"full_text": "stopped" + missing("cross-account-read: the exampleco account's pool")})
        self.assertEqual(self.gap.call_args.args[:3], (Item(R, 5), "verifier", "NONE"))
        self.assertEqual(self.gap.call_args.args[3].key, "cross-account-read")
        self.assertIn("cross-account-read", out)
        self.decide.assert_not_called()

    def test_otherwise_it_is_needs_human(self):
        verify.route_none(R, 5, "NONE: verifier produced no parseable record", {"full_text": "it crashed"})
        self.assertEqual(self.states(Item(R, 5)), ["needs-human"])
        self.assertIn("it crashed", self.comments[0][1])
        self.gap.assert_not_called()
        self.decide.assert_not_called()

    def test_the_live_only_dispatch_routes_it_and_never_asks(self):
        def run(*a, result=None, **k):
            result["full_text"] = "verifier text"
            return "NONE: verifier produced no parseable record"
        with patch("consumer.live_done_when.is_live_only", return_value=True), \
                patch("consumer.verify.verify_live_issue", side_effect=run), \
                patch("consumer.verify.route_none", return_value="needs-human") as route, \
                patch("consumer.poll.implement_issue") as implementer:
            out = poll.dispatch_issue(R, 5, "t", "b", "main")
        route.assert_called_once_with(R, 5, "NONE: verifier produced no parseable record", {"full_text": "verifier text"}, "t")
        self.assertIn("needs-human", out)
        implementer.assert_not_called()
        self.decide.assert_not_called()


@no_decider
class ProsecutorUnverifiedTest(FailBase):
    LOW = "Could not run the pg lane.\n\n### Confidence\nLOW\nno Postgres here\n"

    def setUp(self):
        super().setUp()
        for target, value in (("consumer.decide.pr_diff", ""), ("consumer.decide.post_comment", None)):
            p = patch(target, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        self.decide = patch("consumer.escalate.decide").start()
        self.gap = patch("consumer.escalate.fail_on_fault", return_value=True).start()
        self.merge = patch("consumer.decide.merge").start()
        self.addCleanup(patch.stopall)

    def test_below_high_confidence_it_is_needs_human_with_no_retry(self):
        pr = Item(R, 7, "pr")
        with patch("consumer.poll.redispatch_pr") as redispatch:
            d1 = D.decide(R, 7, "UNVERIFIED", "abc", "LOW", prosecutor_text=self.LOW)
        redispatch.assert_not_called()
        self.assertEqual(self.states(pr), ["needs-human"])
        self.assertEqual(d1.action, D.ACTION_NEEDS_HUMAN)
        self.assertIn("confidence LOW", self.rec.failure(pr)["cause"])
        self.assertIn("Could not run the pg lane", self.comments[0][1])
        self.decide.assert_not_called()
        self.gap.assert_not_called()
        self.merge.assert_not_called()

    def test_a_named_missing_ability_is_in_the_cause(self):
        d = D.decide(R, 7, "UNVERIFIED", "abc", prosecutor_text=self.LOW + missing("infra-apply: the IAM policy in effect"))
        self.assertIn("infra-apply", self.rec.failure(Item(R, 7, "pr"))["cause"])
        self.assertEqual(d.action, D.ACTION_NEEDS_HUMAN)
        self.decide.assert_not_called()
        self.merge.assert_not_called()

    def test_high_confidence_on_a_pr_with_no_linked_issue_is_needs_human(self):
        # Nothing would check after the merge what the prosecutor could not: never merged on confidence.
        d = D.decide(R, 7, "UNVERIFIED", "abc", "HIGH", pr_body="no issue here", prosecutor_text=self.LOW)
        self.assertEqual(d.action, D.ACTION_NEEDS_HUMAN)
        self.assertEqual(self.states(Item(R, 7, "pr")), ["needs-human"])
        self.merge.assert_not_called()

    def test_high_confidence_still_merges(self):
        with patch("consumer.decide.current_head_sha", return_value="abc"), \
                patch("consumer.decide.open_high_severity_codeql_alerts", return_value=[]), \
                patch("consumer.decide.squash_body_with_trailers", return_value=None), \
                patch("consumer.decide._merged", return_value=D.Decision(merged=True, action=None, reason="merged")):
            self.merge.return_value = True
            self.assertTrue(D.decide(R, 7, "UNVERIFIED", "abc", "HIGH", pr_body="Refs #5").merged)

    def test_the_poller_hands_decide_the_prosecutors_text(self):
        with patch("consumer.poll._live_head", return_value="abc"), \
                patch("consumer.poll.pr_diff_fingerprint", return_value="f"), patch("consumer.poll.save_verdict"), \
                patch("consumer.poll.prosecute_pr", side_effect=lambda *a, result, **k: result.update(full_text=self.LOW) or "UNVERIFIED"), \
                patch("consumer.poll.decide", return_value=D.Decision(merged=False, action=D.ACTION_NEEDS_HUMAN, reason="x")) as dec:
            poll.dispatch_pr(R, 7, "abc", "fleet/issue-5", "t", "b", "main", context="test", force_prosecute=True)
        self.assertEqual(dec.call_args.kwargs["prosecutor_text"], self.LOW)


class ProsecutorCiEvidenceTest(unittest.TestCase):
    SHA = "a1b2c3d4" + "0" * 32

    def test_the_brief_carries_the_pr_heads_ci(self):
        from consumer import dispatch
        with patch("consumer.dispatch.checkout_pr", return_value=Path("/tmp/w")), patch("consumer.dispatch.cleanup"), \
                patch("consumer.dispatch.write_dispatch_status"), patch("consumer.dispatch.install_dependencies", return_value=""), \
                patch("consumer.dispatch.env_for", return_value={}), \
                patch("consumer.dispatch.fetch_claim_text", return_value="test_grant_pg fails"), \
                patch("consumer.dispatch.pr_owner_input_section", return_value=""), \
                patch("consumer.ci_evidence.pr_head_ci_evidence", return_value="\n\nPR-HEAD-CI") as ci, \
                patch("consumer.dispatch.run_prosecution", return_value=("SURVIVES", "ok")) as run, \
                patch("consumer.dispatch.post_comment"), patch("consumer.dispatch.dispatch_prosecutor_defects"), \
                patch("consumer.dispatch.dispatch_prosecutor_remaining_scope"):
            dispatch.prosecute_pr(R, 7, self.SHA, "t", "Refs #5")
        ci.assert_called_once_with(R, self.SHA, "test_grant_pg fails")
        brief = run.call_args.args[1]
        self.assertIn("PR-HEAD-CI", brief)

    def test_the_heads_own_runs_are_read_not_the_branches_history(self):
        from consumer import ci_evidence
        calls = []
        runs = [{"id": 3, "name": "RLS (real Postgres)", "status": "completed", "conclusion": "success",
                 "app": {"slug": "github-actions"}}]

        def gh(args, env=None, timeout=None):
            calls.append(args[2])
            if args[2].endswith(f"commits/{self.SHA}/check-runs?per_page=100"):
                return MagicMock(returncode=0, stdout=json.dumps({"check_runs": runs}))
            if args[2].endswith("jobs/3/logs"):
                return MagicMock(returncode=0, stdout="test_x.py::test_grant_pg PASSED\n")
            return MagicMock(returncode=1, stdout="")
        with patch("consumer.ci_evidence.run_bounded", side_effect=gh), patch("consumer.ci_evidence.env_for", return_value={}):
            out = ci_evidence.pr_head_ci_evidence(R, self.SHA, "test_grant_pg")
        self.assertIn("this PR's head", out)
        self.assertIn("`a1b2c3d4`", out)
        self.assertIn("- RLS (real Postgres): success", out)
        self.assertIn("- test_grant_pg: 1 passed, 0 failed", out)
        self.assertFalse([c for c in calls if "/commits?" in c])  # no look-back over the branch


@no_decider
class WorkflowNameTest(CloserBase):
    """`workflow_succeeded(<repo>, deploy.yml, <sha>)`; the repo's
    deploy is `deploy-app.yml`, named "Deploy Application"."""
    P = "example-org/example-platform"
    SHA = "fc011776f7c50290f00c3aac458917e3d08617e8"
    WORKFLOWS = [("ci.yml", "CI"), ("deploy-app.yml", "Deploy Application"), ("deploy-global.yml", "Deploy Global Infrastructure"),
                 ("deploy-infra-plan.yml", "Deploy Infrastructure Plan"), ("deploy-infra.yml", "Deploy Infrastructure"),
                 ("post-deploy-smoke.instance.yml", "Post-deploy smoke (dev)"), ("rls-tests.yml", "RLS Tests")]

    def resolve(self, named, text="", ran=("ci.yml", "deploy-app.yml", "post-deploy-smoke.instance.yml", "rls-tests.yml")):
        with patch("consumer.checks.workflow_lookup",
                   side_effect=lambda r, w: ("ok", w) if w in dict(self.WORKFLOWS) else ("missing", w)), \
                patch("consumer.checks.list_workflows", return_value=self.WORKFLOWS), \
                patch("consumer.checks.workflows_run_at", return_value=set(ran) if ran is not None else None):
            return closure.correct_workflow_name(("workflow_succeeded", (self.P, named, self.SHA)), text)

    def test_a_missing_file_is_matched_by_name_and_the_run_at_the_sha(self):
        self.assertEqual(self.resolve("deploy.yml", "the Deploy Application run is queued")[1][1], "deploy-app.yml")

    def test_the_closers_text_settles_what_the_runs_leave_open(self):
        self.assertEqual(self.resolve("deploy.yml", "Deploy Application is queued", ran=None)[1][1], "deploy-app.yml")

    def test_an_existing_file_or_no_single_match_is_left_as_it_is(self):
        self.assertEqual(self.resolve("ci.yml")[1][1], "ci.yml")
        self.assertEqual(self.resolve("deploy.yml", "a deploy", ran=None)[1][1], "deploy.yml")
        self.assertEqual(self.resolve("nightly.yml")[1][1], "nightly.yml")

    def test_the_closers_brief_lists_the_repos_workflows_with_their_names(self):
        with tempfile.TemporaryDirectory() as d:
            wf = Path(d) / ".github" / "workflows"
            wf.mkdir(parents=True)
            (wf / "deploy-app.yml").write_text("name: Deploy Application\non: push\n")
            (wf / "ci.yml").write_text("name: 'CI'\n")
            brief = closure.build_closure_brief("t", "b", Path(d), repo_full_name=self.P)
        self.assertIn("- `deploy-app.yml`: Deploy Application", brief)
        self.assertIn("- `ci.yml`: CI", brief)

    def test_the_resolved_name_is_what_the_wait_records(self):
        text = (f"Deploy Application is queued.\n### Pending\n- Regional HQ gets 200 -- waits on: "
                f"workflow_succeeded({self.P}, deploy.yml, {self.SHA})\nVERDICT: UNVERIFIED")
        with patch("consumer.closure._full_sha", return_value=self.SHA), \
                patch("consumer.closure.correct_workflow_name", wraps=closure.correct_workflow_name), \
                patch("consumer.checks.workflow_lookup", side_effect=lambda r, w: ("ok", w) if w in dict(self.WORKFLOWS) else ("missing", w)), \
                patch("consumer.checks.list_workflows", return_value=self.WORKFLOWS), \
                patch("consumer.checks.workflows_run_at", return_value=None), \
                patch("consumer.waiting.wait_on", return_value=True) as wait:
            self.close(text)
        self.assertEqual(wait.call_args.kwargs["checks"], [("workflow_succeeded", (self.P, "deploy-app.yml", self.SHA))])

    def test_a_wait_refused_after_its_hand_back_is_needs_human_never_decides(self):
        text = f"### Pending\n- x -- waits on: workflow_succeeded({R}, nightly.yml, {self.SHA})\nVERDICT: UNVERIFIED"

        def wait(item, targets, reason, checks=None, on_refusal=None):
            on_refusal(f"`nightly.yml` is not a workflow of {R}")
            return False
        with patch("consumer.waiting.wait_on", side_effect=wait) as w, \
                patch("consumer.closure.run_closure_check", return_value=("UNVERIFIED", text)) as run:
            out = closure.check_issue_closure(R, 5, "t", "b", "main")
        self.assertEqual(run.call_count, 2)  # the hand-back
        self.assertEqual(w.call_count, 2)
        fault = self.gap.call_args.args[3]  # the fleet's own failure: needs-human with no options
        self.assertEqual((fault.kind, self.gap.call_args.args[0]), (escalate.FAULT_FLEET_STEP, Item(R, 5)))
        self.assertIn("nightly.yml", fault.key)
        self.assertIn("needs-human", out)
        self.decide.assert_not_called()


class DevWriteTest(unittest.TestCase):
    """Owner-approved: the live verifier may write on dev as a test persona, and nowhere else."""
    seen: list = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _any(self):
            n = int(self.headers.get("Content-Length") or 0)
            DevWriteTest.seen.append((self.command, self.path, self.headers.get("Authorization"),
                                      self.rfile.read(n).decode() if n else ""))
            body = json.dumps({"apiUrl": f"http://127.0.0.1:{self.server.server_port}/api"} if self.command == "GET" else {"ok": True}).encode()
            self.send_response(200 if self.command == "GET" else 201)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = do_PATCH = do_DELETE = _any

    def run_write(self, *args):
        srv = HTTPServer(("127.0.0.1", 0), self.H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        env = {k: v for k, v in os.environ.items() if not k.startswith(("BIFFO_DEV_", "LIVE_SIGNIN_"))}
        env["LIVE_SIGNIN_BASE_URL"] = f"http://127.0.0.1:{srv.server_port}"
        DevWriteTest.seen = []
        with tempfile.NamedTemporaryFile("w", suffix=".jwt", delete=False) as tok:
            tok.write("tok.en.VALUE")
        self.addCleanup(os.unlink, tok.name)
        try:
            return subprocess.run([str(ROOT / "consumer/extensions/biffo/bin/live-write.sh"), tok.name, *args],
                                  env=env, capture_output=True, text=True, timeout=30)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_a_write_to_the_dev_api_is_sent_as_the_persona(self):
        r = self.run_write("POST", "/v1/actions", '{"title": "e2e"}')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("201 POST", r.stdout)
        self.assertIn(("POST", "/api/v1/actions", "Bearer tok.en.VALUE", '{"title": "e2e"}'), DevWriteTest.seen)
        self.assertNotIn("tok.en.VALUE", r.stdout + r.stderr)

    def test_anywhere_else_is_refused_before_anything_is_sent(self):
        for args in (("POST", "https://staging.example.com/api/v1/x"), ("DELETE", "http://127.0.0.1:1/api/v1/x"),
                     ("GET", "/v1/actions")):
            with self.subTest(args=args):
                r = self.run_write(*args)
                self.assertNotEqual(r.returncode, 0)
                self.assertFalse([s for s in DevWriteTest.seen if s[0] != "GET"])

    def test_the_verifier_may_run_it_and_its_other_writes_stay_denied(self):
        s = json.loads((ROOT / ".claude/settings/verifier.settings.json").read_text())["permissions"]
        self.assertIn("Bash(consumer/extensions/biffo/bin/live-write.sh:*)", s["allow"])
        for pat in ("curl * -X POST*", "curl * -d *", "curl * --data*", "gh api -X POST*", "gh issue comment:*", "git push:*"):
            self.assertIn(f"Bash({pat})", s["deny"])
        text = (ROOT / ".claude/agents/verifier.md").read_text()
        self.assertIn("consumer/extensions/biffo/bin/live-write.sh", text)
        self.assertIn("observe only", text)


if __name__ == "__main__":
    unittest.main()


@no_decider
class SignatureIsPerItemTest(CloserBase):
    """A failure's cause is its identity. A fixed sentence per route ("the closer could not verify the outcome") would
    read the same on unrelated items and say nothing about any of them (a "budget SPENT" cause once grouped items with nothing in
    common). The cause names the item by its title: stable across runs of one item, different between items."""

    def setUp(self):
        super().setUp()
        self.redispatched = []
        p = patch("consumer.poll.redispatch_pr", side_effect=lambda r, n, *a, **k: self.redispatched.append((r, n)))
        p.start()
        self.addCleanup(p.stop)
        for target, value in (("consumer.decide.pr_diff", ""), ("consumer.decide.post_comment", None)):
            p = patch(target, return_value=value)
            p.start()
            self.addCleanup(p.stop)

    def _close(self, number, title, text):
        token = text.rsplit("VERDICT: ", 1)[-1].strip()
        with patch("consumer.closure.run_closure_check", return_value=(token, text)):
            closure.check_issue_closure(R, number, title, "prose only", "main")

    def test_two_issues_the_closer_cannot_verify_fail_under_different_causes(self):
        self._close(5, "Cadences panel shows Pause", "Could not tell.\nVERDICT: UNVERIFIED")
        self._close(6, "Spot runners spread over zones", "Could not tell.\nVERDICT: UNVERIFIED")
        five, six = self.rec.failure(Item(R, 5))["cause"], self.rec.failure(Item(R, 6))["cause"]
        self.assertNotEqual(five, six)
        self.assertIn("Cadences panel shows Pause", five)
        posted = len(self.comments)
        self._close(5, "Cadences panel shows Pause", "Other words this time.\nVERDICT: UNVERIFIED")
        self.assertEqual(len(self.comments), posted)  # still stable across one item's runs: silent

    def test_two_issues_the_closer_finds_not_done_fail_under_different_causes(self):
        self._close(5, "Shared-sync report is clean", "Not done.\nVERDICT: NOT_CLOSE")
        self._close(6, "Sales returns list each unit once", "Not done.\nVERDICT: NOT_CLOSE")
        self.assertNotEqual(self.rec.failure(Item(R, 5))["cause"], self.rec.failure(Item(R, 6))["cause"])

    def test_two_issues_the_verifier_cannot_verify_fail_under_different_causes(self):
        verify.route_none(R, 5, "NONE: verifier produced no parseable record", {"full_text": "x"},
                          issue_title="Cadences panel shows Pause")
        verify.route_none(R, 6, "NONE: verifier produced no parseable record", {"full_text": "x"},
                          issue_title="Spot runners spread over zones")
        five, six = self.rec.failure(Item(R, 5))["cause"], self.rec.failure(Item(R, 6))["cause"]
        self.assertNotEqual(five, six)
        self.assertIn("Spot runners spread over zones", six)

    def test_two_prs_the_prosecutor_cannot_verify_fail_under_different_causes(self):
        low = "Could not run it.\n\n### Confidence\nLOW\nno Postgres\n"
        with patch("consumer.decide.merge"):
            D.decide(R, 7, "UNVERIFIED", "abc", "LOW", pr_title="Onboarding resolves escalations",
                     prosecutor_text=low)
            D.decide(R, 8, "UNVERIFIED", "abc", "LOW", pr_title="Assignee display name",
                     prosecutor_text=low)
        seven, eight = self.rec.failure(Item(R, 7, "pr"))["cause"], self.rec.failure(Item(R, 8, "pr"))["cause"]
        self.assertNotEqual(seven, eight)
        self.assertIn("Onboarding resolves escalations", seven)
