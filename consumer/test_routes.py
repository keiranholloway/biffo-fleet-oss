import unittest
from unittest.mock import patch

from consumer import decide as D
from consumer._testing import labels_written, no_decider, no_review_open_module, pr_names_no_issue
from consumer.transition import Item
from consumer.routes import DECISION, FAILURE, CLOSED, ROUTES, apply_route, route_for
from verdict.tokens import TOKENS

SHA = "abc"


def setUpModule():
    no_review_open_module()


class ProsecutorRoutesTest(unittest.TestCase):
    def test_every_prosecutor_token_has_exactly_one_route(self):
        self.assertEqual(sorted(o for a, o in ROUTES if a == "prosecutor"), sorted(TOKENS))

    def test_routes_match_the_issue_states(self):
        from consumer.routes import KEEP
        self.assertEqual(route_for("prosecutor", "BROKEN").state, KEEP)  # WORKING: the builder runs
        self.assertEqual(route_for("prosecutor", "INERT").state, KEEP)
        self.assertEqual(route_for("prosecutor", "UNVERIFIED").state, "needs-human")
        self.assertIsNone(route_for("prosecutor", "SURVIVES").state)
        self.assertIsNone(route_for("prosecutor", "SURVIVES-INCOMPLETE").state)

    @patch("consumer.decide._head_with_ci_running", new=lambda *a, **k: None)  # the CI is read: none running
    def test_labels_written_by_decide(self):
        # UNVERIFIED is needs-human (escalate.fail writes the label); BROKEN/INERT write no label: the builder works the PR.
        for token in ("BROKEN", "INERT", "UNVERIFIED"):
            with self.subTest(token=token), \
                    patch("consumer.decide.pr_diff", return_value=""), \
                    patch("consumer.escalate._default_branch", return_value=None), \
                    patch("consumer.escalate.post_issue_comment", return_value=True), \
                    patch("consumer.decide.post_comment"), \
                    patch("consumer.transition._write_issue", return_value=True) as w, \
                    patch("consumer.decide.merge") as m, \
                    patch("consumer.escalate.fail", return_value=True) as failed:
                d = D.decide("o/r", 1, token, SHA)
                if token == "UNVERIFIED":
                    w.assert_not_called()
                    self.assertEqual(failed.call_args.args[:3], (Item("o/r", 1, "pr"), "prosecutor", "UNVERIFIED"))
                    self.assertEqual(d.action, D.ACTION_NEEDS_HUMAN)
                else:
                    w.assert_not_called()
                    self.assertEqual(d.action, D.ACTION_FIX)
                m.assert_not_called()
                self.assertFalse(d.merged)

    def test_survives_merges_without_label(self):
        for token in ("SURVIVES", "SURVIVES-INCOMPLETE"):
            with self.subTest(token=token), \
                    patch("consumer.decide.pr_diff", return_value=""), \
                    patch("consumer.decide.filed_issue_links", return_value=["x"]), \
                    patch("consumer.decide.current_head_sha", return_value=SHA), \
                    patch("consumer.decide.open_high_severity_codeql_alerts", return_value=[]), \
                    patch("consumer.decide.squash_body_with_trailers", return_value=None), \
                    patch("consumer.decide.post_comment"), \
                    patch("consumer.transition._write_issue") as w, \
                    patch("consumer.decide.merge", return_value=True):
                self.assertTrue(D.decide("o/r", 1, token, SHA).merged)
                w.assert_not_called()

    def test_builder_and_rebaser_bounds_extension_route_to_needs_human(self):
        for agent in ("builder", "rebaser"):
            self.assertEqual(route_for(agent, "BOUNDS_EXTENSION_NEEDED").state, "needs-human")

    @patch("consumer.decide._head_with_ci_running", new=lambda *a, **k: None)  # the CI is read: none running
    def test_defect_routes_hold_even_with_high_confidence(self):
        # decide() merges non-merge routes only on a confidence merge; a defect verdict is never overridable.
        for token in ("BROKEN", "INERT"):
            with self.subTest(token=token), \
                    patch("consumer.decide.pr_diff", return_value=""), \
                    patch("consumer.decide.post_comment"), \
                    patch("consumer.transition._write_issue", return_value=True) as w, \
                    patch("consumer.decide.merge") as m:
                d = D.decide("o/r", 1, token, SHA, confidence="HIGH")
                w.assert_not_called()
                m.assert_not_called()
                self.assertFalse(d.merged)
                self.assertEqual(d.action, D.ACTION_FIX)

    def test_a_merge_clears_the_state_label(self):
        with patch("consumer.decide.pr_diff", return_value=""), \
                patch("consumer.decide.current_head_sha", return_value=SHA), \
                patch("consumer.decide.open_high_severity_codeql_alerts", return_value=[]), \
                patch("consumer.decide.merge", return_value=True), \
                patch("consumer.decide.squash_body_with_trailers", return_value=None), \
                patch("consumer.transition.transition") as t:
            self.assertTrue(D.decide("o/r", 1, "SURVIVES", SHA).merged)
        t.assert_called_once_with(("o/r", 1, "pr"), None)

    def test_old_routing_is_gone(self):
        self.assertFalse(hasattr(D, "FORBIDDING") or hasattr(D, "NEEDS_HUMAN_TOKENS"))
        import verdict.tokens as T
        self.assertFalse(hasattr(T, "FORBIDDING") or hasattr(T, "is_forbidding"))


# (agent, outcome) -> the label each issue route writes, from a seed with every state label. A FAILURE route
# writes through escalate.fail() (consumer/test_needs_human.py).
ALL_STATES = {"ready", "fleet-in-progress", "needs-human", "waiting"}
ISSUE_LABEL_ROUTES = {
    ("triage", "READY"): "ready", ("triage", "NOT_READY"): "needs-human",
    ("implementer", "TEMPLATE_ROUTED"): "ready",
    ("implementer", "BLOCKED"): "ready",
    ("implementer", "ALREADY_DONE"): "ready", ("implementer", "RETRIES_EXHAUSTED"): "needs-human",
    ("implementer", "ERROR"): "needs-human",
    ("closer", "NOT_CLOSE"): "needs-human", ("closer", "UNVERIFIED"): "needs-human",
    ("closer", "GAPS"): "ready",
    ("verifier", "NONE"): "needs-human",
    ("budget", "SPENT"): "needs-human",
}


@no_decider
class IssueRoutesTest(unittest.TestCase):
    def test_every_issue_route_is_covered_here(self):
        issue = {k for k, r in ROUTES.items() if r.kind == "issue"}
        self.assertEqual(issue, set(ISSUE_LABEL_ROUTES) | {("closer", "CLOSE"), ("triage", "CROSS_REPO"),
                                                  ("planner", "NEEDS_DECISION"), ("planner", "BOUNDS_EXTENSION_NEEDED"),
                                                  ("implementer", "PR_OPENED")})

    def test_an_opened_pr_writes_no_label_the_implementers_wait_does(self):
        # The implementer records the issue's wait on its PR (waiting.wait_for_merge); the route only records the outcome.
        from consumer.routes import KEEP
        self.assertEqual(route_for("implementer", "PR_OPENED").state, KEEP)

    def test_each_route_writes_exactly_its_label_and_clears_the_rest(self):
        for (agent, outcome), label in ISSUE_LABEL_ROUTES.items():
            with self.subTest(agent=agent, outcome=outcome), \
                    patch("consumer.waiting.find_record", return_value=(None, None)), \
                    patch("consumer.waiting.update_record"), patch("consumer.escalate._post"), \
                    patch("consumer.routes.finish_route"):
                decision = ROUTES[(agent, outcome)].human == DECISION
                w = labels_written(lambda: apply_route(agent, outcome, "o/r", 4, human=DECISION if decision else None),
                                   {("o/r", 4): ALL_STATES | {"epic"}})
                self.assertEqual(w, [("issue", "o/r", 4, (label,), tuple(sorted(ALL_STATES - {label})))])

    def test_close_routes_close_and_clear_needs_human(self):
        for agent, outcome in (("closer", "CLOSE"), ("triage", "CROSS_REPO")):
            self.assertEqual(route_for(agent, outcome).state, CLOSED)
            w = labels_written(lambda: apply_route(agent, outcome, "o/r", 4), {("o/r", 4): {"needs-human", "epic"}})
            self.assertEqual(w, [("issue", "o/r", 4, (), ("needs-human",))])


class EpicRoutesTest(unittest.TestCase):
    def test_planner_and_epic_outcomes_each_have_one_route(self):
        from verdict.planner_tokens import TOKENS as PLANNER
        self.assertEqual(sorted(o for a, o in ROUTES if a == "planner"), sorted(PLANNER))
        self.assertEqual(route_for("planner", "PLAN").state, "needs-human")
        self.assertEqual(route_for("planner", "NEEDS_DECISION").state, "needs-human")
        self.assertEqual(route_for("planner", "BOUNDS_EXTENSION_NEEDED").state, "needs-human")
        # An epic whose milestones closed goes to the closer, not to an owner validation.
        self.assertNotIn(("epic_completion", "COMPLETE"), ROUTES)
        self.assertNotIn(("epic_validation", "ACCEPTED"), ROUTES)

    def test_every_epic_route_is_a_valid_transition_state(self):
        from consumer.issue_state import ALL_ISSUE_STATE_LABELS
        for r in ROUTES.values():
            if r.kind == "epic" and r.state is not None:
                self.assertIn(r.state, ALL_ISSUE_STATE_LABELS)
            if r.kind == "issue":
                self.assertIn(r.state, ALL_ISSUE_STATE_LABELS | {CLOSED, "keep"})



class BuilderRebaserRoutesTest(unittest.TestCase):
    def test_outcomes_have_routes_that_write_no_label(self):
        from consumer.routes import KEEP
        for agent, outcomes in (("builder", ("FIXED",)), ("rebaser", ("RESOLVED",))):
            for o in outcomes:
                self.assertEqual(route_for(agent, o).state, KEEP)

    def test_keep_transition_writes_nothing(self):
        from consumer.transition import Item, transition
        with patch("consumer.transition._write_issue") as w, patch("consumer.transition._clear_state") as c:
            self.assertTrue(transition(Item("o/r", 1, "pr"), "keep"))
            w.assert_not_called()
            c.assert_not_called()


class RouteFlagsTest(unittest.TestCase):
    def test_success_and_release_come_from_the_table(self):
        from consumer.routes import ROUTES
        self.assertEqual({k for k, r in ROUTES.items() if r.success}, {("builder", "FIXED"), ("rebaser", "RESOLVED")})
        self.assertEqual(
            {k for k, r in ROUTES.items() if r.release},
            {("builder", "COULD_NOT_FIX"), ("builder", "BOUNDS_EXTENSION_NEEDED"), ("rebaser", "COULD_NOT_RESOLVE")},
        )


class HumanKindTest(unittest.TestCase):
    def test_every_needs_human_route_says_why(self):
        for k, r in ROUTES.items():
            if r.state == "needs-human":
                self.assertIn(r.human, (DECISION, FAILURE), k)
            else:
                self.assertIsNone(r.human, k)

    def test_kinds_match_the_owner_approved_table(self):
        decisions = {("planner", "NEEDS_DECISION"), ("triage", "NOT_READY"), ("builder", "BOUNDS_EXTENSION_NEEDED"),
                     ("rebaser", "BOUNDS_EXTENSION_NEEDED"), ("planner", "BOUNDS_EXTENSION_NEEDED"),
                     ("planner", "PLAN")}
        failures = {("implementer", "RETRIES_EXHAUSTED"), ("implementer", "ERROR"),
                    ("builder", "COULD_NOT_FIX"), ("rebaser", "COULD_NOT_RESOLVE"),
                    ("closer", "UNVERIFIED"), ("closer", "NOT_CLOSE"), ("verifier", "NONE"),
                    ("prosecutor", "UNVERIFIED"), ("budget", "SPENT")}
        self.assertEqual({k for k, r in ROUTES.items() if r.human == DECISION}, decisions)
        self.assertEqual({k for k, r in ROUTES.items() if r.human == FAILURE}, failures)

    def test_a_failure_route_is_never_a_decision(self):
        with self.assertRaises(ValueError):
            apply_route("implementer", "RETRIES_EXHAUSTED", "o/r", 4, human=DECISION)

    def test_a_fault_is_refused_on_a_decision_route(self):
        from consumer.escalate import exception_fault
        with self.assertRaises(ValueError):
            apply_route("triage", "NOT_READY", "o/r", 4, fault=exception_fault(OSError("x")))


@pr_names_no_issue
class CapabilityRoutesTest(unittest.TestCase):
    def test_each_failure_route_takes_the_fault_as_its_cause(self):
        from consumer.escalate import exception_fault
        fault = exception_fault(OSError("boom"))
        for (agent, outcome), r in ROUTES.items():
            if r.human != FAILURE:
                continue
            with self.subTest(agent=agent, outcome=outcome), \
                    patch("consumer.routes.finish_route"), \
                    patch("consumer.escalate.fail_on_fault", return_value=True) as gap:
                self.assertTrue(apply_route(agent, outcome, "o/r", 4, fault=fault))
                gap.assert_called_once()
                self.assertEqual(gap.call_args[0][1:4], (agent, outcome, fault))

    def test_a_fault_is_needs_human_and_files_nothing(self):
        with patch("consumer.escalate.file_capability_gap") as filed, \
                patch("consumer.waiting.find_record", return_value=(None, None)), \
                patch("consumer.waiting.update_record"), patch("consumer.escalate._post"), \
                patch("consumer.waiting.wait_on") as wait, patch("consumer.routes.finish_route"):
            w = labels_written(lambda: apply_route("implementer", "ERROR", "o/r", 4, fault=__import__("consumer.escalate").escalate.exception_fault(OSError("boom 12"))),
                               {("o/r", 4): {"fleet-in-progress"}})
        filed.assert_not_called()
        wait.assert_not_called()
        self.assertEqual([x[3] for x in w], [("needs-human",)])


if __name__ == "__main__":
    unittest.main()
