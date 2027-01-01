"""CI guard (ADR-0020): `needs-human` is only ever a DECISION -- a question with two or more options -- except a
failure in the fleet's own code or environment (escalate.OWN_CODE_FAULTS), which offers none.

The guard enumerates the ALLOWED writers; anything not listed fails it. It does not list forbidden ones.
"""
import ast
import unittest
from pathlib import Path
from unittest import mock

from consumer import routes
from consumer.routes import DECISION, FAILURE, NEEDS_HUMAN, Route

ROOT = Path(__file__).resolve().parent

# FAILURE routes whose item never reaches `needs-human` directly: routes.apply_route() resolves each through
# precondition.resolve() (a wait on its condition) and only when none applies writes `needs-human` via
# escalate.fail(), which posts a DECISION. A new FAILURE route is not allowed until it is listed here.
ALLOWED_FAILURE_ROUTES = frozenset({
    ("prosecutor", "UNVERIFIED"),
    ("implementer", "RETRIES_EXHAUSTED"),
    ("implementer", "ERROR"),
    ("closer", "NOT_CLOSE"),
    ("closer", "UNVERIFIED"),
    ("verifier", "NONE"),
    ("budget", "SPENT"),
    ("builder", "COULD_NOT_FIX"),
    ("rebaser", "COULD_NOT_RESOLVE"),
})

# (file, function) pairs that may write the `needs-human` label, each through a DECISION.
ALLOWED_LABEL_WRITERS = frozenset({
    ("escalate.py", "decide"),  # the decider's proposal, else the fixed question and options
    ("escalate.py", "fail"),  # a failure with no condition to wait on: failure_decision()
    ("decision.py", "post_decision_proposal"),  # posts the proposal, then labels
    ("waiting.py", "_park"),  # posts failure_decision() with the reason: a wait the item's own targets can never meet
    ("capability_gap.py", "hold_fault"),  # a fleet fault is held for the owner (#1524): no question, no agent
})


def route_violations(table: dict) -> list[str]:
    """Routes that map to NEEDS_HUMAN without human=DECISION, other than the enumerated FAILURE routes."""
    out = []
    for key, route in table.items():
        if route.state != NEEDS_HUMAN or route.human == DECISION:
            continue
        if route.human == FAILURE and key in ALLOWED_FAILURE_ROUTES:
            continue
        out.append(f"{key}: maps to needs-human with human={route.human!r}")
    return out


def _mentions_needs_human(node: ast.AST) -> bool:
    return (isinstance(node, ast.Name) and node.id in ("STATE_NEEDS_HUMAN", "NEEDS_HUMAN")) or (
        isinstance(node, ast.Constant) and node.value == "needs-human")


def label_writers() -> set[tuple[str, str]]:
    """(file, function) of every non-test function that passes the needs-human state to transition()/a label
    writer, or names it beside an `--add-label` argument."""
    found = set()
    for path in sorted(ROOT.rglob("*.py")):
        if path.name.startswith("test_") or path.name == "conftest.py":
            continue
        tree = ast.parse(path.read_text())
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            nodes = list(ast.walk(fn))
            adds_label = any(isinstance(n, ast.Constant) and n.value == "--add-label" for n in nodes)
            for n in nodes:
                if not isinstance(n, ast.Call):
                    continue
                name = n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
                args = list(n.args) + [k.value for k in n.keywords]
                writes = name in ("transition", "_write_issue", "_write_issue_locked") and any(
                    _mentions_needs_human(a) for a in args)
                if writes or (adds_label and any(_mentions_needs_human(a) for a in args)):
                    found.add((path.name, fn.name))
    return found


class RouteGuardTests(unittest.TestCase):
    def test_the_routing_table_passes(self):
        self.assertEqual(route_violations(routes.ROUTES), [])

    def test_a_failure_route_to_needs_human_fails_the_guard(self):
        table = {**routes.ROUTES, ("fixture", "BROKEN"): Route("pr", NEEDS_HUMAN, human=FAILURE)}
        self.assertEqual(len(route_violations(table)), 1)

    def test_a_route_with_no_human_kind_fails_the_guard(self):
        table = {**routes.ROUTES, ("fixture", "BARE"): Route("issue", NEEDS_HUMAN)}
        self.assertEqual(len(route_violations(table)), 1)

    def test_every_allowed_failure_route_exists(self):
        stale = ALLOWED_FAILURE_ROUTES - {k for k, r in routes.ROUTES.items() if r.human == FAILURE}
        self.assertEqual(stale, set())


class WriterGuardTests(unittest.TestCase):
    def test_only_enumerated_functions_write_the_label(self):
        found = label_writers()
        self.assertEqual(sorted(found - ALLOWED_LABEL_WRITERS), [], "an unlisted code path writes needs-human")
        self.assertEqual(sorted(ALLOWED_LABEL_WRITERS - found), [], "a listed writer no longer exists: remove it")

    def test_failure_decision_carries_a_question_and_two_or_more_options(self):
        from consumer.escalate import failure_decision

        d = failure_decision("a failure")
        self.assertTrue(d.decision.strip())
        self.assertGreaterEqual(len(d.options), 2)

    def test_a_wait_that_can_never_be_met_posts_a_question_with_options(self):
        from consumer import waiting
        from consumer.transition import Item

        posted = []
        with mock.patch.object(waiting, "transition", return_value=True), \
             mock.patch.object(waiting, "env_for", return_value={}), \
             mock.patch.object(waiting, "_run", side_effect=lambda args, env=None: posted.append(args)):
            waiting._park(Item("o/r", 1), "why")
        body = posted[0][posted[0].index("--body") + 1]
        self.assertIn("**Decision:**", body)
        self.assertGreaterEqual(body.count("### Option:"), 2)

    def test_a_check_the_fleet_cannot_evaluate_is_not_parked_with_options(self):
        from consumer import waiting
        from consumer.transition import Item

        check = ("issue_closed", ("o/r#9",))
        seen = {"unknown": {"since": 0, "error": "x"}}
        with mock.patch.object(waiting, "_park") as park, mock.patch.object(waiting, "_clear"), \
             mock.patch("consumer.escalate.fail", return_value=True) as fail:
            self.assertTrue(waiting._unknown_expired(Item("o/r", 1), seen, [check]))
        park.assert_not_called()
        self.assertTrue(fail.call_args.kwargs["fault"])


if __name__ == "__main__":
    unittest.main()
