"""A failure verdict waits on its precondition, never a bare needs-human (consumer/precondition.py)."""
import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from consumer import implement, pool, precondition
from consumer._testing import no_decider, pr_names_no_issue, row_comments
from consumer.decision_options import parse_decision_options
from consumer.owner_comments import OwnerInput
from consumer.routes import apply_route
from consumer.test_implement import FAKE_ENV, setUpModule, tearDownModule  # noqa: F401 -- the label patches
from consumer.transition import Item

SHA = "a" * 40
R = "o/r"
WORKDIR = Path("/fake-workdir")


def fleet_repo() -> str:
    from consumer.capability_gap import FLEET_REPO

    return FLEET_REPO


class Base(unittest.TestCase):
    def setUp(self):
        self.waits, self.comments = [], []
        self.rec: dict = {}
        for target, kw in (
            ("consumer.waiting.wait_on", dict(side_effect=lambda item, t, r="", **k: self.waits.append((item, t, k)) or True)),
            ("consumer.waiting.read_target", dict(return_value={"state": "open"})),
            ("consumer.waiting.find_record", dict(side_effect=lambda item: (1, dict(self.rec)) if self.rec else (None, None))),
            ("consumer.waiting.update_record", dict(side_effect=lambda item, **ch: self.rec.update(ch) or True)),
            ("consumer.waiting._gh_json", dict(return_value=None)),
            ("consumer.routes.finish_route", dict()),
            ("consumer.implement.route_to_open_pr", dict(return_value=None)),
            ("consumer.implement.owner_input", dict(return_value=OwnerInput([], ""))),
            ("consumer.implement.install_dependencies", dict(return_value="")),
            ("consumer.implement.fetch_referenced_specs_section", dict(return_value="")),
            ("consumer.implement.fetch_gaps_section", dict(return_value="")),
            ("consumer.implement.fetch_requeued_gaps", dict(return_value=[])),
            ("consumer.implement.default_branch_ci_evidence", dict(return_value="")),
            ("consumer.implement.write_dispatch_status", dict()),
            ("consumer.escalate._default_branch", dict(return_value=None)),
            ("consumer.escalate._post", dict(side_effect=lambda item, body: self.comments.append(body) or True)),
            ("consumer.transition.transition", dict(return_value=True)),
            ("consumer.escalate.transition", dict(return_value=True)),
        ):
            p = patch(target, **kw)
            p.start()
            self.addCleanup(p.stop)


class ConditionBlockTest(unittest.TestCase):
    def test_every_condition_form_parses(self):
        for text, want in (
            ("### Blocked by\nCondition: item(a/b#7)\n", precondition.Condition("item", ("a/b", 7))),
            ("### Blocked by\na/b#7\n", precondition.Condition("item", ("a/b", 7))),
            (f"### Blocked by\nCondition: event(check_suite, {SHA})", precondition.Condition("event", ("check_suite", SHA))),
            ("### Blocked by\nCondition: check(release_published, a/b, core-v1)",
             precondition.Condition("check", ("release_published", ("a/b", "core-v1")))),
            ("### Blocked by\nCondition: gap: no way to read X\n", precondition.Condition("gap", "no way to read X")),
            ("### Out-of-scope blocker\nCI is broken repo-wide\nRepo: a/b\n", precondition.Condition("gap", "CI is broken repo-wide")),
        ):
            self.assertEqual(precondition.parse(text), want, text)
        self.assertIsNone(precondition.parse("no block here"))

    def test_failing_identifiers_and_fingerprint(self):
        out = "FAILED consumer/test_a.py::T::test_x - AssertionError: 3 != 4\nFAIL: test_y (consumer.test_b.B)"
        self.assertEqual(precondition.failing_identifiers(out), ["consumer/test_a.py::T::test_x", "consumer.test_b.B.test_y"])
        self.assertEqual(precondition.fingerprint(out), precondition.fingerprint(out.replace("3 != 4", "5 != 6")))
        self.assertNotEqual(precondition.fingerprint(out), precondition.fingerprint("FAILED consumer/test_c.py::T::test_z"))


@no_decider
@pr_names_no_issue
class RouteResolutionTest(Base):
    def test_builder_could_not_fix_with_an_event_condition_waits_on_it(self):
        with patch("consumer.escalate.fail") as fail:
            apply_route("builder", "COULD_NOT_FIX", R, 5, cause="CI still running",
                        detail=f"CI is not done.\n\n### Blocked by\nCondition: event(check_suite, {SHA})\n")
        fail.assert_not_called()
        item, _targets, kw = self.waits[0]
        self.assertEqual((item, kw["events"]), (Item(R, 5, "pr"), [("check_suite", SHA)]))

    def test_rebaser_could_not_resolve_with_an_item_condition_waits_on_it(self):
        with patch("consumer.escalate.fail") as fail:
            apply_route("rebaser", "COULD_NOT_RESOLVE", R, 6, cause="x", detail="### Blocked by\nCondition: item(o/other#9)")
        fail.assert_not_called()
        self.assertEqual(self.waits[0][:2], (Item(R, 6, "pr"), [("o/other", 9)]))

    def test_a_running_suite_on_the_pr_head_is_waited_on(self):
        def gh(repo, args):
            if args[0] == "pr":
                return {"headRefOid": SHA}
            return {"check_suites": [{"status": "in_progress", "latest_check_runs_count": 2}]}

        with patch("consumer.waiting._gh_json", side_effect=gh), patch("consumer.escalate.fail") as fail:
            apply_route("builder", "COULD_NOT_FIX", R, 5, cause="x", detail="no condition named")
        fail.assert_not_called()
        self.assertEqual(self.waits[0][2]["events"], [("check_suite", SHA)])

    def test_no_condition_and_no_gap_is_a_decision_with_options(self):
        apply_route("closer", "UNVERIFIED", R, 7, cause="could not verify", detail="no condition")
        self.assertEqual(self.waits, [])
        self.assertEqual(len(self.comments), 1)
        proposal = parse_decision_options(self.comments[0])
        self.assertIsNotNone(proposal)
        self.assertGreaterEqual(len(proposal.options), 2)
        self.assertEqual(sum(o.recommended for o in proposal.options), 1)

    def test_a_gap_condition_files_through_the_single_door_and_waits(self):
        with patch("consumer.capability_gap.file_capability_gap", return_value=900) as filed, \
                patch("consumer.escalate.fail") as fail:
            apply_route("closer", "UNVERIFIED", R, 7, cause="x", detail="### Blocked by\nCondition: gap: cannot read the page")
        fail.assert_not_called()
        self.assertEqual(filed.call_args.args[0], "FLEET FAULT (Standard): cannot read the page")
        self.assertEqual(self.waits[0][1], [(fleet_repo(), 900)])


class RecheckBeforeDecisionTest(Base):
    def _gh(self, conclusion, status="completed"):
        def gh(repo, args):
            if args[0] == "pr":
                return {"headRefOid": SHA}
            if "check-suites" in args[1]:
                return {"check_suites": [{"status": "completed", "latest_check_runs_count": 1}]}
            return {"check_runs": [{"name": "E2E", "status": status, "conclusion": conclusion}]}
        return gh

    def _run(self, conclusion, status="completed"):
        with patch("consumer.waiting._gh_json", side_effect=self._gh(conclusion, status)), \
                patch("consumer.decide.required_check_contexts", return_value=None), \
                patch("consumer.poll.fetch_pr", return_value={"baseRefName": "main"}), \
                patch("consumer.poll.redispatch_pr", return_value="dispatched") as redispatch, \
                patch("consumer.escalate.fail") as fail:
            apply_route("builder", "COULD_NOT_FIX", R, 140, cause="could not verify", detail="no condition named")
        return redispatch, fail

    def test_green_checks_return_the_pr_to_the_normal_path_with_no_decision(self):
        redispatch, fail = self._run("success")
        fail.assert_not_called()
        redispatch.assert_called_once()
        self.assertIn("green", redispatch.call_args.args[2])
        self.assertTrue(any("green" in c for c in self.comments))
        self.assertEqual(self.waits, [])

    def test_red_checks_take_the_red_check_path(self):
        redispatch, fail = self._run("failure")
        fail.assert_not_called()
        self.assertIn("red", redispatch.call_args.args[2])

    def test_running_checks_record_the_check_suite_wait(self):
        redispatch, fail = self._run(None, status="in_progress")
        fail.assert_not_called()
        redispatch.assert_not_called()
        self.assertEqual(self.waits[0][2]["events"], [("check_suite", SHA)])


class RecommendedFleetActionTest(Base):
    def _proposal(self, name):
        return (f"**Decision:** How is this confirmed?\n\n### Option: {name} **Recommended**\nIf CI is green it is confirmed.\n\n"
                "### Option: Review by hand\nThe owner reads the diff.\n")

    def test_rely_on_ci_is_taken_not_posted(self):
        item = Item(R, 140, "pr")
        with patch("consumer.waiting._pr_head_sha", return_value=SHA), \
                patch("consumer.precondition.checks_conclusion", return_value="green"), \
                patch("consumer.poll.redispatch_pr", return_value="dispatched") as redispatch:
            done = precondition.take_recommended(item, self._proposal("Rely on CI"), "builder", "COULD_NOT_FIX")
        self.assertIn("prosecutor", done)
        redispatch.assert_called_once()

    def test_rerun_with_a_running_suite_records_the_wait(self):
        item = Item(R, 140, "pr")
        with patch("consumer.waiting._pr_head_sha", return_value=SHA), \
                patch("consumer.precondition.checks_conclusion", return_value="running"):
            done = precondition.take_recommended(item, self._proposal("Re-run CI"), "builder", "COULD_NOT_FIX")
        self.assertIn("check_suite", done)
        self.assertEqual(self.waits[0][2]["events"], [("check_suite", SHA)])

    def test_a_real_owner_choice_is_posted(self):
        item = Item(R, 140, "pr")
        self.assertIsNone(precondition.take_recommended(item, self._proposal("Accept the risk"), "builder", "COULD_NOT_FIX"))

    def test_fail_does_not_post_a_decision_for_a_fleet_action(self):
        from consumer import escalate

        with patch("consumer.escalate._decider_proposal", return_value=self._proposal("Rely on CI")), \
                patch("consumer.precondition.take_recommended", return_value="returned") as took:
            self.assertTrue(escalate.fail(Item(R, 140, "pr"), "builder", "COULD_NOT_FIX", "x", "y"))
        took.assert_called_once()
        self.assertEqual(self.comments, [])


class RetryEvidenceTest(Base):
    HOOK = "git push failed: the hook refused\nFAILED consumer/test_a.py::T::test_x - boom\n"

    def run_issue(self, attempts=2):
        with patch("consumer.implement.env_for", return_value=FAKE_ENV), \
                patch("consumer.implement.checkout_new_branch", return_value=(WORKDIR, "b")), \
                patch("consumer.implement.cleanup"), \
                patch("consumer.implement.MAX_ATTEMPTS", attempts), \
                patch("consumer.implement.run_implement", return_value=("DONE", "done")) as run, \
                patch("consumer.implement.commit_push_and_open_pr", return_value=(None, self.HOOK)), \
                patch("consumer.implement.post_comment_on_issue"), \
                patch("consumer.capability_gap.file_capability_gap", return_value=901) as gap, \
                patch("consumer.escalate.fail") as fail:
            implement.implement_issue(R, 5, "t", "b", "main")
        return run, gap, fail

    def test_retries_exhausted_after_identical_pre_push_evidence_records_a_gap_wait(self):
        run, gap, fail = self.run_issue(2)
        self.assertEqual(run.call_count, 2)
        fail.assert_not_called()
        self.assertIn("consumer/test_a.py::T::test_x", gap.call_args.args[0])
        self.assertEqual(self.waits[0][1], [(fleet_repo(), 901)])

    def test_a_retry_with_a_matching_fingerprint_is_not_dispatched(self):
        run, _gap, _fail = self.run_issue(3)
        self.assertEqual(run.call_count, 2)  # the third would carry the same evidence as the second

    def test_a_pre_push_refusal_carries_the_failing_identifiers(self):
        briefs = []
        with patch("consumer.implement.build_retry_brief", side_effect=lambda *a, **k: briefs.append(a[3]) or "brief"), \
                patch("consumer.implement.env_for", return_value=FAKE_ENV), \
                patch("consumer.implement.checkout_new_branch", return_value=(WORKDIR, "b")), \
                patch("consumer.implement.cleanup"), \
                patch("consumer.implement.run_implement", return_value=("DONE", "done")), \
                patch("consumer.implement.commit_push_and_open_pr", return_value=(None, self.HOOK)), \
                patch("consumer.capability_gap.file_capability_gap", return_value=901):
            implement.implement_issue(R, 5, "t", "b", "main")
        self.assertIn("Failing: consumer/test_a.py::T::test_x", briefs[0])


@no_decider
class StartupRerouteTest(Base):
    def setUp(self):
        super().setUp()
        p = patch("consumer.owner_comments.item_answers", return_value=[])
        p.start()
        self.addCleanup(p.stop)

    def test_a_bare_needs_human_item_with_a_resolvable_condition_moves_to_waiting(self):
        self.rec = {"failure": {"agent": "builder", "outcome": "COULD_NOT_FIX", "cause": "x",
                                "detail": "### Blocked by\nCondition: item(o/other#9)"}}

        rows = [{"number": 5, "comments": [{"author": {"login": "biffo-fleet[bot]", "type": "Bot"},
                                            "body": "Needs a person: **builder COULD_NOT_FIX: x**"}]}]

        with row_comments(rows), patch("consumer.waiting._gh_json", side_effect=lambda r, a: rows if a[0] == "issue" else []):
            out = precondition.reroute_needs_human([R])
        self.assertEqual(self.waits[0][:2], (Item(R, 5), [("o/other", 9)]))
        self.assertIn("waiting on o/other#9", out[R][0])
        self.assertTrue(self.rec["rerouted"])

    def test_an_item_with_decision_options_or_already_rerouted_is_left_alone(self):
        rows = [{"number": 5, "comments": [{"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": "### Option: A\nx"}]}]
        with row_comments(rows), patch("consumer.waiting._gh_json", return_value=rows):
            self.assertEqual(precondition.reroute_needs_human([R]), {})
        self.rec = {"rerouted": True, "rerouted_at_sha": "b" * 40}
        with patch("consumer.precondition._deployed_sha", return_value="b" * 40):
            self.assertEqual(precondition.reroute_item(Item(R, 6)), "already re-routed")

    def _parked(self, **rec):
        self.rec = {"rerouted": True, "failure": {"agent": "fleet", "outcome": "parked", "cause": "boom", "detail": "d"}, **rec}
        return Item(R, 7)

    def _run(self, item, sha, changed, comments=None, answered=False):
        from types import SimpleNamespace as NS

        git = NS(returncode=0, stdout="consumer/routes.py\n" if changed else "", stderr="")
        with patch("consumer.precondition._deployed_sha", return_value=sha), \
                patch("consumer.self_deploy._git", return_value=git), \
                patch("consumer.precondition._owner_answered", return_value=answered), \
                patch("consumer.precondition.resolve", return_value=None), \
                patch("consumer.escalate._decider_proposal", return_value=None), \
                patch("consumer.precondition.take_recommended", return_value=None), \
                patch("consumer.precondition.log"):
            return precondition.reroute_item(item, comments)

    def test_a_reroute_runs_again_on_a_new_revision_only_when_routing_files_changed(self):
        item = self._parked(rerouted_at_sha="a" * 40)
        self.assertEqual(self._run(item, "b" * 40, changed=False), "already re-routed")
        self.assertEqual(self.comments, [])
        self.assertEqual(self._run(item, "b" * 40, changed=True), "decision options posted")
        self.assertEqual(self.rec["rerouted_at_sha"], "b" * 40)
        self.assertEqual(self._run(item, "b" * 40, changed=True), "already re-routed")

    def test_a_reroute_to_the_decision_the_item_already_carries_posts_nothing(self):
        item = self._parked(rerouted_at_sha="a" * 40)
        prior = [{"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": "Needs a person: **fleet parked: boom**\n\n### Option: A\nx"}]
        out = self._run(item, "b" * 40, changed=True, comments=prior)
        self.assertIn("unchanged", out)
        self.assertEqual(self.comments, [])
        self.assertEqual(self.rec["rerouted_at_sha"], "b" * 40)

    def test_an_item_whose_decision_has_an_owner_answer_is_not_rerouted_again(self):
        item = self._parked(rerouted_at_sha="a" * 40)
        out = self._run(item, "b" * 40, changed=True, answered=True)
        self.assertIn("owner answer", out)
        self.assertEqual(self.comments, [])
        self.assertEqual(self.rec["rerouted_at_sha"], "a" * 40)

    def test_a_legacy_rerouted_record_with_no_revision_is_rerouted_once_more(self):
        item = self._parked()
        self.assertEqual(self._run(item, "b" * 40, changed=False), "decision options posted")
        self.assertEqual(self.rec["rerouted_at_sha"], "b" * 40)
        self.assertEqual(self._run(item, "b" * 40, changed=False), "already re-routed")

    def test_the_startup_pass_reroutes_a_parked_decision_whose_routing_changed(self):
        rows = [{"number": 7, "comments": [{"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": "### Option: A\nx"}]}]
        self._parked(rerouted_at_sha="a" * 40)
        with row_comments(rows), patch("consumer.waiting._gh_json", side_effect=lambda r, a: rows if a[0] == "issue" else []), \
                patch("consumer.precondition.reroute_item", return_value="done") as rr, \
                patch("consumer.precondition._deployed_sha", return_value="b" * 40), \
                patch("consumer.self_deploy._git") as g, patch("consumer.precondition.log"):
            g.return_value.returncode, g.return_value.stdout = 0, "consumer/escalate.py\n"
            precondition.reroute_needs_human([R])
        rr.assert_called_once()

    def test_a_bare_item_with_no_cause_is_unknown_and_gets_no_decision(self):
        rows = [{"number": 5, "comments": [{"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": "parked"}]}]
        with row_comments(rows), patch("consumer.waiting._gh_json",
                                       side_effect=lambda r, a: rows if a[0] == "issue" else {"body": ""}):
            out = precondition.reroute_needs_human([R])
        self.assertEqual(self.waits, [])
        self.assertEqual(self.comments, [])
        self.assertEqual(self.rec["failure"]["outcome"], "UNKNOWN")
        self.assertIn("no recorded cause", out[R][0])
        self.assertIn("left alone", out[R][0])

    def test_an_unreadable_record_is_left_alone(self):
        from consumer import waiting

        with patch("consumer.waiting.find_record", return_value=(3, waiting.RECORD_UNKNOWN)):
            self.assertEqual(precondition.reroute_item(Item(R, 5), []), "record unreadable: left alone")
        self.assertEqual(self.comments, [])

    def test_a_recovered_caret_record_is_rerouted_not_left_alone(self):
        from consumer import waiting

        src = ('{"conditions": [], "reason": "", "failure": {"agent": "implementer", "outcome": "RETRIES_EXHAUSTED", '
               '"cause": "pre-push hook refused", "detail": "\\^[[32mOK\\^[[0m ruff-check"}}')
        rec = waiting.parse_record(f"<!-- fleet-record {src} -->")
        self.assertIsNot(rec, None)
        self.rec = rec
        with patch("consumer.precondition.log") as lg, patch("consumer.transition.transition", return_value=True):
            out = precondition.reroute_item(Item(R, 5), [])
        self.assertNotEqual(out, "record unreadable: left alone")
        self.assertFalse(any("left alone" in str(c) for c in lg.call_args_list))

    def test_a_missing_failure_is_rebuilt_from_the_needs_a_person_comment_and_retried(self):
        detail = "FAILED packages/cli/test_a.py::test_x\nFAILED packages/cli/test_b.py::test_y"
        body = ("Needs a person: **implementer RETRIES_EXHAUSTED: pre-push hook refused**\n\n"
                f"The fleet could not take this step.\n\n### Option: A\nx\n\n{detail}\n\n(via x)")
        self.rec = {"rerouted": True, "rerouted_at_sha": "b" * 40, "reason": ""}
        comments = [{"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": body}, {"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": "Needs a person: **fleet parked: parked without a recorded cause**\n\n### Option: A\ny"}]
        with patch("consumer.precondition.log"), patch("consumer.transition.transition", return_value=True) as tr:
            out = precondition.reroute_item(Item(R, 5), comments)
        self.assertIn("retry", out)
        tr.assert_called_once()
        self.assertEqual(self.rec["failure"]["agent"], "implementer")
        self.assertEqual(self.rec["failure"]["outcome"], "RETRIES_EXHAUSTED")
        self.assertIn("test_a.py::test_x", self.rec["failure"]["detail"])
        self.assertTrue(any("withdrawn" in c for c in self.comments))
        self.assertFalse(any("parked without a recorded cause" in c and "### Option" in c for c in self.comments))

    def test_a_retry_whose_ready_write_fails_does_not_announce_it(self):
        self.rec = {"reason": "", "failure": {"agent": "implementer", "outcome": "RETRIES_EXHAUSTED",
                                              "cause": "pre-push hook refused",
                                              "detail": "FAILED packages/cli/test_a.py::test_x"}}
        comments = [{"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": "### Option: A\nx"}]
        with patch("consumer.precondition.log"), patch("consumer.transition.transition", return_value=False), \
                patch("consumer.escalate._decider_proposal", return_value=None):
            precondition.reroute_item(Item(R, 5), comments)
        self.assertFalse(any("withdrawn" in c for c in self.comments))

    def test_an_old_answered_decision_does_not_hide_a_newer_bare_parking_comment(self):
        rows = [{"number": 5, "comments": [{"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": "### Option: Re-run", "createdAt": "2026-10-14T17:54:00Z"},
                                           {"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": "parked", "createdAt": "2026-10-15T13:45:00Z"}]}]
        ev = [{"event": "labeled", "label": {"name": "needs-human"}, "created_at": "2026-10-15T13:45:00Z"}]

        def gh(repo, args):
            if args[0] == "api":
                return ev if "/events" in args[1] else {"body": ""}
            return rows if args[0] == "issue" else []

        with row_comments(rows), patch("consumer.waiting._gh_json", side_effect=gh):
            out = precondition.reroute_needs_human([R])
        self.assertIn(R, out)

    def test_a_current_parking_comment_with_options_is_skipped(self):
        rows = [{"number": 5, "comments": [{"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": "parked", "createdAt": "2026-10-14T17:00:00Z"},
                                           {"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": "### Option: A\nx", "createdAt": "2026-10-15T13:45:00Z"}]}]
        ev = [{"event": "labeled", "label": {"name": "needs-human"}, "created_at": "2026-10-15T13:45:00Z"}]

        def gh(repo, args):
            return ev if args[0] == "api" else rows if args[0] == "issue" else []

        with row_comments(rows), patch("consumer.waiting._gh_json", side_effect=gh):
            self.assertEqual(precondition.reroute_needs_human([R]), {})

    def _placeholder(self, body, comments=None):
        """A routing change over an item whose record holds the placeholder UNKNOWN failure."""
        item = self._parked(rerouted_at_sha="a" * 40)
        self.rec["failure"] = {"agent": "fleet", "outcome": "UNKNOWN",
                               "cause": "parked with no recorded cause and no 'Needs a person:' comment to rebuild it from"}
        if comments is None:
            comments = [{"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": "### Option: Record the result\nx"}]
        row = None if body is None else {"body": body}
        with patch("consumer.waiting._gh_json", return_value=row):
            return self._run(item, "b" * 40, changed=True, comments=comments)

    OWNER_BODY = "This is an owner action with no code to build, so do not dispatch an implementer."

    def test_a_placeholder_unknown_posts_no_decision_over_an_owner_items_question(self):
        self.assertEqual(self._placeholder(self.OWNER_BODY), "owner question stands: left alone")
        self.assertEqual(self.comments, [])
        self.assertEqual(self.rec["rerouted_at_sha"], "b" * 40)

    def test_a_placeholder_rebuilt_from_its_own_comment_posts_nothing_over_a_newer_owner_question(self):
        bot = {"login": "biffo-fleet[bot]", "type": "Bot"}
        old = ("Needs a person: **fleet UNKNOWN: parked with no recorded cause and no 'Needs a person:' comment to "
               "rebuild it from**")
        self.rec = {}
        comments = [{"author": bot, "body": old}, {"author": bot, "body": "### Option: Record the result\nx"}]
        with patch("consumer.waiting._gh_json", return_value={"body": self.OWNER_BODY}):
            out = self._run(Item(R, 7), "b" * 40, changed=True, comments=comments)
        self.assertEqual(out, "owner question stands: left alone")
        self.assertEqual(self.comments, [])

    def test_an_owner_reply_after_the_question_does_not_let_the_placeholder_post_over_it(self):
        comments = [{"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": "### Option: Record the result\nx"},
                    {"author": {"login": "someone", "type": "User"}, "authorAssociation": "OWNER", "body": "Looking."}]
        self.assertEqual(self._placeholder(self.OWNER_BODY, comments=comments), "owner question stands: left alone")
        self.assertEqual(self.comments, [])

    def test_a_placeholder_unknown_with_an_unreadable_body_is_left_unmarked(self):
        self.assertEqual(self._placeholder(None), "item body unreadable: left alone")
        self.assertEqual(self.comments, [])
        self.assertEqual(self.rec["rerouted_at_sha"], "a" * 40)

    def test_a_placeholder_unknown_with_nothing_to_derive_is_left_alone_and_never_a_decision(self):
        # _run() fakes the decider itself: had it been asked, its (empty) proposal would have been formatted
        with patch("consumer.escalate.format_failure_comment") as asked:
            self.assertEqual(self._placeholder("Build the thing."),
                             "no recorded cause and nothing to derive one from: left alone")
            bare = [{"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": "parked"}]
            self.assertIn("left alone", self._placeholder(self.OWNER_BODY, comments=bare))
        asked.assert_not_called()
        self.assertEqual((self.comments, self.waits), ([], []))
        with patch("consumer.waiting._gh_json", return_value={"body": "Build the thing."}), \
                patch("consumer.precondition.log") as lg:
            precondition._rederive(Item(R, 7))
        self.assertIn("no recorded cause and no open dependency", lg.call_args.args[0])

    def test_a_placeholder_unknown_with_open_dependencies_waits_on_them_and_is_never_a_decision(self):
        with patch("consumer.escalate.format_failure_comment") as asked, \
                patch("consumer.owner_only.open_dependencies", side_effect=lambda deps: deps):
            out = self._placeholder("Build the thing.\n\nDepends-on: #9")
        self.assertEqual(out, f"no recorded cause: waiting on {R}#9")
        self.assertEqual(self.waits[0][:2], (Item(R, 7), [(R, 9)]))
        asked.assert_not_called()
        self.assertEqual(self.comments, [])

    def test_an_item_parked_on_a_fleet_fault_waits_on_the_fault_gap_even_with_options(self):
        item = Item(R, 7)
        self.rec = {"failure": {"agent": "waiting", "outcome": "REFUSED", "cause": "the wait could not be recorded"}}
        comments = [{"author": {"login": "biffo-fleet[bot]", "type": "Bot"},
                     "body": "Needs a person: **waiting REFUSED: x**\n\n### Option: Redesign\nx\n### Option: Close\ny"}]
        rows = [{"number": item.number, "comments": comments}]
        with row_comments(rows), patch("consumer.waiting._gh_json", side_effect=lambda r, a: rows if a[0] == "issue" else []), \
                patch("consumer.retry.fault", return_value=True) as fault, \
                patch("consumer.escalate._decider_proposal") as decider:
            self.assertTrue(precondition.parked_by_fleet_fault(item))
            out = precondition.reroute_needs_human([R])
        self.assertEqual(out[R], [f"#{item.number}: fleet fault: waiting on the fleet fault gap"])
        fault.assert_called_once()
        decider.assert_not_called()
        self.assertEqual(self.comments, [])


class DeferredRerouteTest(Base):
    """A re-route cut short by a deferral leaves nothing marked as done."""

    def setUp(self):
        super().setUp()
        p = patch("consumer.owner_comments.item_answers", return_value=[])
        p.start()
        self.addCleanup(p.stop)

    def _parked(self, **rec):
        self.rec = {"rerouted": True, "failure": {"agent": "fleet", "outcome": "parked", "cause": "boom", "detail": "d"}, **rec}
        return Item(R, 7)

    def test_a_reroute_deferred_by_an_unread_default_branch_runs_again_at_the_next_startup(self):
        # Base fakes _default_branch as unreadable, so the real _decider_proposal() defers
        failure = {"agent": "closer", "outcome": "NOT_CLOSE", "cause": "gaps", "detail": "d"}
        for before in ({}, {"rerouted": True, "rerouted_at_sha": "a" * 40}):
            self.rec = {"failure": failure, **before}
            with patch("consumer.precondition._deployed_sha", return_value="b" * 40), \
                    patch("consumer.self_deploy._git") as git:
                git.return_value.returncode, git.return_value.stdout = 0, "consumer/routes.py\n"
                for _ in range(2):
                    with self.assertRaises(pool.RecordUnread):
                        precondition.reroute_item(Item(R, 7), [])
                    self.assertEqual(self.rec.get("rerouted"), before.get("rerouted"))
                    self.assertEqual(self.rec.get("rerouted_at_sha"), before.get("rerouted_at_sha"))
            self.assertEqual(self.comments, [])

    def test_a_rederive_of_an_item_with_no_cause_cut_short_by_an_unread_read_runs_again(self):
        from consumer import waiting

        body = {"body": "Build the thing.\n\nDepends-on: #9"}
        placeholder = {"agent": "fleet", "outcome": "UNKNOWN",
                       "cause": "parked with no recorded cause and no 'Needs a person:' comment to rebuild it from"}
        cuts = {
            "dependencies": ("consumer.owner_only.dependencies", {"side_effect": pool.RecordUnread("cut")}),
            "drain": ("consumer.owner_only.dependencies", {"side_effect": pool.AgentDeferred("drain")}),
            "body": ("consumer.waiting._gh_json", {"return_value": None}),
            "wait": ("consumer.waiting.wait_on", {"return_value": waiting.UNWRITTEN}),
        }
        # no cause yet; a record already holding the placeholder, re-routed under an older routing revision
        for before in ({}, {"rerouted": True, "rerouted_at_sha": "a" * 40, "failure": placeholder}):
            for name, (target, kw) in cuts.items():
                self.rec = dict(before)
                with patch("consumer.precondition._deployed_sha", return_value="b" * 40), \
                        patch("consumer.self_deploy._git") as git, \
                        patch("consumer.waiting._gh_json", return_value=body), \
                        patch("consumer.owner_only.open_dependencies", side_effect=lambda deps: deps or [(R, 9)]), \
                        patch(target, **kw):
                    git.return_value.returncode, git.return_value.stdout = 0, "consumer/routes.py\n"
                    for _ in range(2):
                        with self.assertRaises(pool.AgentDeferred, msg=name):
                            precondition.reroute_item(Item(R, 7), [])
                        self.assertEqual(self.rec.get("rerouted"), before.get("rerouted"), name)
                        self.assertEqual(self.rec.get("rerouted_at_sha"), before.get("rerouted_at_sha"), name)
                self.assertEqual(self.comments, [])

    def test_a_reroute_cut_short_by_any_deferral_is_not_marked(self):
        for error in (pool.RecordUnread, pool.UsageLimited, pool.AgentDeferred):
            for at in ("consumer.precondition._resolve", "consumer.escalate._decider_proposal"):
                item = self._parked(rerouted_at_sha="a" * 40)
                with patch("consumer.precondition._deployed_sha", return_value="b" * 40), \
                        patch("consumer.precondition.reroute_due", return_value=True), \
                        patch("consumer.precondition._resolve", return_value=None), \
                        patch(at, side_effect=error("cut")):
                    with self.assertRaises(error):
                        precondition.reroute_item(item, [])
                self.assertEqual(self.rec["rerouted_at_sha"], "a" * 40, (error, at))

    def test_a_closed_blocker_release_cut_short_is_not_used_up_and_the_pr_keeps_its_state(self):
        for error in (pool.RecordUnread, pool.AgentDeferred):
            self.rec = {}
            with patch("consumer.waiting.read_target", return_value={"state": "closed"}), \
                    patch("consumer.waiting.is_met", return_value=True), \
                    patch("consumer.decide.current_labels", return_value=["needs-human"]), \
                    patch("consumer.poll.redispatch_pr", side_effect=error("cut")), \
                    patch("consumer.transition.transition", return_value=True) as moved:
                with self.assertRaises(error):
                    precondition.resolve(Item(R, 7, "pr"), "merge", "X",
                                         detail="### Blocked by\nCondition: item(o/r#9)")
            self.assertEqual(self.rec["stall"]["released_blockers"], [], error)
            self.assertEqual([c.args[1] for c in moved.call_args_list], [None, "needs-human"], error)
            self.assertEqual(self.waits, [])

    def test_a_recommended_action_cut_short_by_a_drain_is_not_taken_for_an_owner_choice(self):
        with patch("consumer.precondition.recommended_fleet_action", return_value="retry"), \
                patch("consumer.transition.transition", side_effect=pool.AgentDeferred("drain")):
            with self.assertRaises(pool.AgentDeferred):
                precondition.take_recommended(Item(R, 7), "p", "merge", "X")


class UnwrittenPutBackTest(unittest.TestCase):
    """The comment reads still fail when a mark is to be put back: the put-back is kept, and made before the record is
    next judged. Real record reads and writes over a fake gh."""

    def setUp(self):
        from consumer import reads, retry

        self.record, self.broken, self.break_on_write = None, False, True
        retry.reset()
        self.addCleanup(retry.reset)
        for target, kw in (("consumer.waiting._gh", dict(side_effect=self._gh)),
                           ("consumer.precondition._deployed_sha", dict(return_value="b" * 40)),
                           ("consumer.owner_comments.item_answers", dict(return_value=[]))):
            p = patch(target, **kw)
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(reads, "sleep", lambda s: None)
        p.start()
        self.addCleanup(p.stop)

    def _gh(self, repo, args, *a, **k):
        done = subprocess.CompletedProcess
        if "-f" in args:
            self.record = next(x for x in args if x.startswith("body="))[len("body="):]
            self.broken = self.broken or self.break_on_write
            return done([], 0, "{}", "")
        if any("/comments" in x for x in args):
            if self.broken:
                return done([], 1, "", "HTTP 502")
            row = {"id": 1, "body": self.record, "user": {"login": "biffo-fleet[bot]", "type": "Bot"}}
            return done([], 0, json.dumps(row) if self.record else "", "")
        return done([], 0, json.dumps({"body": "Build it.", "state": "open"}), "")

    def _cut_then_recover(self):
        from consumer import retry

        with self.assertRaises(pool.RecordUnread):
            precondition.reroute_item(Item(R, 7), [])
        pool.clear_deferred()
        self.assertTrue(retry.kept(Item(R, 7)))
        self.break_on_write = False
        retry.restart()  # the next startup reads the kept write back from the state directory

    def test_the_next_reroute_runs_again_before_any_check_pass(self):
        from consumer import retry, waiting

        self._cut_then_recover()
        self.assertEqual(precondition.reroute_item(Item(R, 7), []),
                         "its earlier re-route mark could not be put back: left alone")  # reads still failing
        self.broken = False
        self.assertEqual(precondition.reroute_item(Item(R, 7), []),
                         "no recorded cause and nothing to derive one from: left alone")
        self.assertEqual(retry.kept(Item(R, 7)), [])
        self.assertTrue(waiting.find_record(Item(R, 7))[1]["rerouted"])
        self.assertEqual(precondition.reroute_item(Item(R, 7), []), "already re-routed")

    def test_the_startup_pass_puts_the_mark_back_before_skipping_an_item_with_options(self):
        self._cut_then_recover()
        self.broken = False
        comments = [{"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": "### Option: Close\nx"}]
        rows = [{"number": 7, "comments": comments}]
        seen = []
        with row_comments(rows), \
                patch("consumer.waiting._gh_json", side_effect=lambda r, a: rows if a[0] == "issue" else []), \
                patch("consumer.precondition._label_time", return_value=None), \
                patch("consumer.precondition._has_options", return_value=True), \
                patch("consumer.precondition.parked_by_push_refusal", return_value=False), \
                patch("consumer.precondition.parked_by_fleet_fault", return_value=False), \
                patch("consumer.precondition._stale_reroute",
                      side_effect=lambda item: seen.append(self.record) and False):
            precondition.reroute_needs_human([R])
        self.assertNotIn("rerouted", seen[0].splitlines()[0])

    def test_a_closed_blocker_whose_use_could_not_be_put_back_releases_at_the_next_try(self):
        from consumer import retry

        def release():
            return precondition.release_closed_blocker(
                Item(R, 7, "pr"), "merge X", precondition.Condition("item", (R, 9)), "", "")

        with patch("consumer.waiting.read_target", return_value={"state": "closed"}), \
                patch("consumer.waiting.is_met", return_value=True):
            with patch("consumer.precondition._return_to_flow", side_effect=pool.AgentDeferred("drain")), \
                    self.assertRaises(pool.AgentDeferred):
                release()
            pool.clear_deferred()
            self.assertTrue(retry.kept(Item(R, 7, "pr")))
            self.break_on_write = False
            with self.assertRaises(pool.RecordUnread):  # reads still failing
                release()
            pool.clear_deferred()
            self.broken = False
            with patch("consumer.precondition._return_to_flow", return_value="released"):
                self.assertEqual(release(), "released")
        self.assertEqual(retry.kept(Item(R, 7, "pr")), [])


class ProseBlockerTest(Base):
    def test_one_open_issue_named_in_prose_is_waited_on(self):
        d = "Issue #125 (Upload) is still open. This issue should be re-dispatched once #125 closes."
        r = precondition.resolve(Item(R, 126), "implementer", "COULD_NOT_COMPLETE", "", d)
        self.assertEqual(self.waits[0][:2], (Item(R, 126), [(R, 125)]))
        self.assertIn("waiting on", r)

    def test_two_candidates_in_prose_fall_through(self):
        d = "#125 is still open and #130 is still open; re-dispatched once they close."
        self.assertIsNone(precondition.resolve(Item(R, 126), "implementer", "COULD_NOT_COMPLETE", "", d))
        self.assertEqual(self.waits, [])


if __name__ == "__main__":
    unittest.main()
