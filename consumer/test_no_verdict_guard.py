"""Guard: no agent module routes a run without a verdict itself; consumer/no_verdict.py does.

Read from the source of every module under consumer/:
- a function that launches an agent takes `result` and names the cause in it, in every `TimeoutExpired` handler;
- so does any other function that names a cause, and one handing such a run's `result` up to its own caller;
- each of those is called only inside no_verdict.settle()/settle_unattached(), or by one handing the cause up
  (the prosecutor's two callers are listed: decide._no_progress() routes their run);
- every settled run's `.waiting` is read after the assignment of that run and before the name's next one (in
  source order), so an item that now waits is routed no further;
- no other `TimeoutExpired` handler exists beyond the listed ones, which kill no agent.
"""

import ast
import unittest
from pathlib import Path

CONSUMER = Path(__file__).resolve().parent

SETTLE = {"settle", "settle_unattached"}

# (module, function) -> why its TimeoutExpired handler ends no agent run.
NOT_AN_AGENT_RUN = {
    ("dispatch.py", "run_bounded"): "kills the process group and re-raises",
    ("dispatch.py", "_run_bounded"): "stops the agent's scope and re-raises",
    ("dispatch.py", "_scopes_work"): "the systemd probe",
    ("dispatch.py", "_systemctl"): "systemctl",
    ("dispatch.py", "install_dependencies"): "a package install",
    ("implement.py", "_commit_push_and_open_pr"): "git push",
    ("refused_work.py", "name_failing_tests"): "a re-run of a failed check",
    ("smoke.py", "_smoke"): "a repo's smoke command",
}
# The prosecutor's run is routed by decide._no_progress(), which these two reach with a missing token.
PROSECUTOR_CALLERS = {("poll.py", "_dispatch_pr"), ("decide.py", "decide")}


def _name(node) -> str | None:
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else None


def _walk(node, function=None, settled=False):
    """(node, the innermost enclosing function, whether it is inside a settle() argument)."""
    yield node, function, settled
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        function = node
    settling = isinstance(node, ast.Call) and _name(node.func) in SETTLE
    for child in ast.iter_child_nodes(node):
        yield from _walk(
            child, function, settled or (settling and child is not node.func)
        )


def _takes_result(function) -> bool:
    args = function.args
    return "result" in [a.arg for a in args.args + args.kwonlyargs]


def _sets_cause(node) -> bool:
    return any(
        isinstance(n, ast.Subscript)
        and isinstance(n.ctx, ast.Store)
        and _name(n.value) == "result"
        and isinstance(n.slice, ast.Constant)
        and n.slice.value == "cause"
        for n in ast.walk(node)
    )


def _launches_agent(function) -> bool:
    return any(
        isinstance(n, ast.List)
        and len(n.elts)
        > 2  # the command that runs one, not a comparison with its flags
        and any(
            isinstance(e, ast.Constant) and e.value == "consumer.runner" for e in n.elts
        )
        and any(isinstance(e, ast.Constant) and e.value == "-m" for e in n.elts)
        for n in ast.walk(function)
    )


def _passes_result(call) -> bool:
    return any(k.arg == "result" for k in call.keywords)


def _reads_waiting(function, call) -> bool:
    """Whether `.waiting` of every name `call`'s run is assigned to is read before that name is assigned again."""
    stores = [
        n
        for n in ast.walk(function)
        if isinstance(n, (ast.Name, ast.Attribute)) and isinstance(n.ctx, ast.Store)
    ]
    assigned = [
        (a, t)
        for a in ast.walk(function)
        if isinstance(a, ast.Assign) and a.value is call
        for t in a.targets
        if _name(t)
    ]

    def read(assignment, target) -> bool:
        start = (assignment.end_lineno, assignment.end_col_offset)
        later = [
            (s.lineno, s.col_offset)
            for s in stores
            if _name(s) == _name(target) and (s.lineno, s.col_offset) >= start
        ]
        end = min(later, default=(function.end_lineno, function.end_col_offset))
        return any(
            isinstance(n, ast.Attribute)
            and n.attr == "waiting"
            and _name(n.value) == _name(target)
            and start <= (n.lineno, n.col_offset) < end
            for n in ast.walk(function)
        )

    return bool(assigned) and all(read(a, t) for a, t in assigned)


def violations(sources: dict[str, str]) -> list[str]:
    trees = {module: ast.parse(src) for module, src in sources.items()}
    functions = [
        (module, node)
        for module, tree in trees.items()
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    found = []
    carriers = set()  # names of the functions whose run may end without a verdict
    for module, f in functions:
        if _launches_agent(f):
            carriers.add(f.name)
            if not (_takes_result(f) and _sets_cause(f)):
                found.append(
                    f"{module}:{f.name} launches an agent without naming a missing verdict's cause"
                )
        elif _takes_result(f) and _sets_cause(f):
            carriers.add(f.name)
    while True:
        more = {
            f.name
            for _, f in functions
            if f.name not in carriers
            and _takes_result(f)
            and any(
                isinstance(n, ast.Call)
                and _name(n.func) in carriers
                and _passes_result(n)
                and not settled
                for n, _, settled in _walk(f)
            )
        }
        if not more:
            break
        carriers |= more

    # Functions that hand a settled run back whole: their callers must read `.waiting` instead.
    returns_settled = {
        f.name
        for _, f in functions
        if any(
            isinstance(n, ast.Return)
            and isinstance(n.value, ast.Call)
            and _name(n.value.func) in SETTLE
            for n in ast.walk(f)
        )
    }
    for module, tree in trees.items():
        for node, f, settled in _walk(tree):
            where = f"{module}:{f.name if f else '<module>'}"
            if isinstance(node, ast.ExceptHandler) and node.type is not None:
                caught = {_name(n) for n in ast.walk(node.type)}
                if caught & {"TimeoutExpired", "AgentMemoryExceeded"}:
                    if f is not None and f.name in carriers:
                        if not _sets_cause(node):
                            found.append(
                                f"{where} handles a killed agent without naming the cause"
                            )
                    elif f is None or (module, f.name) not in NOT_AN_AGENT_RUN:
                        found.append(f"{where} handles TimeoutExpired itself")
            if not isinstance(node, ast.Call):
                continue
            called = _name(node.func)
            if called in carriers and not settled:
                handed_up = (
                    f is not None and f.name in carriers and _passes_result(node)
                )
                prosecutor = (
                    called == "prosecute_pr"
                    and f is not None
                    and (module, f.name) in PROSECUTOR_CALLERS
                )
                if not (handed_up or prosecutor):
                    found.append(
                        f"{where} calls {called}() outside no_verdict.settle()"
                    )
            if (
                called in SETTLE | returns_settled
                and f is not None
                and f.name not in returns_settled
                and not _reads_waiting(f, node)
            ):
                found.append(f"{where} does not read .waiting of its {called}() run")
    return found


def consumer_sources() -> dict[str, str]:
    return {
        str(path.relative_to(CONSUMER)): path.read_text()
        for path in sorted(CONSUMER.rglob("*.py"))
        if not path.name.startswith("test_") and path.name != "no_verdict.py"
    }


LAUNCHER = """
def run_x(workdir, result=None):
    try:
        run([exe, "-m", "consumer.runner", "x"])
    except subprocess.TimeoutExpired as e:
        result["cause"] = no_verdict.cause_of_kill(e)
"""


class NoVerdictGuardTest(unittest.TestCase):
    def test_every_agent_module_uses_the_shared_rule(self):
        self.assertEqual(violations(consumer_sources()), [])

    def test_every_listed_exception_still_exists(self):
        defined = {
            (module, node.name)
            for module, src in consumer_sources().items()
            for node in ast.walk(ast.parse(src))
            if isinstance(node, ast.FunctionDef)
        }
        self.assertEqual(
            set(NOT_AN_AGENT_RUN) | PROSECUTOR_CALLERS,
            (set(NOT_AN_AGENT_RUN) | PROSECUTOR_CALLERS) & defined,
        )

    def test_the_prosecutors_route_reaches_the_shared_rule(self):
        tree = ast.parse((CONSUMER / "decide.py").read_text())
        route = next(
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef) and n.name == "_no_progress"
        )
        self.assertIn(
            "after_no_verdict",
            {_name(n.func) for n in ast.walk(route) if isinstance(n, ast.Call)},
        )

    def test_it_accepts_a_settled_run(self):
        good = (
            LAUNCHER
            + """
def pipeline(item):
    settled = no_verdict.settle(item, "x", k, lambda timeout, result: run_x(w, result=result))
    if settled.waiting:
        return settled.waiting
"""
        )
        self.assertEqual(violations({"x.py": good}), [])

    def test_it_requires_a_waiting_read_for_each_run_assigned_to_the_same_name(self):
        run = '    settled = no_verdict.settle(item, "x", k, lambda timeout, result: run_x(w, result=result))\n'
        read = "    if settled.waiting:\n        return settled.waiting\n"
        head = LAUNCHER + "\ndef pipeline(item):\n"
        self.assertEqual(violations({"x.py": head + run + read + run + read}), [])
        for name, body in {
            "first unread": run + run + read,
            "second unread": run + read + run,
        }.items():
            with self.subTest(name):
                self.assertEqual(
                    violations({"x.py": head + body}),
                    ["x.py:pipeline does not read .waiting of its settle() run"],
                )

    def test_it_fails_when_rebases_second_pass_drops_its_waiting_read(self):
        source = (CONSUMER / "rebase.py").read_text()
        read = (
            "            if settled.waiting:\n                return settled.waiting\n"
        )
        self.assertEqual(source.count(read), 1)
        self.assertEqual(
            violations({**consumer_sources(), "rebase.py": source.replace(read, "")}),
            ["rebase.py:resolve_conflict does not read .waiting of its settle() run"],
        )

    def test_it_fails_on_each_way_of_routing_a_run_without_the_shared_rule(self):
        cases = {
            "launches an agent without naming": """
def run_x(workdir):
    run([exe, "-m", "consumer.runner", "x"])
""",
            "without naming the cause": LAUNCHER.replace(
                'result["cause"] = no_verdict.cause_of_kill(e)', "return None"
            )
            + """
def run_y(result=None):
    result["cause"] = 1
    try:
        pass
    except subprocess.TimeoutExpired:
        return None
""",
            "handles TimeoutExpired itself": """
def pipeline(item):
    try:
        go()
    except (OSError, subprocess.TimeoutExpired):
        transition(item, "needs-human")
""",
            "outside no_verdict.settle()": LAUNCHER
            + """
def pipeline(item):
    if run_x(w) is None:
        transition(item, "needs-human")
""",
            "does not read .waiting": LAUNCHER
            + """
def pipeline(item):
    settled = no_verdict.settle(item, "x", k, lambda timeout, result: run_x(w, result=result))
    transition(item, "needs-human")
""",
        }
        for expected, source in cases.items():
            with self.subTest(expected):
                found = violations({"x.py": source})
                self.assertTrue(any(expected in v for v in found), found)


if __name__ == "__main__":
    unittest.main()
