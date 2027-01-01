"""Every closer run records what triggered it (biffo-fleet#1559)."""
import ast
import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from consumer import closure, deploy_watch, fleet_metrics, no_verdict, run_item, usage
from consumer.test_fleet_metrics import NOW, MetricsCase, at
from consumer.transition import Item

CONSUMER = Path(__file__).parent
ENTRY_POINTS = {"check_issue_closure", "recheck_closure", "run_epic_closure", "run_counted_epic_closure",
                "_run_counted_closure"}
AGENT_RUN = "run_closure_check"  # takes no `trigger=`: it is called inside `with run_item.triggered_by(...)`


def untriggered(source: str) -> list[int]:
    """Lines of `source` that call, or hand on, a closure entry point without `trigger=`."""
    tree = ast.parse(source)

    def name(node) -> str:
        return getattr(node, "id", None) or getattr(node, "attr", None) or ""

    covered, bad = set(), []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        passed = any(k.arg == "trigger" for k in node.keywords)
        target = node.func
        if name(target) == "partial" and node.args and name(node.args[0]) in ENTRY_POINTS:
            target = node.args[0]
        if name(target) in ENTRY_POINTS:
            covered.add(target)
            if not passed:
                bad.append(node.lineno)
    # A reference that is not called here (a callback, an alias) would run without one.
    bad += [n.lineno for n in ast.walk(tree)
            if isinstance(n, (ast.Name, ast.Attribute)) and name(n) in ENTRY_POINTS and n not in covered]
    return sorted(bad)


def untagged_runs(source: str) -> list[int]:
    """Lines of `source` that use run_closure_check outside a `with ... triggered_by(...)` block."""
    tree = ast.parse(source)

    def name(node) -> str:
        return getattr(node, "id", None) or getattr(node, "attr", None) or ""

    covered = {id(n) for block in ast.walk(tree) if isinstance(block, ast.With)
               and any(isinstance(i.context_expr, ast.Call) and name(i.context_expr.func) == "triggered_by"
                       for i in block.items)
               for statement in block.body for n in ast.walk(statement)}
    return sorted(n.lineno for n in ast.walk(tree)
                  if isinstance(n, (ast.Name, ast.Attribute)) and name(n) == AGENT_RUN and id(n) not in covered)


class CallSiteTest(unittest.TestCase):
    def test_every_call_site_passes_a_trigger(self):
        found = {p.name: untriggered(p.read_text()) for p in CONSUMER.rglob("*.py") if not p.name.startswith("test_")}
        self.assertEqual({name: lines for name, lines in found.items() if lines}, {})

    def test_every_direct_closer_run_is_inside_a_trigger(self):
        found = {p.name: untagged_runs(p.read_text()) for p in CONSUMER.rglob("*.py") if not p.name.startswith("test_")}
        self.assertEqual({name: lines for name, lines in found.items() if lines}, {})

    def test_a_direct_closer_run_without_a_trigger_is_found(self):
        self.assertEqual(untagged_runs("settle(lambda: run_closure_check(w, b, r))"), [1])
        self.assertEqual(untagged_runs("with run_item.triggered_by(t):\n    run_closure_check(w, b, r)"), [])

    def test_each_call_site_names_the_right_trigger(self):
        expected = {
            "closure.py": ["MERGE", "trigger"],  # recheck_closure() hands its caller's on
            "later_green.py": ["LATER_GREEN"],
            # the completion check, the spent timed wait, and `trigger`: each function hands its caller's on
            "epic.py": ["EPIC_COMPLETION", "TIMED_RECHECK"] + ["trigger"] * 4,
            "implement.py": ["ALREADY_DONE"],
            "no_verdict.py": ["trigger"],  # the retried run's
            "owner_only.py": ["OWNER_ONLY"],
            "poll.py": ["OWNER_COMMENT"] * 2,
            "triage.py": ["LOOKS_DONE"],
            "verify.py": ["VERIFIER"] * 5,
            "waiting.py": ["MET_WAIT"] * 2 + ["TIMED_RECHECK"] * 2 + ["trigger"],  # `trigger`: met or timed, by the wait
        }
        found = {}
        for path in CONSUMER.glob("*.py"):
            if path.name.startswith("test_"):
                continue
            for node in ast.walk(ast.parse(path.read_text())):
                if not isinstance(node, ast.Call):
                    continue
                names = {getattr(n, "id", getattr(n, "attr", None)) for n in [node.func, *node.args[:1]]}
                if names & ENTRY_POINTS:
                    found.setdefault(path.name, []).extend(
                        getattr(k.value, "attr", getattr(k.value, "id", None))
                        for k in node.keywords if k.arg == "trigger")
        self.assertEqual({name: sorted(v) for name, v in found.items()}, {k: sorted(v) for k, v in expected.items()})

    def test_a_call_site_without_a_trigger_is_found(self):
        for source in ("check_issue_closure(r, 1, t, b, m)", "closure.recheck_closure(r, 1)",
                       "functools.partial(recheck_closure, r, 1)", "run(recheck_closure)"):
            with self.subTest(source):
                self.assertEqual(untriggered(source), [1])

    def test_every_trigger_is_used(self):
        text = "".join(p.read_text() for p in CONSUMER.glob("*.py")
                       if not p.name.startswith("test_") and p.name != "run_item.py")
        names = [n for n, v in vars(run_item).items() if isinstance(v, str) and v in run_item.TRIGGERS]
        self.assertEqual([n for n in names if f"run_item.{n}" not in text], [])


class TagTest(unittest.TestCase):
    def test_only_a_fixed_name_reaches_the_run_and_its_record(self):
        for trigger, expected in ((run_item.MET_WAIT, run_item.MET_WAIT), ("someone's title", None), (None, None)):
            env = {run_item.ENV_TRIGGER: "stale"}
            with run_item.triggered_by(trigger):
                run_item.tag_env(env, None, "id")
            self.assertEqual(env.get(run_item.ENV_TRIGGER), expected)
            with patch.dict(os.environ, env, clear=True):
                self.assertEqual(usage._unmeasured_record("closer", "/nowhere").get("trigger"), expected)

    def test_recheck_closure_passes_the_trigger_through(self):
        with patch("consumer.closure.fetch_issue", return_value={"title": "t", "body": "b"}), \
                patch("consumer.escalate._default_branch", return_value="main"), \
                patch("consumer.closure.check_issue_closure", return_value="ran") as check:
            closure.recheck_closure("o/r", 1, trigger=run_item.TIMED_RECHECK)
        self.assertEqual(check.call_args.kwargs["trigger"], run_item.TIMED_RECHECK)

    def test_both_diagnosis_runs_are_tagged(self):
        # The deploy and the CI diagnosis both run through run_deploy_diagnosis().
        seen = []

        def run(*args, **kwargs):
            seen.append(run_item.current_trigger())
            raise subprocess.TimeoutExpired("closer", 1)

        with patch("consumer.deploy_watch._run", run), patch("consumer.deploy_watch.agent_env_for", return_value={}), \
                patch("consumer.deploy_watch.cleanup"):
            deploy_watch.run_deploy_diagnosis(Path("/w"), "brief", "o/r", timeout=1)
        self.assertEqual(seen, [run_item.DEPLOY_DIAGNOSIS])
        self.assertIsNone(run_item.current_trigger())


class RetryTest(unittest.TestCase):
    def test_an_immediate_retry_keeps_the_trigger_and_records_it_for_a_later_one(self):
        no_verdict.reset()
        self.addCleanup(no_verdict.reset)
        seen, written = [], []

        def launch(timeout, result):
            seen.append(run_item.current_trigger())
            return ("CLOSE", "x") if len(seen) > 1 else (None, "")

        with patch("consumer.waiting.find_record", return_value=(None, None)), \
                patch("consumer.waiting.update_record", side_effect=lambda item, **k: written.append(k) or True), \
                patch("consumer.no_verdict.read_inputs", return_value=None), \
                patch("consumer.no_verdict.fleet_events.run"), run_item.triggered_by(run_item.OWNER_COMMENT):
            no_verdict.settle(Item("o/r", 1), "closer", "k", launch)
        self.assertEqual(seen, [run_item.OWNER_COMMENT] * 2)
        self.assertEqual(written[0]["no_verdict"]["closer"]["trigger"], run_item.OWNER_COMMENT)

    def test_a_retry_after_its_gap_closes_keeps_the_trigger(self):
        from consumer.capability_gap import FLEET_REPO

        record = {"targets": [[FLEET_REPO, 9]],
                  "no_verdict": {"closer": {"gap": 9, "resume": no_verdict.RESUME_CLOSER,
                                            "trigger": run_item.LATER_GREEN}}}
        with patch("consumer.no_verdict._set_resume", return_value=True), \
                patch("consumer.closure.recheck_closure", return_value="ran") as closer:
            no_verdict.resume_step(Item("o/r", 1), record, epic=False)()
        closer.assert_called_once_with("o/r", 1, trigger=run_item.LATER_GREEN)


class EpicTriggerTest(unittest.TestCase):
    def test_the_counted_epic_closer_and_its_retry_get_the_callers_trigger(self):
        from consumer import epic

        def route(item, agent, cause, key, retry):
            retry()
            return no_verdict.Routed(no_verdict.RETRY, no_verdict.RETRIED)

        causes = ["timed out", None]

        def closer(repo, number, *, trigger):
            closure._WATCHED.get().cause = causes.pop(0)
            return "CLOSE: closed"

        with patch("consumer.waiting.find_record", return_value=(None, None)), \
                patch("consumer.epic._gate_closer", return_value=("k", "")), \
                patch("consumer.no_verdict.run_timeout", return_value=1), \
                patch("consumer.no_verdict.forget"), \
                patch("consumer.no_verdict.after_no_verdict", route), \
                patch("consumer.closure.recheck_closure", side_effect=closer) as run:
            epic.run_counted_epic_closure("o/r", 5, trigger=run_item.OWNER_COMMENT)
        self.assertEqual([c.kwargs["trigger"] for c in run.call_args_list], [run_item.OWNER_COMMENT] * 2)


class MetricsTest(MetricsCase):
    def test_closer_runs_and_cost_are_totalled_by_trigger_and_old_records_are_unknown(self):
        def line(**extra):
            return json.dumps(json.loads(self.usage_line(1, **extra.pop("run", {}))) | extra)

        self.write_usage(line(trigger=run_item.MET_WAIT), line(trigger=run_item.MET_WAIT, run={"cost": 0.25}),
                         line(), line(trigger="a private title"),
                         line(trigger=run_item.MET_WAIT, run={"agent": "triage"}))
        bucket = self.bucket(fleet_metrics.build(NOW), at(1).replace(minute=0, second=0, microsecond=0))
        self.assertEqual(bucket["closer_triggers"], {"met_wait": {"runs": 2, "cost_usd": 0.75},
                                                     "unknown": {"runs": 2, "cost_usd": 1.0}})


if __name__ == "__main__":
    unittest.main()
