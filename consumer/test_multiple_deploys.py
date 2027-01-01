"""delivered() in a repo with separate app and infrastructure deploys: every active deploy workflow whose push filter
for the base branch matches the change has to succeed."""

import base64
import json
import unittest
from unittest.mock import patch

from consumer import (
    checks,
    config,
    deploy_gate,
    fail_predates_deploy,
    live_instances,
    waiting,
)
from consumer.reads import COULD_NOT_READ

SHA = "a" * 40
APP, INFRA = "deploy-app.yml", "deploy-infra.yml"
OK = {"ok": True, "evidence": "success"}
PENDING = {"ok": False, "evidence": "still running"}
FAILED = {"ok": False, "evidence": "failure", "failed": True}


def doc(text):
    return {"content": base64.b64encode(text.encode()).decode()}


def on_push(*paths):
    return doc(
        f"on:\n  push:\n    branches: [{config.get().base_branch}]\n    paths: {json.dumps(list(paths))}\n"
    )


class Base(unittest.TestCase):
    def setUp(self):
        self.files = ["modules/compute/main.tf"]
        self.docs = {
            APP: on_push("services/**", "modules/plugins/**"),
            INFRA: on_push("infra/**", "modules/**"),
        }
        self.runs = {APP: OK, INFRA: OK}
        self.listed = [APP, INFRA]
        self.skips = set()
        for p in (
            patch("consumer.checks._read_file", return_value=("absent", None)),
            patch(
                "consumer.deploy_gate.deploy_workflows",
                side_effect=lambda r: self.listed,
            ),
            patch(
                "consumer.deploy_gate.only_skips",
                side_effect=lambda r, w: w in self.skips,
            ),
            patch(
                "consumer.dev_dispatch._first_parent_files",
                side_effect=lambda r, s: ("p", self.files),
            ),
            patch(
                "consumer.dev_dispatch._get_json",
                side_effect=lambda r, path: self.docs[
                    path.split("/")[-1].split("?")[0]
                ],
            ),
            patch(
                "consumer.checks.workflow_succeeded",
                side_effect=lambda r, w, s: self.runs[w],
            ),
        ):
            p.start()
            self.addCleanup(p.stop)

    def delivered(self):
        return checks.delivered("o/app", SHA)


class DeliveredTest(Base):
    def test_an_infrastructure_only_change_follows_its_own_deploy(self):
        for run, met, failed in (
            (PENDING, False, False),
            (FAILED, False, True),
            (OK, True, False),
        ):
            with self.subTest(run=run):
                self.runs = {APP: OK, INFRA: run}
                res = self.delivered()
                self.assertEqual((res["ok"], bool(res.get("failed"))), (met, failed))

    def test_a_change_matching_both_needs_both(self):
        self.files = ["modules/plugins/x/main.tf"]
        for app, infra in (
            (OK, PENDING),
            (PENDING, OK),
            (OK, FAILED),
            (FAILED, PENDING),
        ):
            with self.subTest(app=app, infra=infra):
                self.runs = {APP: app, INFRA: infra}
                self.assertFalse(self.delivered()["ok"])
        self.assertEqual(self.delivered()["failed_workflows"], {"o/app": [APP]})
        self.runs = {APP: OK, INFRA: OK}
        self.assertTrue(self.delivered()["ok"])

    def test_a_change_matching_neither_is_met_at_merge(self):
        self.files, self.runs = ["docs/a.md"], {APP: FAILED, INFRA: PENDING}
        res = self.delivered()
        self.assertTrue(res["ok"])
        self.assertIn("at merge", res["evidence"])

    def test_planned_dispatched_skipped_and_absent_workflows_hold_nothing(self):
        self.runs = {APP: OK, INFRA: FAILED}
        for other in (
            doc("on: pull_request\n"),
            doc("on: workflow_dispatch\n"),
            None,
            doc("on:\n  push:\n    branches: [elsewhere]\n"),
        ):
            with self.subTest(other=other):
                self.docs[INFRA] = other
                self.assertTrue(self.delivered()["ok"])
        self.docs[INFRA], self.skips = on_push("modules/**"), {INFRA}
        self.assertTrue(self.delivered()["ok"])

    def test_a_chain_from_ci_counts_and_one_from_a_deploy_does_not(self):
        self.files, self.runs = ["modules/plugins/x/main.tf"], {APP: OK, INFRA: FAILED}
        for upstream, met in (("CI", False), ("Deploy Application", True)):
            with (
                self.subTest(upstream=upstream),
                patch(
                    "consumer.checks.list_workflows", return_value=[("ci.yml", "CI")]
                ),
                patch(
                    "consumer.dev_dispatch._workflow_doc", return_value={"on": "push"}
                ),
            ):
                self.docs[INFRA] = doc(
                    f"on:\n  workflow_run:\n    workflows: [{upstream}]\n"
                )
                self.assertEqual(self.delivered()["ok"], met)

    def test_what_cannot_be_read_is_never_delivered(self):
        self.files = ["docs/a.md"]
        for broken in (COULD_NOT_READ, doc("on: [unclosed"), {"content": ""}):
            with self.subTest(broken=broken):
                self.docs[INFRA] = broken
                res = self.delivered()
                self.assertFalse(res["ok"])
                self.assertTrue(res["evidence"].startswith("error:"))
        self.docs = {
            APP: None,
            INFRA: None,
        }  # no base branch to read: not "nothing deploys"
        self.assertFalse(self.delivered()["ok"])
        with patch(
            "consumer.dev_dispatch._first_parent_files",
            return_value=(COULD_NOT_READ, None),
        ):
            self.assertFalse(self.delivered()["ok"])
        self.listed = COULD_NOT_READ
        self.assertFalse(self.delivered()["ok"])

    def test_an_unreadable_run_is_never_delivered(self):
        self.files = ["modules/plugins/x/main.tf"]
        self.runs = {APP: OK, INFRA: {"ok": False, "evidence": "error: gh error"}}
        res = self.delivered()
        self.assertFalse(res["ok"])
        self.assertTrue(res["evidence"].startswith("error:"))

    def test_one_deploy_workflow_is_judged_as_before(self):
        self.listed, self.files = [APP], ["docs/a.md"]
        with (
            patch("consumer.dev_dispatch.will_run", return_value=True),
            patch(
                "consumer.dev_dispatch._first_parent_files",
                side_effect=AssertionError("filters read"),
            ),
        ):
            for run, met in ((PENDING, False), (FAILED, False), (OK, True)):
                self.runs = {APP: run}
                self.assertEqual(self.delivered()["ok"], met)


class PluginTest(Base):
    def test_a_vendoring_instance_is_judged_by_each_of_its_deploys(self):
        def read(repo, path, ref=None):
            if path == "biffo.plugin.json":
                return (
                    ("ok", '{"name": "scout"}')
                    if repo == "o/biffo-plugin-scout"
                    else ("absent", None)
                )
            return "ok", json.dumps({"sha": SHA})

        self.runs = {APP: OK, INFRA: FAILED}
        with (
            patch("consumer.checks._read_file", side_effect=read),
            patch(
                "consumer.repos.load_enabled_repos",
                return_value=frozenset({"o/platform"}),
            ),
            patch("consumer.checks._last_commit_touching", return_value="d" * 40),
        ):
            res = checks.delivered("o/biffo-plugin-scout", SHA)
        self.assertTrue(res["failed"])
        self.assertEqual(res["failed_workflows"], {"o/platform": [INFRA]})


class TrackedTest(Base):
    def tracked(self, *names):
        issues = [
            {
                "number": n,
                "body": f"Workflow: {w}\nBranch: {config.get().base_branch}\n",
            }
            for n, w in enumerate(names, 7)
        ]
        with (
            patch(
                "consumer.checks.list_workflows",
                return_value=[
                    (APP, "Deploy Application"),
                    (INFRA, "Deploy Infrastructure"),
                ],
            ),
            patch(
                "consumer.deploy_watch.open_deploy_failure_issues", return_value=issues
            ),
            patch("consumer.waiting.reaches", return_value=False),
            patch("consumer.intake.may_work_issue", return_value=True),
        ):
            return deploy_gate.tracked_by(waiting.Item("o/app", 5), "o/app", SHA)

    def test_the_issue_must_be_on_the_workflow_that_failed(self):
        self.runs = {APP: OK, INFRA: FAILED}
        self.assertEqual(self.tracked("Deploy Application"), "")
        self.assertEqual(self.tracked("Deploy Infrastructure"), "o/app#7")

    def test_each_failed_workflow_needs_its_issue(self):
        self.files, self.runs = (
            ["modules/plugins/x/main.tf"],
            {APP: FAILED, INFRA: FAILED},
        )
        self.assertEqual(self.tracked("Deploy Infrastructure"), "")
        self.assertEqual(
            self.tracked("Deploy Infrastructure", "Deploy Application"),
            "o/app#8, o/app#7",
        )


class ListingTest(unittest.TestCase):
    def listing(self, skipped):
        def gh_json(repo, args):
            if "/runs?" in args[1]:
                done = "skipped" if args[1].split("/")[-2] in skipped else "success"
                return {
                    "workflow_runs": [{"conclusion": done}]
                    * deploy_gate.NEVER_DEPLOYED_RUNS
                }
            return {
                "workflows": [
                    {
                        "state": "active",
                        "name": "pages-build-deployment",
                        "path": "dynamic/pages/pages-build-deployment",
                    }
                ]
                + [
                    {
                        "state": "active",
                        "name": "Deploy",
                        "path": f".github/workflows/{f}",
                    }
                    for f in (APP, INFRA)
                ]
            }

        with (
            patch("consumer.extensions.never_deploys", return_value=False),
            patch("consumer.waiting._gh_json", side_effect=gh_json),
        ):
            return deploy_gate.deploy_workflows("o/app")

    def test_every_deploy_workflow_is_listed_and_one_that_skips_does_not_stop_the_others(
        self,
    ):
        self.assertEqual(self.listing(set()), [APP, INFRA])
        self.assertEqual(self.listing({APP}), [APP, INFRA])
        self.assertEqual(self.listing({APP, INFRA, "pages-build-deployment"}), [])


class OtherReadersTest(Base):
    def test_a_fail_predates_the_deploy_that_runs_for_the_fix(self):
        def gh_json(repo, args):
            self.assertIn(INFRA, args[1])  # the app deploy never runs for this fix
            return {
                "workflow_runs": [
                    {"created_at": "2031-01-02", "updated_at": "2031-01-03"}
                ]
            }

        with (
            patch(
                "consumer.fail_predates_deploy._record_time", return_value="2031-01-04"
            ),
            patch(
                "consumer.fail_predates_deploy._merged_at",
                return_value=("2031-01-01", SHA),
            ),
            patch("consumer.waiting._gh_json", side_effect=gh_json),
        ):
            self.assertIsNone(fail_predates_deploy.predates_deploy("o/app", 5, "dev"))

    def test_a_deploy_success_hides_no_other_deploys_failure(self):
        runs = [
            {
                "name": "Deploy Application",
                "status": "completed",
                "conclusion": "success",
            },
            {
                "name": "Deploy Infrastructure",
                "status": "completed",
                "conclusion": "failure",
            },
        ]
        with (
            patch("consumer.live_instances._run") as run,
            patch("consumer.live_instances.env_for"),
        ):
            run.return_value.returncode, run.return_value.stdout = 0, json.dumps(runs)
            self.assertEqual(
                live_instances._latest_deploy_conclusion("o/app"), "failure"
            )


if __name__ == "__main__":
    unittest.main()
