"""A step the fleet could not take goes to `needs-human` (escalate.fail): there is no `stalled` state and no retry.

An unexpected failure stops and is shown, and a person clears it. The failure is posted once
with what failed; the same failure again re-labels silently. The fleet files no issue for it.
"""
import json
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from consumer._testing import no_decider, no_review_open_module, pr_names_no_issue
from consumer import build, closure_gaps, decide as D, escalate, implement, merge_order, poll, rebase, waiting
from consumer.extensions.biffo import template_routing
from consumer.issue_state import ALL_ISSUE_STATE_LABELS
from consumer.routes import DECISION, FAILURE, ROUTES, route_for
from consumer.transition import Item

R = "o/r"
BOT = "biffo-fleet[bot]"


def setUpModule():
    no_review_open_module()


class Record:
    """One item's fleet record, held in memory behind waiting.find_record/update_record."""

    def __init__(self):
        self.recs: dict = {}

    def find(self, item):
        rec = self.recs.get((item.repo, item.number))
        return (1, dict(rec)) if rec else (None, None)

    def update(self, item, **changes):
        self.recs.setdefault((item.repo, item.number), {}).update(changes)
        return True

    def failure(self, item):
        return (self.recs.get((item.repo, item.number)) or {}).get("failure") or {}


class FailBase(unittest.TestCase):
    def setUp(self):
        self.rec = Record()
        self.labels: dict = {}
        self.writes: list = []
        self.comments: list = []
        for target, fn in (
            ("consumer.waiting.find_record", self.rec.find),
            ("consumer.waiting.update_record", self.rec.update),
            ("consumer.transition.transition", self.write),
            ("consumer.escalate._post", lambda item, body: self.comments.append((item, body)) or True),
        ):
            p = patch(target, side_effect=fn)
            p.start()
            self.addCleanup(p.stop)

    def write(self, item, state):
        self.writes.append((item, state))
        self.labels[(item.repo, item.number)] = state
        return True

    def states(self, item):
        return [s for i, s in self.writes if i == item]


class TheStateTest(unittest.TestCase):
    def test_there_is_no_stalled_state_or_label(self):
        from consumer import bounds

        self.assertNotIn("stalled", ALL_ISSUE_STATE_LABELS)
        manifest = bounds.load_manifest(bounds.REPO_ROOT)
        for vocabulary in ("issue_states", "labels"):
            self.assertNotIn("stalled", manifest[vocabulary])
            self.assertNotIn("parked", manifest[vocabulary])

    def test_failure_routes_go_to_needs_human(self):
        for key in (("budget", "SPENT"), ("implementer", "RETRIES_EXHAUSTED"), ("builder", "COULD_NOT_FIX"),
                    ("rebaser", "COULD_NOT_RESOLVE"), ("prosecutor", "UNVERIFIED"), ("closer", "NOT_CLOSE"),
                    ("verifier", "NONE")):
            self.assertEqual((route_for(*key).state, route_for(*key).human), ("needs-human", FAILURE), key)

    def test_owner_decisions_are_the_other_needs_human_routes(self):
        decisions = {("builder", "BOUNDS_EXTENSION_NEEDED"), ("rebaser", "BOUNDS_EXTENSION_NEEDED"),
                     ("planner", "BOUNDS_EXTENSION_NEEDED"), ("planner", "PLAN"), ("planner", "NEEDS_DECISION"),
                     ("triage", "NOT_READY")}
        self.assertEqual({k for k, r in ROUTES.items() if r.human == DECISION}, decisions)
        self.assertEqual({r.human for r in ROUTES.values() if r.state == "needs-human"}, {DECISION, FAILURE})

    def test_the_dead_looks_done_route_is_gone(self):
        self.assertNotIn(("triage", "LOOKS_DONE"), ROUTES)


@no_decider
class FailWriterTest(FailBase):
    ITEM = Item(R, 5)

    def fail(self, cause="implementer verdict: COULD_NOT_COMPLETE"):
        return escalate.fail(self.ITEM, "implementer", "RETRIES_EXHAUSTED", cause, "the full failure")

    def test_the_first_failure_is_needs_human_at_once_with_one_comment(self):
        self.assertTrue(self.fail())
        self.assertEqual(self.states(self.ITEM), ["needs-human"])
        self.assertEqual(len(self.comments), 1)
        body = self.comments[0][1]
        self.assertIn("Needs a person: **implementer RETRIES_EXHAUSTED: implementer verdict: COULD_NOT_COMPLETE**", body)
        self.assertIn("the full failure", body)
        self.assertNotIn("not a decision for you", body)
        self.assertNotIn("retry", body.lower())
        self.assertEqual(self.rec.failure(self.ITEM)["detail"], "the full failure")

    def test_same_failure_again_is_silent(self):
        for _ in range(3):
            self.fail()
        self.assertEqual(self.states(self.ITEM), ["needs-human"] * 3)
        self.assertEqual(len(self.comments), 1)

    def test_the_failure_ignores_numbers_hashes_and_paths(self):
        self.fail("git push failed at deadbeef1 in /tmp/w42: 3 errors")
        self.fail("git push failed at cafebabe2 in /tmp/w97: 5 errors")
        self.assertEqual(len(self.comments), 1)

    def test_a_different_failure_is_posted(self):
        self.fail("first cause")
        self.fail("second cause")
        self.assertEqual(len(self.comments), 2)

    def test_a_pr_goes_to_needs_human_too_and_is_not_redispatched(self):
        pr = Item(R, 9, "pr")
        with patch("consumer.poll.redispatch_pr") as redispatch:
            escalate.fail(pr, "builder", "COULD_NOT_FIX", "builder verdict: COULD_NOT_FIX", "x")
        self.assertEqual(self.states(pr), ["needs-human"])
        redispatch.assert_not_called()

    def test_a_failure_files_no_issue(self):
        with patch("consumer.capability_gap.file_capability_gap") as filed:
            self.fail()
        filed.assert_not_called()


@no_decider
@pr_names_no_issue
class ReroutedOutcomesTest(FailBase):
    """Each former stall route lands in `needs-human` on its first run, with one comment and no retry."""

    def once(self, call):
        call()

    def assert_needs_human(self, item):
        self.assertEqual(self.labels.get((item.repo, item.number)), "needs-human")
        self.assertEqual([s for _, s in self.writes], ["needs-human"])
        self.assertEqual(len(self.comments), 1)

    def test_builder_could_not_fix(self):
        with patch("consumer.routes.finish_route"):
            self.once(lambda: build._could_not_fix(R, 7, "builder verdict: COULD_NOT_FIX\n\nwhy"))
        self.assert_needs_human(Item(R, 7, "pr"))

    def test_rebaser_could_not_resolve(self):
        with patch("consumer.routes.finish_route"):
            self.once(lambda: rebase._could_not_resolve(R, 7, "Rebaser verdict: COULD_NOT_RESOLVE\n\nwhy"))
        self.assert_needs_human(Item(R, 7, "pr"))

    def test_implementer_retries_exhausted(self):
        with patch("consumer.routes.finish_route"), patch("consumer.escalate.decide") as decide:
            self.once(lambda: implement._escalate_exhausted(
                R, 5, Path("/w"), "implementer verdict: COULD_NOT_COMPLETE\n\nwhy", [], False, False, 2))
        decide.assert_not_called()
        self.assert_needs_human(Item(R, 5))

    def test_implementer_push_timeout_is_needs_human_on_the_fault(self):
        with patch("consumer.routes.finish_route"), patch("consumer.implement.post_comment_on_issue") as extra:
            implement._escalate_exhausted(R, 5, Path("/w"), "git push timed out", [], True, False, 1)
        self.assert_needs_human(Item(R, 5))
        self.assertIn("push timeout", self.rec.failure(Item(R, 5))["cause"])
        extra.assert_not_called()

    def test_budget_spent(self):
        attempts = [{"at": "2031-10-09T10:00:00+00:00", "agent": "implementer", "outcome": "COULD_NOT_COMPLETE"}] * 3
        with patch("consumer.issue_state.current_issue_labels", return_value={"fleet-in-progress"}):
            from consumer import budget
            budget._escalate(R, 5, attempts, 3, "issue", "implementer")
        self.assert_needs_human(Item(R, 5))
        self.assertTrue(self.rec.failure(Item(R, 5))["cause"].startswith("implementer:"))

    def test_budget_spent_records_the_last_real_failure_not_the_budget(self):
        """Two items stopped for unrelated reasons, both recorded as
        "budget SPENT: triage: the automatic-run budget is spent with no progress". The cause recorded is the item's
        last real failure."""
        from consumer import budget
        self.rec.update(Item(R, 5), failure={"agent": "implementer", "outcome": "RETRIES_EXHAUSTED",
                        "cause": "template-ownership routing failed: the change to package.json does not apply"})
        self.rec.update(Item(R, 6), failure={})
        attempts6 = [{"at": "2031-10-09T10:00:00+00:00", "agent": "triage", "outcome": "closer NOT_CLOSE"}]
        with patch("consumer.issue_state.current_issue_labels", return_value={"ready"}):
            budget._escalate(R, 5, [], 3, "issue", "triage")
            budget._escalate(R, 6, attempts6, 3, "issue", "triage")
        five, six = self.rec.failure(Item(R, 5)), self.rec.failure(Item(R, 6))
        self.assertIn("package.json does not apply", five["cause"])
        self.assertIn("closer NOT_CLOSE", six["cause"])
        self.assertNotEqual(escalate._entry_key(five), escalate._entry_key(six))
        for entry in (five, six):
            self.assertNotIn("budget is spent", entry["cause"])

    def test_a_spent_budget_after_a_fault_keeps_the_faults_path(self):
        from consumer import budget
        fault = escalate.missing_file_fault("/etc/fleet/creds.json")
        escalate.fail_on_fault(Item(R, 5), "implementer", "ERROR", fault)
        self.comments.clear()
        with patch("consumer.issue_state.current_issue_labels", return_value={"ready"}), \
                patch("consumer.escalate.log") as logged:
            budget._escalate(R, 5, [], 3, "issue", "implementer")
        cause = "implementer: implementer ERROR: missing file: /etc/fleet/creds.json"
        entry = self.rec.failure(Item(R, 5))
        self.assertEqual((entry["agent"], entry["cause"]), ("budget", cause))
        self.assertNotIn("creds", entry["identity"])  # repeats are still recognised without paths
        self.assertEqual(len(self.comments), 1)
        self.assertIn(f"**budget SPENT: {cause}**", str(self.comments[0]))
        self.assertTrue(any(f"budget SPENT: {cause}" in c.args[0] for c in logged.call_args_list))

    def test_an_earlier_spent_budget_is_not_the_cause(self):
        from consumer import budget
        self.rec.update(Item(R, 7), failure={"agent": "budget", "outcome": "SPENT",
                        "cause": "triage: the automatic-run budget is spent with no progress"})
        attempts = [{"at": "2031-10-09T10:00:00+00:00", "agent": "triage", "outcome": "NOT_READY"}]
        with patch("consumer.issue_state.current_issue_labels", return_value={"ready"}):
            budget._escalate(R, 7, attempts, 3, "issue", "triage")
        cause = self.rec.failure(Item(R, 7))["cause"]
        self.assertIn("NOT_READY", cause)
        self.assertNotIn("budget is spent", cause)

    def test_budget_spent_with_no_recorded_failure_is_unique_to_the_item(self):
        from consumer import budget
        titles = {5: "Audit fails on sharp", 6: "Verify the grant on dev"}
        with patch("consumer.issue_state.current_issue_labels", return_value={"ready"}), \
                patch("consumer.budget._title", side_effect=lambda repo, n, kind: titles[n]):
            budget._escalate(R, 5, [], 3, "issue", "triage")
            budget._escalate(R, 6, [], 3, "issue", "triage")
        self.assertNotEqual(escalate._entry_key(self.rec.failure(Item(R, 5))),
                            escalate._entry_key(self.rec.failure(Item(R, 6))))

    def test_title_fallback_runs_gh_and_differs_per_item(self):
        from consumer import budget
        calls = []

        def fake_run(args, env=None):
            calls.append(args)
            title = {"5": "Audit fails on sharp", "6": "Verify the grant on dev"}[args[3]]
            return MagicMock(returncode=0, stdout=json.dumps({"title": title}))

        with patch("consumer.issue_state._run", side_effect=fake_run), \
                patch("consumer.budget.env_for", return_value={}):
            c5 = budget._last_failure(R, 5, [], "issue")
            c6 = budget._last_failure(R, 6, [], "issue")
        self.assertTrue(all(c[0] == "gh" for c in calls))
        self.assertIn("Audit fails on sharp", c5)
        self.assertNotEqual(c5, c6)

    def test_budget_spent_on_a_needs_human_item_is_silent(self):
        from consumer import budget
        with patch("consumer.issue_state.current_issue_labels", return_value={"needs-human"}):
            budget._escalate(R, 5, [], 3, "issue", "implementer")
        self.assertEqual(self.writes, [])

    def test_refused_wait_waits_on_the_fault_gap_and_is_never_needs_human(self):
        with patch("consumer.retry.fault", return_value=True) as fault, \
                patch("consumer.escalate._decider_proposal") as decider:
            waiting._refuse(Item(R, 5), "`#99` does not exist")
        fault.assert_called_once()
        self.assertIn("`#99` does not exist", fault.call_args.args[1])
        decider.assert_not_called()
        self.assertEqual((self.writes, self.comments), ([], []))

    def test_template_change_that_did_not_deliver(self):
        with patch("consumer.waiting.is_met", return_value=True), \
                patch("consumer.extensions.biffo.core_upgrade.open_staleness_issue", return_value=None), \
                patch("consumer.extensions.biffo.template_routing.env_for", return_value={}), \
                patch("consumer.extensions.biffo.template_routing._run"):
            self.once(lambda: template_routing.link_dependency(R, 5, 34))
        self.assert_needs_human(Item(R, 5))

    def test_a_detected_fault_is_needs_human_and_files_nothing(self):
        fault = escalate.exception_fault(OSError("boom"))
        with patch("consumer.escalate.file_capability_gap") as filed:
            self.once(lambda: escalate.fail_on_fault(Item(R, 6), "implementer", "ERROR", fault))
        self.assert_needs_human(Item(R, 6))
        filed.assert_not_called()

    def decide_case(self, **kw):
        defaults = dict(diff="", live="abc", reason=(D.ACTION_WAIT, "x"), token="SURVIVES", merged=False,
                        update=True, rerun=True)
        defaults.update(kw)
        with patch("consumer.decide.pr_diff", return_value=defaults["diff"]), \
                patch("consumer.decide.current_head_sha", return_value=defaults["live"]), \
                patch("consumer.decide.open_high_severity_codeql_alerts", return_value=[]), \
                patch("consumer.decide.squash_body_with_trailers", return_value=None), \
                patch("consumer.decide.post_comment"), patch("consumer.decide.merge", return_value=defaults["merged"]), \
                patch("consumer.decide.owner_approval", return_value=""), \
                patch("consumer.decide.merge_block_reason", return_value=defaults["reason"]), \
                patch("consumer.decide.update_branch", return_value=defaults["update"]), \
                patch("consumer.decide.rerun_jobs", return_value=defaults["rerun"]), \
                patch("consumer.decide.failed_check_details",
                      return_value=[{"name": "c", "job_id": 1, "runner_lost": 1, "billing": defaults.get("billing")}]), \
                patch("consumer.decide.required_check_contexts", return_value={"c"}), \
                patch("consumer.decide.base_branch_name", return_value="dev"), \
                patch("consumer.decide.read_merge_state", return_value=("CLEAN", "")), \
                patch("consumer.merge_order.ahead_of", return_value=None), \
                patch("consumer.escalate.decide") as decision:
            return D.decide(R, 7, defaults["token"], "abc"), decision

    def test_pr_failures_are_needs_human(self):
        cases = {
            "update from base failed": dict(reason=(D.ACTION_BEHIND, "b"), update=False),
        }
        for name, kw in cases.items():
            with self.subTest(name):
                self.setUp()
                d, decision = self.decide_case(**kw)
                self.assertEqual(d.action, "needs-human")
                decision.assert_not_called()
                self.assert_needs_human(Item(R, 7, "pr"))

    @patch("consumer.config.Config.review_wait_minutes_for", new=lambda cfg, repo: 0)  # no reviewer expected
    def test_owner_only_pr_choices_are_needs_human_with_one_comment(self):
        cases = {
            "bounds change": dict(diff="diff --git a/fleet-bounds.yml b/fleet-bounds.yml\n+x\n"),
            "required review": dict(reason=(D.ACTION_REVIEW, "a person has to review this PR")),
            "billing": dict(reason=(D.ACTION_RERUN, "r"), billing=True),
        }
        for name, kw in cases.items():
            with self.subTest(name):
                self.setUp()
                d, _ = self.decide_case(**kw)
                self.assertEqual(d.action, "needs-human")
                self.assertEqual(self.labels.get((R, 7)), "needs-human")
                self.assertEqual(len(self.comments), 1)


class NeedsHumanTreatmentTest(unittest.TestCase):
    """A person clears a needs-human item: a comment re-runs it. Nothing else does."""

    def test_owner_comment_on_a_needs_human_issue_reruns_it(self):
        with patch("consumer.poll._owner_reply_labels", return_value={"needs-human"}), \
                patch("consumer.poll._issue_closed", return_value=False), \
                patch("consumer.poll._issue_row", return_value={"title": "t", "body": "b", "default_branch": "main"}), \
                patch("consumer.poll._supersede_waits"), patch("consumer.poll._resolved_choice", return_value=None), \
                patch("consumer.poll.retriage_parked_issue", return_value="READY") as rerun:
            out = poll.owner_reply(Item(R, 5), {"body": "try again"}, issue={})
        self.assertEqual(out, "READY")
        rerun.assert_called_once()

    def test_owner_comment_on_a_needs_human_pr_reprosecutes_it(self):
        pr = {"state": "OPEN", "headRefOid": "abc", "headRefName": "h", "title": "t", "baseRefName": "dev"}
        with patch("consumer.poll._owner_reply_labels", return_value={"needs-human"}), \
                patch("consumer.poll.fetch_pr", return_value=pr), \
                patch("consumer.poll.dispatch_pr", return_value="SURVIVES") as dispatch:
            poll.owner_reply(Item(R, 7, "pr"), {"body": "go"})
        self.assertTrue(dispatch.call_args.kwargs["force_prosecute"])

    def test_merge_order_excludes_needs_human(self):
        prs = [{"number": n, "labels": [{"name": label}] if label else [], "createdAt": "2031-10-01",
                "headRefOid": "abc"} for n, label in ((7, "needs-human"), (8, None))]
        with patch("consumer.poll.stored_verdict", return_value={"token": "SURVIVES", "head": "abc"}):
            self.assertEqual([p["number"] for p in merge_order.queue(R, prs)], [8])

    def test_no_pass_reruns_needs_human_items_after_a_deploy(self):
        import importlib.util

        self.assertIsNone(importlib.util.find_spec("consumer.reeval"))


def _comment(body, at, login=BOT):
    return {"author": {"login": login}, "authorAssociation": "OWNER", "body": body, "createdAt": at}


GAPS_COMMENT = ("Closure check: **NOT_CLOSE** -- confirmed gap(s), re-queued as work (`ready`). The gap list below is "
                "handed to the implementer with its brief:\n\n- Wire the thing -- detail\n\n"
                + closure_gaps.format_marker(["Wire the thing -- detail"]) + "\n\nreasoning")
LIVE_BODY = "Prose only, with an E2E run to pass."  # no Done-when section: needs_live_retriage


class CloserGapsGoToTheImplementerTest(unittest.TestCase):
    """A closer re-queue with gaps went to triage again before the claim; triage said
    LOOKS_DONE and handed it back to the closer, four rounds while the implementer never ran."""

    def dispatch(self, comments):
        with patch("consumer.closure_gaps.fetch_raw_comments", return_value=comments), \
                patch("consumer.live_done_when.is_live_only", return_value=False), \
                patch.object(poll, "current_issue_labels", return_value={"ready"}), \
                patch.object(poll.budget, "allow", return_value=True), \
                patch("consumer.triage.check_ready_for_triage", return_value="LOOKS_DONE: closer") as triage, \
                patch.object(poll, "claim_ready_issue", return_value=True), \
                patch.object(poll, "is_live_only_body", return_value=False), \
                patch.object(poll, "implement_issue", return_value="DONE: opened") as impl, \
                patch.object(poll, "log"):
            out = poll.dispatch_issue(R, 290, "t", LIVE_BODY, "main", handoff=False)
        return out, triage, impl

    def test_a_closer_gaps_requeue_goes_to_the_implementer_without_retriage(self):
        out, triage, impl = self.dispatch([_comment(GAPS_COMMENT, "2031-10-09T12:00:00Z")])
        triage.assert_not_called()
        impl.assert_called_once()
        self.assertEqual(out, "DONE: opened")
        with patch("consumer.closure_gaps.fetch_raw_comments", return_value=[_comment(GAPS_COMMENT, "x")]):
            self.assertIn("Wire the thing -- detail", implement.fetch_gaps_section(R, 290))

    @patch("consumer.budget.triaged_ready", new=lambda *a, **k: False)  # the triage record is read: not triaged
    def test_without_a_closer_gaps_verdict_it_is_retriaged_as_before(self):
        later = _comment("Closure check: **UNVERIFIED** -- labelled needs-human.", "2031-10-09T13:00:00Z")
        for comments in ([], [_comment(GAPS_COMMENT, "2031-10-09T12:00:00Z"), later],
                         [_comment(GAPS_COMMENT, "2031-10-09T12:00:00Z", login="someone")]):
            with self.subTest(comments=len(comments)):
                out, triage, impl = self.dispatch(comments)
                triage.assert_called_once()
                impl.assert_not_called()


if __name__ == "__main__":
    unittest.main()
