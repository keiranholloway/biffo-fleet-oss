"""No label write outside `transition()` (ADR-0020 path 1, milestone 7).

Baseline: design/implementation/0008-adr-0020-bounded-state-model/path1-label-writers.md (the
recount of 14 writers at a97f1fd). Every function in non-test `consumer/` code that builds a
`--add-label` / `--remove-label` argument must be in transition.py or in EXCEPTIONS below, and
every exception must still exist (so an exception cannot linger once its writer is deleted).
"""
import ast
import os
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))

# (module, function) -> why it is recorded rather than routed through transition().
EXCEPTIONS = {
    ("labels.py", "apply_label"): "adds a marker (or, for a PR, a depends-on: label until path 3 issue 2 retires it)",
    ("epic_state.py", "mark_as_epic"): "adds the persistent `epic` marker, not a state/hold/phase",
}

# Writers from the baseline recount that path 1 deleted; they must stay deleted.
DELETED = {
    "route_to_dependency", "drop_edge", "drop_unreadable", "remove_stale_depends_on_labels",
    "set_issue_state", "set_hold_label", "set_epic_phase", "clear_stale_needs_human", "remove_labels",
}


def _writers() -> tuple[set[tuple[str, str]], set[str]]:
    found, defined = set(), set()
    for name in sorted(os.listdir(HERE)):
        if not name.endswith(".py") or name.startswith("test_") or name == "_testing.py":
            continue
        with open(os.path.join(HERE, name)) as fh:
            tree = ast.parse(fh.read())
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            defined.add(fn.name)
            for node in ast.walk(fn):
                if isinstance(node, ast.Constant) and node.value in ("--add-label", "--remove-label"):
                    found.add((name, fn.name))
    return found, defined


class NoLabelWriteOutsideTransition(unittest.TestCase):
    def test_only_transition_and_recorded_exceptions_write_labels(self):
        found, _ = _writers()
        outside = {w for w in found if w[0] != "transition.py"}
        self.assertEqual(outside, set(EXCEPTIONS), "label write outside transition(): route it through "
                         "transition() or record it in EXCEPTIONS with a reason")

    def test_deleted_writers_stay_deleted(self):
        _, defined = _writers()
        self.assertEqual(DELETED & defined, set())


if __name__ == "__main__":
    unittest.main()
