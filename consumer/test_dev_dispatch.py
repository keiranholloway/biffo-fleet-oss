"""The fleet dispatches a workflow the closer names, on dev only. A past loop:
"a human with write access has to dispatch [the workflow]" and "amend the done-when" were re-queued to an
implementer that can do neither."""
from __future__ import annotations

import base64
import json
import subprocess
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from consumer import run_item
from consumer._testing import no_decider
from consumer import closure, dev_dispatch, issue_state, waiting
from consumer.owner_comments import OwnerInput
from consumer.transition import Item

WORKFLOW = """name: Deploy Infra
on:
  workflow_dispatch:
    inputs:
      environment:
        type: choice
        default: dev
        options: [dev]
      plan_only:
        type: boolean
        default: 'false'
jobs:
  apply:
    runs-on: ubuntu-latest
    environment: dev
"""
BLOCK = "### Dev workflow dispatch\nRepo: o/infra\nWorkflow: deploy.yml\nInput: plan_only=false\n"
_PATCHES = [patch("consumer.transition._labels_of", return_value=set()),
            patch("consumer.poll.current_issue_labels", return_value={"ready"}),
            patch("consumer.budget.allow", return_value=True)]


def setUpModule():
    for p in _PATCHES:
        p.start()


def tearDownModule():
    for p in _PATCHES:
        p.stop()


class FakeGh:
    """The GitHub API as dev_dispatch sees it: a dev branch, the workflow file on it, its runs, and the dispatch."""

    def __init__(self, workflow=WORKFLOW, branches=("dev",), in_flight=False, path="deploy.yml"):
        self.workflow, self.branches, self.in_flight, self.path = workflow, branches, in_flight, path
        self.posted: list[dict] = []

    def __call__(self, args, repo, stdin=None):
        path = args[-1] if args[:2] == ["gh", "api"] and "-X" not in args else ""
        ok = lambda payload: subprocess.CompletedProcess(args, 0, json.dumps(payload), "")  # noqa: E731
        if "-X" in args and "POST" in args:
            self.posted.append({"path": args[args.index("POST") + 1], **json.loads(stdin)})
            return subprocess.CompletedProcess(args, 0, "", "")
        if "/branches/" in path:
            name = path.rsplit("/", 1)[1]
            return ok({"commit": {"sha": "a" * 40}}) if name in self.branches else subprocess.CompletedProcess(
                args, 1, "", "gh: Not Found (HTTP 404)")
        if "/contents/.github/workflows/" in path:
            if self.path not in path:
                return subprocess.CompletedProcess(args, 1, "", "gh: Not Found (HTTP 404)")
            return ok({"content": base64.b64encode(self.workflow.encode()).decode()})
        if "/runs?head_sha=" in path:
            return ok({"workflow_runs": [{"status": "in_progress"}] if self.in_flight else []})
        if "/runs?event=workflow_dispatch" in path:
            now = datetime.now(timezone.utc).isoformat()
            return ok({"workflow_runs": [{"created_at": now, "head_sha": "b" * 40}] if self.posted else []})
        return subprocess.CompletedProcess(args, 1, "", f"unexpected {args}")


def run_closer(text, gh, token="UNVERIFIED", enabled=("o/r", "o/infra")):
    with patch("consumer.closure.env_for"), patch("consumer.closure.install_dependencies"), \
         patch("consumer.closure.cleanup"), patch("consumer.closure.checkout_pr", return_value=Path("/tmp/w")), \
         patch("consumer.closure.owner_input", return_value=OwnerInput([], "")), \
         patch("consumer.closure.write_dispatch_status"), \
         patch("consumer.owner_comments.fetch_raw_comments", return_value=[]), \
         patch("consumer.closure.run_closure_check", return_value=(token, text)), \
         patch("consumer.repos.load_enabled_repos", return_value=set(enabled)), \
         patch("consumer.dev_dispatch._run", side_effect=gh), \
         patch("consumer.dev_dispatch._sleep"), \
         patch("consumer.verify.verify_live_issue", return_value="NONE: not run in this test"), \
         patch("consumer.waiting.wait_on", return_value=True) as wait, \
         patch("consumer.waiting.find_record", return_value=(None, None)), \
         patch("consumer.waiting.update_record", return_value=True), \
         patch("consumer.transition._write_issue", return_value=True) as state, \
         patch("consumer.closure.post_issue_comment") as comment:
        outcome = closure.check_issue_closure("o/r", 212, "t", "## Done when\n- [ ] infra applies on dev\n", "main")
    return outcome, wait, state, comment


class DispatchTest(unittest.TestCase):
    def test_a_dev_dispatch_fires_on_dev_with_its_inputs_and_records_the_wait(self):
        gh = FakeGh()
        outcome, wait, state, comment = run_closer(f"{BLOCK}\nVERDICT: UNVERIFIED", gh)
        self.assertEqual(gh.posted, [{"path": "repos/o/infra/actions/workflows/deploy.yml/dispatches",
                                      "ref": "dev", "inputs": {"plan_only": "false"}}])
        wait.assert_called_once()
        self.assertEqual(wait.call_args.args[:3], (Item("o/r", 212), [], waiting.DISPATCH_WAIT_REASON))
        # the run's own head, found after dispatching (dev may have moved since it was read)
        self.assertEqual(wait.call_args.kwargs["checks"], [("workflow_succeeded", ("o/infra", "deploy.yml", "b" * 40))])
        state.assert_not_called()  # wait_on owns the label: never needs-human, never ready
        self.assertIn("Dispatched on `dev`", comment.call_args.args[2])
        self.assertIn("waiting on it", outcome)

    def test_the_ref_is_always_dev_whatever_the_block_says(self):
        gh = FakeGh()
        run_closer(BLOCK + "Ref: main\nVERDICT: UNVERIFIED", gh)
        self.assertEqual(gh.posted[0]["ref"], "dev")

    def test_no_second_dispatch_while_a_run_is_in_flight(self):
        gh = FakeGh(in_flight=True)
        outcome, wait, state, _ = run_closer(f"{BLOCK}\nVERDICT: UNVERIFIED", gh)
        self.assertEqual(gh.posted, [])
        self.assertEqual(wait.call_args.kwargs["checks"], [("workflow_succeeded", ("o/infra", "deploy.yml", "a" * 40))])
        state.assert_not_called()


SCOUT_WORKFLOW = WORKFLOW.replace("name: Deploy Infra", "name: Founder scout on dev")


class PaidDispatchGateTest(unittest.TestCase):
    """A dispatched dev workflow that starts an agent run follows the paid-run conditions."""

    def run_paid(self, workflow=SCOUT_WORKFLOW, hold=None, undelivered=None, unreadable=False):
        gh = FakeGh(workflow=workflow)
        stack = [patch("consumer.verify.delivery_gate", return_value=undelivered),
                 patch("consumer.paid_gate._last_paid_run", return_value=None),
                 patch("consumer.waiting.wait_until", return_value=True),
                 patch("consumer.paid_gate._open_blockers", return_value=hold or [])]
        if unreadable:
            stack[1] = patch("consumer.paid_gate._last_paid_run", side_effect=RuntimeError("unreadable"))
        for p in stack:
            p.start()
        try:
            out, wait, state, _ = run_closer(f"{BLOCK}\nVERDICT: UNVERIFIED", gh)
        finally:
            for p in stack:
                p.stop()
        return out, gh, wait

    def test_an_open_blocker_holds_a_paid_dispatch(self):
        out, gh, wait = self.run_paid(hold=["o/r#225"])
        self.assertEqual(gh.posted, [])
        self.assertIn("o/r#225", out)
        self.assertTrue(out.startswith("NOT_CLOSE: WAITING"))
        wait.assert_not_called()

    def test_an_undelivered_change_holds_a_paid_dispatch(self):
        out, gh, _ = self.run_paid(undelivered="WAITING: not delivered")
        self.assertEqual(gh.posted, [])
        self.assertIn("not delivered", out)

    def test_an_unreadable_state_fails_closed_for_a_paid_dispatch(self):
        out, gh, _ = self.run_paid(unreadable=True)
        self.assertEqual(gh.posted, [])
        self.assertIn("could not be read", out)

    def test_a_workflow_that_is_not_paid_is_dispatched_regardless(self):
        out, gh, _ = self.run_paid(workflow=WORKFLOW, hold=["o/r#225"])
        self.assertEqual(len(gh.posted), 1)

    def test_a_newly_delivered_fix_allows_exactly_one_dispatch(self):
        out, gh, _ = self.run_paid()
        self.assertEqual(len(gh.posted), 1)
        self.assertIn("waiting on it", out)


@no_decider
class RefusalTest(unittest.TestCase):
    def refused(self, text, gh=None, enabled=("o/r", "o/infra"), why=""):
        gh = gh or FakeGh()
        outcome, wait, state, _ = run_closer(text + "\nVERDICT: UNVERIFIED", gh, enabled=enabled)
        self.assertEqual(gh.posted, [], "nothing may be dispatched")
        wait.assert_not_called()
        state.assert_called_once_with(Item("o/r", 212), issue_state.STATE_NEEDS_HUMAN)
        self.assertIn("dispatch was refused", outcome)
        return outcome

    def test_a_production_workflow_file_is_refused(self):
        self.refused(BLOCK.replace("deploy.yml", "deploy-prod.yml"), FakeGh(path="deploy-prod.yml"))

    def test_a_staging_input_value_is_refused(self):
        self.refused(BLOCK + "Input: environment=staging\n")

    def test_an_environment_input_that_is_not_dev_is_refused(self):
        self.refused(BLOCK, FakeGh(workflow=WORKFLOW.replace("default: dev", "default: qa")))

    def test_a_job_deploying_to_production_is_refused(self):
        self.refused(BLOCK, FakeGh(workflow=WORKFLOW.replace("environment: dev", "environment: production")))

    def test_a_workflow_named_for_production_is_refused(self):
        self.refused(BLOCK, FakeGh(workflow=WORKFLOW.replace("name: Deploy Infra", "name: Deploy Production")))

    def test_a_repo_with_no_dev_branch_is_refused(self):
        self.refused(BLOCK, FakeGh(branches=("main",)))

    def test_a_workflow_named_by_display_name_is_ambiguous_and_refused(self):
        self.refused(BLOCK.replace("Workflow: deploy.yml", "Workflow: Deploy Infra"))

    def test_an_undeclared_input_is_ambiguous_and_refused(self):
        self.refused(BLOCK + "Input: region=eu-west-1\n")

    def test_a_workflow_without_workflow_dispatch_is_refused(self):
        self.refused(BLOCK, FakeGh(workflow="name: CI\non:\n  push:\n    branches: [dev]\njobs: {}\n"))

    def test_a_repo_the_fleet_does_not_run_is_refused(self):
        self.refused(BLOCK, enabled=("o/r",))


class WaitOutcomeTest(unittest.TestCase):
    CHECK = ("workflow_succeeded", ("o/infra", "deploy.yml", "b" * 40))

    def recheck(self, met, failed):
        rec = {"targets": [], "checks": [self.CHECK], "reason": waiting.DISPATCH_WAIT_REASON}
        with patch("consumer.waiting.current_issue_view", return_value=(False, [waiting.STATE_WAITING])), \
             patch("consumer.waiting.find_record", return_value=(1, rec)), \
             patch("consumer.waiting.check_met", return_value=waiting.FAILED if failed else met), \
                          patch("consumer.waiting._clear"), \
             patch("consumer.waiting._write_record", return_value=True), \
             patch("consumer.waiting.transition", return_value=True), \
             patch("consumer.escalate.fail_on_fault", return_value=True) as fault, \
             patch("consumer.closure.recheck_closure", return_value="CLOSE: closed") as rerun:
            out = waiting.recheck(Item("o/r", 212))
        return out, fault, rerun

    def test_a_successful_run_reruns_the_closer(self):
        out, fault, rerun = self.recheck(True, False)
        rerun.assert_called_once_with("o/r", 212, trigger=run_item.MET_WAIT)
        fault.assert_not_called()

    def test_a_failed_run_goes_to_needs_human_naming_the_dispatch(self):
        out, fault, rerun = self.recheck(False, True)
        rerun.assert_not_called()
        fault.assert_called_once()
        self.assertIn("the fleet dispatched on dev", fault.call_args.args[3].detail)
        self.assertIn("failed in o/infra", fault.call_args.args[3].detail)  # the run's repo, not the issue's

    def test_a_run_still_going_keeps_waiting(self):
        out, fault, rerun = self.recheck(False, False)
        self.assertIn("still waiting", out)
        fault.assert_not_called()
        rerun.assert_not_called()


@no_decider
class WordingGapTest(unittest.TestCase):
    def test_a_wording_only_gap_does_not_requeue(self):
        text = "### Gaps\n- Amend the done-when -- edit the issue text to drop the dispatch step\nVERDICT: NOT_CLOSE"
        outcome, wait, state, _ = run_closer(text, FakeGh(), token="NOT_CLOSE")
        self.assertNotIn(((Item("o/r", 212), issue_state.STATE_READY),), [c.args for c in state.call_args_list])
        self.assertNotIn("re-queued", outcome)

    def test_repo_changes_mentioning_wording_still_requeue(self):
        from consumer.closure_gaps import is_verification_limit
        for t in ("Update the done-when check in the config file", "Rewrite wording in README.md",
                  "Fix the code; the done-when wording is stale -- in code",
                  "Rewrite the done-when parser", "Update the done-when check in the gate",
                  "Edit the done-when evaluator", "Amend the done-when handling for retries",
                  "Update the issue text parser", "Edit issue body handling to strip markers",
                  "Rewrite issue description generation", "Update issue body renderer in the poller",
                  "Update issue wording checks"):
            self.assertFalse(is_verification_limit(t), t)
        for t in ("Edit the issue text to drop the step", "Amend the done-when", "Amend the done-when \u2026",
                  "Update the done-when wording in this issue", "Rewrite the issue's done-when",
                  "Update the issue body", "Reword the issue description to drop the step",
                  "Edit issue text."):
            self.assertTrue(is_verification_limit(t), t)


if __name__ == "__main__":
    unittest.main()


TEMPLATE_DEPLOY_APP = (Path(__file__).parent / "fixtures" / "biffo_template_deploy_app.yml").read_text()
PINNED_STAGING = WORKFLOW.replace("environment: dev", "environment: staging")


class MultiEnvironmentWorkflowTest(unittest.TestCase):
    """Every Biffo deploy-app.yml has dev, staging and prod jobs in one file and picks the target
    with its `environment` input, so a job naming staging or prod is not by itself a refusal."""

    def check(self, workflow, inputs, path="deploy-app.yml"):
        d = dev_dispatch.Dispatch("o/infra", path, dict(inputs))
        with patch("consumer.repos.load_enabled_repos", return_value={"o/infra"}), \
             patch("consumer.dev_dispatch._run", side_effect=FakeGh(workflow=workflow, path=path)):
            return dev_dispatch.check_target(d)

    def test_the_real_template_deploy_app_is_accepted_for_dev(self):
        why, sha = self.check(TEMPLATE_DEPLOY_APP, {"environment": "dev"})
        self.assertIsNone(why)
        self.assertEqual(sha, "a" * 40)

    def test_the_real_template_deploy_app_is_refused_for_staging_and_prod(self):
        for target in ("staging", "prod"):
            why, _ = self.check(TEMPLATE_DEPLOY_APP, {"environment": target})
            self.assertIn("names staging or production", why)

    def test_an_unset_environment_input_is_refused(self):
        why, _ = self.check(TEMPLATE_DEPLOY_APP, {})
        self.assertIn("environment input", why)

    def test_a_single_job_workflow_pinned_to_staging_is_refused(self):
        why, _ = self.check(PINNED_STAGING, {}, path="deploy.yml")
        self.assertIn("staging environment", why)

    def test_a_staging_job_whose_condition_can_run_on_dev_is_refused(self):
        unknown = PINNED_STAGING.replace("    environment: staging\n",
                                         "    environment: staging\n    if: vars.DEPLOY_STAGING == 'true'\n")
        also_dev = PINNED_STAGING.replace("    environment: staging\n",
                                          "    environment: staging\n    if: github.ref == 'refs/heads/dev' || github.ref == 'refs/heads/staging'\n")
        garbled = PINNED_STAGING.replace("    environment: staging\n", "    environment: staging\n    if: ((github.ref ==\n")
        for workflow in (unknown, also_dev, garbled):
            why, _ = self.check(workflow, {}, path="deploy.yml")
            self.assertIn("staging environment", why or "")

    def test_a_staging_job_on_the_staging_ref_only_is_accepted(self):
        gated = PINNED_STAGING.replace("    environment: staging\n",
                                       "    environment: staging\n    if: github.ref == 'refs/heads/staging'\n")
        self.assertIsNone(self.check(gated, {}, path="deploy.yml")[0])


class PathFilterGlobTest(unittest.TestCase):
    """`**/` matches zero or more directories, as GitHub's filter syntax does."""

    def test_double_star_slash_matches_no_directory(self):
        for pattern, name in (("**/*.tf", "main.tf"), ("modules/**/*.tf", "modules/main.tf"),
                              ("**/README.md", "README.md"), ("**/docs/**", "docs/hello.md")):
            self.assertTrue(dev_dispatch._matches([pattern], name), (pattern, name))

    def test_double_star_slash_still_matches_directories(self):
        for pattern, name in (("**/*.tf", "a/b/main.tf"), ("modules/**/*.tf", "modules/x/y/main.tf"),
                              ("**/README.md", "a/README.md"), ("docs**/x.md", "docs/a/x.md")):
            self.assertTrue(dev_dispatch._matches([pattern], name), (pattern, name))

    def test_double_star_slash_keeps_the_directory_boundary(self):
        for pattern, name in (("**/README.md", "OLD-README.md"), ("modules/**/*.tf", "modulesmain.tf"),
                              ("modules/**/*.tf", "other/modules/main.tf"), ("docs**/x.md", "docsx.md")):
            self.assertFalse(dev_dispatch._matches([pattern], name), (pattern, name))

    def test_a_negated_pattern_takes_back_a_file_at_the_root(self):
        self.assertFalse(dev_dispatch._matches(["**", "!**/*.md"], "README.md"))

    def test_a_push_of_a_root_file_triggers_and_is_ignored_accordingly(self):
        self.assertTrue(dev_dispatch._push_runs({"paths": ["**/*.tf"]}, "dev", ["main.tf"]))
        self.assertFalse(dev_dispatch._push_runs({"paths-ignore": ["**/*.md"]}, "dev", ["README.md"]))


class FilterSyntaxTest(unittest.TestCase):
    """`[]`, `+`, `?` and `\\` follow GitHub's filter syntax."""

    def check(self, cases, expected):
        for pattern, name in cases:
            self.assertIs(dev_dispatch._matches([pattern], name), expected, (pattern, name))

    def test_ranges_and_repeats_match(self):
        self.check((("v[0-9]+.[0-9]+.[0-9]+", "v1.2.3"), ("v[0-9]+.[0-9]+.[0-9]+", "v10.20.30"),
                    ("v[0-9]*", "v1"), ("v[0-9]+.*", "v2.0"), ("releases/[0-9]+", "releases/10"),
                    ("**/*.[jt]s", "src/a.ts"), ("**/*.[jt]s", "a.js"), ("[CB]at", "Cat"),
                    ("[0-9a-f]+", "3fa"), ("[._-]x", "-x"), ("ab+c", "abbbc")), True)

    def test_ranges_and_repeats_do_not_match_more_than_github_does(self):
        self.check((("v[0-9]+.[0-9]+.[0-9]+", "v1.2"), ("v[0-9]*", "va"), ("releases/[0-9]+", "releases/"),
                    ("**/*.[jt]s", "src/a.cs"), ("[CB]at", "CBat"), ("ab+c", "ac"), ("[0-9]", "-")), False)

    def test_question_mark_is_zero_or_one_of_the_preceding_character(self):
        self.check((("*.jsx?", "page.js"), ("*.jsx?", "page.jsx"), ("v[0-9]?", "v"), ("v[0-9]?", "v1")), True)
        self.check((("*.jsx?", "page.jsxx"), ("*.jsx?", "page.jsa"), ("v[0-9]?", "v12"), ("a?", "ab")), False)

    def test_a_backslash_makes_the_next_character_literal(self):
        self.check(((r"a\+b", "a+b"), (r"a\?", "a?"), (r"\[x]", "[x]"), (r"a\*", "a*"), (r"\!x", "!x"),
                    (r"a\++", "a++")), True)
        self.check(((r"a\+b", "aab"), (r"a\*", "ab"), (r"\[x]", "x")), False)

    def test_syntax_with_nothing_to_act_on_is_literal(self):
        self.check((("+a", "+a"), ("a[", "a["), ("a[]", "a[]"), ("[9-0]", "9"), ("*+", "x+"), ("a+?", "a?")), True)

    def test_a_version_tag_filter_and_a_path_filter_trigger_a_push(self):
        self.assertTrue(dev_dispatch._push_runs({"branches": ["releases/[0-9]+"], "paths": ["*.jsx?"]},
                                                "releases/10", ["page.js"]))
