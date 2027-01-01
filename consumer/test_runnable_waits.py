"""Workflow YAML is read with PyYAML, and a `workflow_succeeded` wait is only kept on a workflow that will run for its
sha. A dispatch was refused as "no workflow_dispatch trigger" although the file reads
`on:\n  workflow_dispatch: {}`; it and three other items waited on runs that could never start."""
from __future__ import annotations

import base64
import json
import subprocess
import unittest
from unittest.mock import patch

from consumer import dev_dispatch, waiting
from consumer.transition import Item

SHA = "c" * 40
DEV_HEAD = "a" * 40
RUN_HEAD = "b" * 40


class Gh:
    """The API dev_dispatch reads: the workflow file, runs per sha, the commit's changed files, and the dispatch."""

    def __init__(self, workflow: str, files=("README.md",), runs_at_sha=(), file="verify.yml"):
        self.workflow, self.files, self.runs_at_sha, self.file = workflow, list(files), list(runs_at_sha), file
        self.posted: list[str] = []

    def __call__(self, args, repo, stdin=None):
        ok = lambda payload: subprocess.CompletedProcess(args, 0, json.dumps(payload), "")  # noqa: E731
        if "-X" in args and "POST" in args:
            self.posted.append(args[args.index("POST") + 1])
            return subprocess.CompletedProcess(args, 0, "", "")
        path = args[-1]
        if path.endswith(f"/runs?head_sha={SHA}&per_page=5"):
            return ok({"workflow_runs": self.runs_at_sha})
        if "/runs?head_sha=" in path:
            return ok({"workflow_runs": []})
        if "/runs?event=workflow_dispatch" in path:
            from datetime import datetime, timezone

            return ok({"workflow_runs": [{"created_at": datetime.now(timezone.utc).isoformat(), "head_sha": RUN_HEAD}]
                       if self.posted else []})
        if path == f"repos/o/r/actions/workflows/{self.file}":
            return ok({"state": "active"})
        if path == "repos/o/r":
            return ok({"default_branch": "dev"})
        if "/branches/dev" in path:
            return ok({"commit": {"sha": DEV_HEAD}})
        if f"/contents/.github/workflows/{self.file}" in path:
            return ok({"content": base64.b64encode(self.workflow.encode()).decode()})
        if path == f"repos/o/r/commits/{SHA}":
            return ok({"parents": [{"sha": "p" * 40}]})
        if "/compare/" in path:
            return ok({"files": [{"filename": f} for f in self.files]})
        return subprocess.CompletedProcess(args, 1, "", f"unexpected {args}")


def decide(gh: Gh, workflow="verify.yml"):
    dev_dispatch._decided.clear()
    with patch("consumer.dev_dispatch._run", side_effect=gh), patch("consumer.dev_dispatch._sleep"), \
         patch("consumer.repos.load_enabled_repos", return_value={"o/r"}):
        return dev_dispatch.runnable(("workflow_succeeded", ("o/r", workflow, SHA)))


class ParserTest(unittest.TestCase):
    def inputs(self, text):
        return dev_dispatch._dispatch_inputs(dev_dispatch.read_workflow(text))

    def test_empty_flow_mapping_is_a_workflow_dispatch_trigger(self):  # a real file
        self.assertEqual(self.inputs("on:\n  workflow_dispatch: {}\n"), {})

    def test_a_bare_string_trigger(self):
        self.assertEqual(self.inputs("on: workflow_dispatch\n"), {})

    def test_a_list_of_triggers(self):
        doc = dev_dispatch.read_workflow("on: [push, workflow_dispatch]\n")
        self.assertEqual(set(dev_dispatch.triggers(doc)), {"push", "workflow_dispatch"})
        self.assertEqual(dev_dispatch._dispatch_inputs(doc), {})

    def test_flow_style_inputs(self):
        got = self.inputs("on:\n  workflow_dispatch:\n    inputs: {env: {type: choice, default: dev}, n: {required: true}}\n")
        self.assertEqual(got, {"env": {"type": "choice", "default": "dev", "required": False},
                               "n": {"type": "", "default": "", "required": True}})

    def test_no_workflow_dispatch_is_none(self):
        self.assertIsNone(self.inputs("on:\n  push:\n    branches: [dev]\n"))

    def test_invalid_yaml_is_not_a_workflow(self):
        self.assertIsNone(dev_dispatch.read_workflow("on: [push\n"))

    def test_empty_flow_mapping_workflow_passes_check_target(self):
        gh = Gh("name: Verify ideation E2E\non:\n  workflow_dispatch: {}\njobs:\n  e2e:\n    runs-on: x\n")
        with patch("consumer.dev_dispatch._run", side_effect=gh), \
             patch("consumer.repos.load_enabled_repos", return_value={"o/r"}):
            self.assertEqual(dev_dispatch.check_target(dev_dispatch.Dispatch("o/r", "verify.yml")), (None, DEV_HEAD))


class RunnableTest(unittest.TestCase):
    def test_a_dispatch_only_workflow_is_dispatched_and_the_wait_moves_to_its_run(self):
        gh = Gh("on:\n  workflow_dispatch: {}\n")
        outcome, check, _ = decide(gh)
        self.assertEqual(outcome, dev_dispatch.MOVED)
        self.assertEqual(check, ("workflow_succeeded", ("o/r", "verify.yml", RUN_HEAD)))
        self.assertEqual(gh.posted, ["repos/o/r/actions/workflows/verify.yml/dispatches"])

    def test_a_path_filtered_push_the_commit_missed_is_refused_even_when_dispatchable(self):
        # publish-registry runs on a push that changes biffo.plugin.json. A dispatched run
        # re-sent the unchanged manifest, so the change still never reached dev: it is refused, never dispatched.
        gh = Gh("on:\n  push:\n    branches: [dev]\n    paths: [biffo.plugin.json]\n  workflow_dispatch:\n")
        outcome, check, why = decide(gh)
        self.assertEqual((outcome, check), (dev_dispatch.REFUSED, None))
        self.assertIn("trigger filter", why)
        self.assertEqual(gh.posted, [])

    def test_a_path_filtered_push_the_commit_missed_with_no_dispatch_is_refused(self):
        gh = Gh("on:\n  push:\n    branches: [dev]\n    paths: ['apps/**', 'services/**']\n")
        outcome, check, why = decide(gh)
        self.assertEqual((outcome, check), (dev_dispatch.REFUSED, None))
        self.assertIn("trigger filter", why)
        self.assertEqual(gh.posted, [])

    def test_a_push_whose_paths_match_is_waited_on_as_today(self):
        gh = Gh("on:\n  push:\n    branches: [dev]\n    paths: ['apps/**']\n  workflow_dispatch:\n",
                files=["apps/web/page.tsx"])
        self.assertEqual(decide(gh), (dev_dispatch.KEEP, ("workflow_succeeded", ("o/r", "verify.yml", SHA)), ""))
        self.assertEqual(gh.posted, [])

    def test_an_existing_run_at_the_sha_is_kept_whatever_the_triggers(self):
        gh = Gh("on:\n  workflow_dispatch: {}\n", runs_at_sha=[{"conclusion": "failure"}])
        self.assertEqual(decide(gh)[0], dev_dispatch.KEEP)
        self.assertEqual(gh.posted, [])

    def test_unparseable_triggers_are_waited_on_as_today(self):
        gh = Gh("on: [push\n")
        self.assertEqual(decide(gh)[0], dev_dispatch.KEEP)

    def test_a_chained_workflow_runs_when_its_upstream_does(self):
        gh = Gh("on:\n  workflow_run:\n    workflows: [Deploy]\n    types: [completed]\n", files=["apps/x"])
        upstream = "on:\n  push:\n    branches: [dev]\n    paths: ['apps/**']\n"

        def run(args, repo, stdin=None):
            if args[-1].startswith("repos/o/r/contents/.github/workflows/deploy.yml"):
                return subprocess.CompletedProcess(args, 0, json.dumps(
                    {"content": base64.b64encode(upstream.encode()).decode()}), "")
            return gh(args, repo, stdin)

        with patch("consumer.checks.list_workflows", return_value=[("deploy.yml", "Deploy")]):
            self.assertEqual(decide(run)[0], dev_dispatch.KEEP)

    def test_another_primitive_is_untouched(self):
        self.assertEqual(dev_dispatch.runnable(("issue_closed", ("o/r#1",))),
                         (dev_dispatch.KEEP, ("issue_closed", ("o/r#1",)), ""))

DOCS = "d" * 40      # a docs-only commit
ANC = "e" * 40       # its nearest ancestor the deploy filter matches
OLDER = "f" * 40
DEPLOY = "on:\n  push:\n    branches: [dev]\n    paths: ['apps/**']\n"


class AncestorGh(Gh):
    """DOCS (README.md) <- ANC (apps/a.py) <- OLDER (apps/b.py), on dev."""

    def __call__(self, args, repo, stdin=None):
        path = args[-1]
        ok = lambda payload: subprocess.CompletedProcess(args, 0, json.dumps(payload), "")  # noqa: E731
        parents = {DOCS: ANC, ANC: OLDER}
        for commit, parent in parents.items():
            if path == f"repos/o/r/commits/{commit}":
                return ok({"parents": [{"sha": parent}]})
        if path == f"repos/o/r/commits/{OLDER}":
            return ok({"parents": [{"sha": "0" * 40}]})
        if path == f"repos/o/r/commits/{'0' * 40}":  # the root commit: the walk's history ends here
            return ok({"parents": []})
        if path == f"repos/o/r/compare/{DOCS}...dev":
            return ok({"status": "identical"})
        if path == f"repos/o/r/compare/{ANC}...{DOCS}":
            return ok({"files": [{"filename": "docs/ADR/0001.md"}]})
        if path == f"repos/o/r/compare/{OLDER}...{ANC}":
            return ok({"files": [{"filename": "apps/a.py"}]})
        if path == f"repos/o/r/compare/{'0' * 40}...{OLDER}":
            return ok({"files": [{"filename": "apps/b.py"}]})
        if "/runs?head_sha=" in path:
            return ok({"workflow_runs": []})
        return super().__call__(args, repo, stdin)


def decide_docs(gh, workflow="deploy-app.yml"):
    dev_dispatch._decided.clear()
    with patch("consumer.dev_dispatch._run", side_effect=gh), patch("consumer.dev_dispatch._sleep"), \
         patch("consumer.repos.load_enabled_repos", return_value={"o/r"}):
        return dev_dispatch.runnable(("workflow_succeeded", ("o/r", workflow, DOCS)))


class AncestorSubstitutionTest(unittest.TestCase):
    """A docs-only merge's deploy wait is a wait on the newest ancestor the filter matches."""

    def test_the_wait_moves_to_the_nearest_matching_ancestor_and_names_it(self):
        outcome, check, why = decide_docs(AncestorGh(DEPLOY, file="deploy-app.yml"))
        self.assertEqual(outcome, dev_dispatch.MOVED)
        self.assertEqual(check, ("workflow_succeeded", ("o/r", "deploy-app.yml", ANC)))
        self.assertIn(ANC[:10], why)

    def test_a_staging_deploy_is_still_refused(self):
        gh = AncestorGh(DEPLOY, file="deploy-staging.yml")
        outcome, check, _ = decide_docs(gh, "deploy-staging.yml")
        self.assertEqual((outcome, check), (dev_dispatch.REFUSED, None))

    def test_a_multi_environment_deploy_workflow_is_still_substituted(self):
        jobs = ("jobs:\n  dev:\n    environment: dev\n  staging:\n    environment: staging\n"
                "  prod:\n    environment:\n      name: production\n")
        outcome, check, _ = decide_docs(AncestorGh(DEPLOY + jobs, file="deploy-app.yml"))
        self.assertEqual(outcome, dev_dispatch.MOVED)
        self.assertEqual(check, ("workflow_succeeded", ("o/r", "deploy-app.yml", ANC)))

    def test_a_sha_is_on_the_default_branch_when_that_branch_is_ahead_of_it(self):
        """GitHub's compare of `<sha>...<branch>` says where the branch is: `ahead` once more has merged after it."""
        for status, outcome in (("ahead", dev_dispatch.MOVED), ("behind", dev_dispatch.REFUSED),
                                ("diverged", dev_dispatch.REFUSED)):
            class Placed(AncestorGh):
                def __call__(self, args, repo, stdin=None, status=status):
                    if args[-1] == f"repos/o/r/compare/{DOCS}...dev":
                        return subprocess.CompletedProcess(args, 0, json.dumps({"status": status}), "")
                    return super().__call__(args, repo, stdin)

            with self.subTest(status=status):
                self.assertEqual(decide_docs(Placed(DEPLOY, file="deploy-app.yml"))[0], outcome)

    def test_no_matching_ancestor_is_refused(self):
        gh = AncestorGh("on:\n  push:\n    branches: [dev]\n    paths: ['nothing/**']\n", file="deploy-app.yml")
        self.assertEqual(decide_docs(gh)[0], dev_dispatch.REFUSED)

    def _wait(self, conclusion):
        from consumer import checks

        run = {"conclusion": conclusion, "status": "completed", "head_branch": "dev", "head_sha": ANC}

        def gh(args, repo, env=None):
            path = args[-1] if "--jq" not in args else args[-3]
            out = lambda payload: subprocess.CompletedProcess(args, 0, json.dumps(payload), "")  # noqa: E731
            if "/runs?head_sha=" in path:
                return out({"workflow_runs": [run] if f"head_sha={ANC}" in path else []})
            if "/runs?branch=dev" in path:
                return out({"workflow_runs": [run]})
            if "--jq" in args:
                return subprocess.CompletedProcess(args, 0, "active\n", "")
            return subprocess.CompletedProcess(args, 1, "", "unexpected")

        with patch("consumer.checks._gh", side_effect=gh):
            return checks.workflow_succeeded("o/r", "deploy-app.yml", ANC)

    def test_a_successful_run_at_the_ancestor_meets_the_wait(self):
        self.assertTrue(self._wait("success")["ok"])

    def test_a_failed_run_at_the_ancestor_fails_the_wait(self):
        res = self._wait("failure")
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("failed"))


class ExistingWaitTest(unittest.TestCase):
    """The check pass (recheck) applies it to waits recorded before the fleet checked."""

    def rec(self):
        return {"targets": [], "reason": waiting.CLOSER_PENDING_REASON,
                "checks": [("workflow_succeeded", ("o/r", "verify.yml", SHA))]}

    def test_an_unrunnable_wait_moves_to_the_dispatched_run(self):
        moved = ("workflow_succeeded", ("o/r", "verify.yml", RUN_HEAD))
        with patch("consumer.dev_dispatch.runnable", return_value=(dev_dispatch.MOVED, moved, "dispatched")), \
             patch("consumer.waiting.find_record", return_value=(7, self.rec())), \
             patch("consumer.waiting._write_record", return_value=True) as write:
            out = waiting._retarget_unrunnable(Item("o/r", 212), self.rec(), self.rec()["checks"])
        self.assertIn("dispatched, now waiting on", out)
        (_, _, targets, reason), extras = write.call_args
        self.assertEqual(reason, waiting.DISPATCH_WAIT_REASON)
        self.assertEqual(extras["checks"], [moved])

    def test_a_wait_that_can_never_run_goes_to_needs_human(self):
        with patch("consumer.dev_dispatch.runnable", return_value=(dev_dispatch.REFUSED, None, "never runs")), \
             patch("consumer.waiting._refuse") as refuse, patch("consumer.waiting._clear") as clear:
            out = waiting._retarget_unrunnable(Item("o/r", 212), self.rec(), self.rec()["checks"])
        self.assertEqual(out, "needs-human: never runs")
        refuse.assert_called_once()
        clear.assert_called_once()

    def test_a_runnable_wait_is_left_alone(self):
        keep = self.rec()["checks"][0]
        with patch("consumer.dev_dispatch.runnable", return_value=(dev_dispatch.KEEP, keep, "")), \
             patch("consumer.waiting._write_record") as write:
            self.assertEqual(waiting._retarget_unrunnable(Item("o/r", 212), self.rec(), [keep]), "")
        write.assert_not_called()


if __name__ == "__main__":
    unittest.main()
