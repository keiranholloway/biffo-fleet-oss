"""#1165 (the #997 class): a delivery, deploy, paid-run or release read that FAILS is never acted on as an answer. It is
COULD_NOT_READ, "error:" evidence, a deferral (pool.RecordUnread) or KEEP, never "no workflow" (so "delivered at merge"),
"delivered", "green", "matches" or "no previous run"."""
from __future__ import annotations

import dataclasses
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from consumer import checks, config, deploy_gate, dev_dispatch, paid_gate, pool, release_cut, verify
from consumer.extensions.biffo import template_delivery
from consumer.reads import COULD_NOT_READ
from consumer.test_delivered import INSTANCE, PLUGIN, PROV, SHA, ok, pending
from consumer.test_release_cut import HEAD, REPO, Gh

REPO_ = "o/app"  # (REPO, from test_release_cut, is the release repo)
PAID = "a founder scout run on dev reaches the ranking step"
UNREAD = subprocess.CompletedProcess([], 1, "", "HTTP 502")


class Cfg(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = dataclasses.replace(config.get(), state_dir=Path(self.tmp.name), template_repo="o/template",
                                  fleet_repo="o/fleet", local_deploy_clones={})
        p = patch("consumer.checks.config.get", return_value=cfg)
        p.start()
        self.addCleanup(p.stop)
        dev_dispatch._decided.clear()


def api(table):
    """dev_dispatch._api_json over `table` {path: payload}; a path not in it is a failed read (None)."""
    return lambda repo, path: table.get(path)


def error_evidence(result) -> bool:
    return not result["ok"] and result["evidence"].startswith("error:") and not result.get("failed")


def defers(fn) -> bool:
    try:
        fn()
    except pool.RecordUnread:
        return True
    return False


class FailedReadTable(Cfg):
    """Each fixed reader or caller, given a read that failed, answers "could not read" in its own way."""

    def test_each_reader_and_caller_never_takes_a_failed_read_for_an_answer(self):
        cases = {}

        # 2. deploy_gate.deploy_workflow: an unreadable listing is COULD_NOT_READ, not "has none"
        def deploy_workflow():
            with patch("consumer.extensions.never_deploys", return_value=False), \
                 patch("consumer.waiting._gh_json", return_value=None):
                return deploy_gate.deploy_workflow(REPO_) is COULD_NOT_READ
        cases["deploy_workflow: unreadable listing"] = deploy_workflow

        def deploy_workflow_none():  # the listing read, with none in it: still None, "has none"
            with patch("consumer.extensions.never_deploys", return_value=False), \
                 patch("consumer.waiting._gh_json", return_value={"workflows": []}):
                return deploy_gate.deploy_workflow(REPO_) is None
        cases["deploy_workflow: an empty listing stays None"] = deploy_workflow_none

        # 2. checks._delivery_path / delivered: "error:" evidence, never "delivered at merge"
        def delivered_instance_root():
            with patch("consumer.checks._read_file", return_value=("absent", None)), \
                 patch("consumer.deploy_gate.deploy_workflows", return_value=COULD_NOT_READ):
                res = checks.delivered(REPO_, SHA)
            return error_evidence(res) and "at merge" not in res["evidence"]
        cases["delivered: deploy workflows unreadable"] = delivered_instance_root

        def delivery_path():
            with patch("consumer.checks._read_file", return_value=("absent", None)), \
                 patch("consumer.deploy_gate.deploy_workflows", return_value=COULD_NOT_READ):
                return checks.delivery_path(REPO_) == "error"
        cases["delivery_path: deploy workflows unreadable"] = delivery_path

        # 2. checks._delivered_plugin: an instance whose deploy workflows are unreadable
        def delivered_plugin():
            prov = json.dumps({"origin": f"https://github.com/{PLUGIN}", "sha": SHA})

            def read(repo, path, ref=None):
                if repo == PLUGIN:
                    return "ok", '{"name": "scout"}'
                return ("ok", prov) if (repo == INSTANCE and path == PROV) else ("absent", None)

            with patch("consumer.checks._read_file", side_effect=read), \
                 patch("consumer.repos.load_enabled_repos", return_value=frozenset({PLUGIN, INSTANCE})), \
                 patch("consumer.checks._last_commit_touching", return_value="d" * 40), \
                 patch("consumer.deploy_gate.deploy_workflows", return_value=COULD_NOT_READ):
                return error_evidence(checks.delivered(PLUGIN, SHA))
        cases["delivered (plugin): an instance's workflows unreadable"] = delivered_plugin

        # 2. template_delivery.delivery_route
        def route():
            with patch("consumer.repos.load_enabled_repos", return_value={"o/template", "o/platform"}), \
                 patch("consumer.extensions.biffo.core_wait._core_version", return_value="0.4.0"), \
                 patch("consumer.extensions.biffo.core_wait._is_template", side_effect=lambda r: r == "o/template"), \
                 patch("consumer.deploy_gate.deploy_workflows", return_value=COULD_NOT_READ):
                return template_delivery.delivery_route("o/template", 5, "") is COULD_NOT_READ
        cases["delivery_route: an instance's workflows unreadable"] = route

        # 2. deploy_gate.wait_for_deploy and delivery_step
        def wait_for_deploy():
            pr = {"number": 9, "body": "Refs #5", "merge_commit_sha": SHA, "base": {"ref": "dev"}, "head": {"ref": "x"}}
            with patch("consumer.deploy_gate.fetch_issue", return_value={"body": "## Done when\n- [ ] works live on dev\n"}), \
                 patch("consumer.verify.fetch_raw_comments", return_value=[]), \
                 patch("consumer.self_verify.is_fleet_repo", return_value=False), \
                 patch("consumer.deploy_gate.deploy_workflows", return_value=COULD_NOT_READ), \
                 patch("consumer.waiting.wait_on") as wait:
                return defers(lambda: deploy_gate.wait_for_deploy(REPO_, pr)) and not wait.called
        cases["wait_for_deploy: workflows unreadable defers"] = wait_for_deploy

        def wait_for_delivery():
            with patch("consumer.extensions.delivery_route", return_value=COULD_NOT_READ):
                return defers(lambda: deploy_gate._wait_for_delivery("o/template", 1, 2, "dev", SHA))
        cases["_wait_for_delivery: route unreadable defers"] = wait_for_delivery

        def delivery_step():
            item = deploy_gate.Item("o/template", 1)
            with patch("consumer.extensions.delivery_route", return_value=COULD_NOT_READ), \
                 patch("consumer.waiting.update_record") as update:
                out = deploy_gate.delivery_step(item, {}, (2, "dev"))
            return out is not None and "could not be read" in out and not update.called
        cases["delivery_step: route unreadable is still a wait"] = delivery_step

        # 3. dev_dispatch._deploy_matching_ancestor: COULD_NOT_READ for each failing read of the walk
        good = {"repos/o/app": {"default_branch": "dev"},
                "repos/o/app/contents/.github/workflows/d.yml?ref=dev": {"content": _b64("on:\n  push:\n    paths: ['a/**']\n")},
                f"repos/o/app/compare/{SHA}...dev": {"status": "identical"},
                f"repos/o/app/commits/{SHA}": {"parents": [{"sha": "p" * 40}]},
                f"repos/o/app/commits/{'p' * 40}": {"parents": [{"sha": "q" * 40}]},
                f"repos/o/app/compare/{'p' * 40}...{SHA}": {"files": [{"filename": "docs/x"}]},
                f"repos/o/app/compare/{'q' * 40}...{'p' * 40}": {"files": [{"filename": "docs/y"}]},
                f"repos/o/app/commits/{'q' * 40}": {"parents": []}}  # the root: nothing before it
        events = {"push": {"paths": ["a/**"]}}

        def ancestor(drop):
            table = {k: v for k, v in good.items() if k != drop}
            with patch("consumer.dev_dispatch._api_json", side_effect=api(table)), \
                 patch("consumer.dev_dispatch._file_of", return_value="d.yml"):
                return dev_dispatch._deploy_matching_ancestor(REPO_, "d.yml", SHA, events)
        cases["_deploy_matching_ancestor: a walk to the root with no match is None"] = lambda: ancestor(None) is None
        for drop in good:
            if drop.endswith(f"compare/{'p' * 40}...{SHA}"):  # the walk does not use this one's files
                continue
            cases[f"_deploy_matching_ancestor: {drop[len('repos/o/app/'):][:45]} unreadable"] = (
                lambda drop=drop: ancestor(drop) is COULD_NOT_READ)

        # 3. checks._delivered_instance: unreadable triggers or ancestors are "error:", never "delivered at merge"
        def instance_triggers():
            with patch("consumer.checks.workflow_succeeded", return_value=pending()), \
                 patch("consumer.dev_dispatch.will_run", return_value=False), \
                 patch("consumer.dev_dispatch._trigger_events", return_value=None):
                res = checks._delivered_instance(REPO_, SHA, "L", "d.yml")
            return error_evidence(res) and "at merge" not in res["evidence"]
        cases["_delivered_instance: triggers unreadable"] = instance_triggers

        def instance_ancestor():
            with patch("consumer.checks.workflow_succeeded", return_value=pending()), \
                 patch("consumer.dev_dispatch.will_run", return_value=False), \
                 patch("consumer.dev_dispatch._trigger_events", return_value=events), \
                 patch("consumer.dev_dispatch._deploy_matching_ancestor", return_value=COULD_NOT_READ):
                res = checks._delivered_instance(REPO_, SHA, "L", "d.yml")
            return error_evidence(res) and "at merge" not in res["evidence"]
        cases["_delivered_instance: ancestor unreadable"] = instance_ancestor

        def instance_none_is_delivered():  # a genuine "no ancestor matches" is still delivered at merge
            with patch("consumer.checks.workflow_succeeded", return_value=pending()), \
                 patch("consumer.dev_dispatch.will_run", return_value=False), \
                 patch("consumer.dev_dispatch._trigger_events", return_value=events), \
                 patch("consumer.dev_dispatch._deploy_matching_ancestor", return_value=None):
                return checks._delivered_instance(REPO_, SHA, "L", "d.yml")["ok"]
        cases["_delivered_instance: no ancestor matches stays delivered at merge"] = instance_none_is_delivered

        # 3. dev_dispatch.runnable: KEEP, never REFUSED or a dispatch
        def runnable(**patches):
            dev_dispatch._decided.clear()
            with patch("consumer.dev_dispatch.will_run", return_value=False), \
                 patch("consumer.dev_dispatch.dispatch") as dispatch, \
                 patch("consumer.dev_dispatch.check_target", return_value=(None, "h" * 40)) as target:
                with patch.multiple("consumer.dev_dispatch", **patches):
                    out = dev_dispatch.runnable(("workflow_succeeded", (REPO_, "d.yml", SHA)))
            return out[0] == dev_dispatch.KEEP and not dispatch.called and not target.called, out
        cases["runnable: triggers unreadable is KEEP"] = lambda: runnable(
            _trigger_events=MagicMock(return_value=None), _disabled=MagicMock(return_value=False))[0]
        cases["runnable: state unreadable is KEEP"] = lambda: runnable(
            _trigger_events=MagicMock(return_value=events), _disabled=MagicMock(return_value=COULD_NOT_READ))[0]
        cases["runnable: ancestor unreadable is KEEP"] = lambda: runnable(
            _trigger_events=MagicMock(return_value={"push": {"paths": ["a/**"]}}),
            _disabled=MagicMock(return_value=False),
            _deploy_matching_ancestor=MagicMock(return_value=COULD_NOT_READ))[0]

        def runnable_unread_is_not_remembered():
            ok_, _ = runnable(_trigger_events=MagicMock(return_value=None), _disabled=MagicMock(return_value=False))
            return ok_ and not dev_dispatch._decided
        cases["runnable: an unreadable KEEP is not remembered"] = runnable_unread_is_not_remembered

        def disabled_unread():
            with patch("consumer.dev_dispatch._file_of", return_value="d.yml"), \
                 patch("consumer.dev_dispatch._api_json", return_value=None):
                return dev_dispatch._disabled(REPO_, "d.yml") is COULD_NOT_READ
        cases["_disabled: unreadable state"] = disabled_unread

        # 4. paid_gate
        def last_run():
            with patch("consumer.owner_comments.fetch_raw_comments", return_value=None):
                return paid_gate._last_paid_run(REPO_, 5) is COULD_NOT_READ
        cases["_last_paid_run: unreadable comments"] = last_run

        def hold():
            with patch("consumer.owner_comments.fetch_raw_comments", return_value=None):
                return (paid_gate.hold_reason(REPO_, 5, fail_closed=True) == paid_gate.UNREADABLE
                        and paid_gate.hold_reason(REPO_, 5) is None)
        cases["hold_reason: unreadable last run is the unreadable state"] = hold

        def fingerprint():
            with patch("consumer.waiting._merged_referencing_pr_commits", return_value=[SHA]), \
                 patch("consumer.checks.delivered", return_value=pending("error: delivered(o/app, aaaa): unread")):
                try:
                    paid_gate.fingerprint(REPO_, 5)
                except RuntimeError:
                    return True
            return False
        cases["fingerprint: error evidence raises"] = fingerprint

        def fingerprint_safe():
            with patch("consumer.paid_gate.fingerprint", side_effect=RuntimeError("unread")):
                return defers(lambda: paid_gate.fingerprint_safe(REPO_, 5))
        cases["fingerprint_safe: unreadable defers, never ''"] = fingerprint_safe
        cases["run_marker: an empty fingerprint writes no marker"] = lambda: paid_gate.run_marker("", "x") == ""

        # 1. verify.delivery_gate
        def delivery_gate():
            with patch("consumer.waiting._merged_referencing_pr_commits", return_value=[SHA]), \
                 patch("consumer.self_verify.is_fleet_repo", return_value=False), \
                 patch("consumer.checks.delivered", return_value=pending("error: could not read")), \
                 patch("consumer.waiting.wait_on") as wait:
                return defers(lambda: verify.delivery_gate(REPO_, 5)) and not wait.called
        cases["delivery_gate: error evidence defers, runs nothing"] = delivery_gate

        def delivery_gate_pending_still_waits():
            with patch("consumer.waiting._merged_referencing_pr_commits", return_value=[SHA]), \
                 patch("consumer.self_verify.is_fleet_repo", return_value=False), \
                 patch("consumer.checks.delivered", return_value=pending("not yet")), \
                 patch("consumer.waiting.wait_on", return_value=True) as wait:
                out = verify.delivery_gate(REPO_, 5)
            return out.startswith("WAITING") and wait.called
        cases["delivery_gate: a plain not-yet still waits"] = delivery_gate_pending_still_waits

        # 6. checks._tag_push_workflows
        def tag_push():
            listing = subprocess.CompletedProcess([], 0, json.dumps([{"name": "publish.yml"}]), "")
            with patch("consumer.checks._gh", return_value=listing), \
                 patch("consumer.dev_dispatch._workflow_doc", return_value=None):
                return checks._tag_push_workflows(REPO_, "v1.0.0") is None
        cases["_tag_push_workflows: an unreadable workflow is cannot-tell"] = tag_push

        failed = [name for name, case in cases.items() if case() is not True]
        self.assertEqual(failed, [])


def _b64(text):
    import base64
    return base64.b64encode(text.encode()).decode()


class UnreadableDeployWorkflowIsNotDeliveredAtMerge(Cfg):
    def test_delivered_is_unknown_and_the_wait_defers(self):
        with patch("consumer.checks._read_file", return_value=("absent", None)), \
             patch("consumer.extensions.never_deploys", return_value=False), \
             patch("consumer.waiting._gh_json", return_value=None):
            res = checks.delivered(REPO_, SHA)
        self.assertTrue(error_evidence(res), res)
        self.assertNotIn("delivered at merge", res["evidence"])


class PaidGateUnreadableRunsNothing(Cfg):
    def test_gate_defers_and_verify_live_issue_starts_no_agent(self):
        with patch("consumer.owner_comments.fetch_raw_comments", return_value=None), \
             patch("consumer.verify.delivery_gate", return_value=None), \
             patch("consumer.verify.checkout_pr") as checkout, \
             patch("consumer.verify.run_verifier") as run, \
             patch("consumer.waiting.wait_until") as wait:
            with self.assertRaises(pool.RecordUnread):
                verify.verify_live_issue(REPO_, 5, "t", "", "dev", fallback_items=[PAID])
        checkout.assert_not_called()
        run.assert_not_called()
        wait.assert_not_called()

    def test_a_read_only_item_needs_no_gate_state(self):
        with patch("consumer.owner_comments.fetch_raw_comments", return_value=None):
            self.assertEqual(paid_gate.gate(REPO_, 5, ["GET /api/v1/roles returns 200"]),
                             (["GET /api/v1/roles returns 200"], None, ""))

    def test_an_unreadable_fingerprint_starts_no_paid_run(self):
        with patch("consumer.owner_comments.fetch_raw_comments", return_value=[]), \
             patch("consumer.waiting.open_waits", return_value=[]), \
             patch("consumer.verify.delivery_gate", return_value=None), \
             patch("consumer.paid_gate.fingerprint", side_effect=RuntimeError("unread")), \
             patch("consumer.verify.checkout_pr") as checkout, \
             patch("consumer.verify.run_verifier") as run:
            with self.assertRaises(pool.RecordUnread):
                verify.verify_live_issue(REPO_, 5, "t", "", "dev", fallback_items=[PAID])
        checkout.assert_not_called()
        run.assert_not_called()


class FailingGh(Gh):
    """test_release_cut's Gh, where a GET of a path containing `fail` is a failed read (not a 404)."""

    def __init__(self, fail, **kw):
        super().__init__(**kw)
        self.fail = fail

    def run(self, args, repo, stdin=None):
        if self.fail in args[-1] and "POST" not in args:
            return subprocess.CompletedProcess(args, 1, "", "HTTP 502")
        return super().run(args, repo, stdin)


class ReleaseCutUnreadable(unittest.TestCase):
    def ensure(self, gh):
        with patch("consumer.dev_dispatch._run", side_effect=gh.run), \
             patch("consumer.repos.load_enabled_repos", return_value={REPO}):
            release_cut._cut.clear()
            return release_cut.ensure(("release_published", (REPO, "v1.2.0")))

    def test_a_guard_read_that_fails_cuts_nothing_and_is_not_refused(self):
        for fail in ("contents/package.json", f"commits/{HEAD}/status", f"commits/{HEAD}/check-runs",
                     "/tags?per_page", f"/branches/dev", "git/ref/tags/", ".github/workflows?ref=", "/releases?per_page"):
            with self.subTest(fail=fail):
                # a status read is only reached once CI is green, and one that is "pending" with no total: give it one
                gh = FailingGh(fail, statuses={"total_count": 1, "state": "success"})
                outcome = self.ensure(gh)
                self.assertEqual(outcome, (release_cut.KEEP, ""))
                self.assertEqual(gh.posted, [])

    def test_a_missing_package_json_is_still_absent_and_the_cut_goes_ahead(self):
        gh = Gh(files={"pyproject.toml": '[project]\nversion = "1.2.0"\n'})
        self.assertEqual(self.ensure(gh)[0], release_cut.CUT)

    def test_a_wrong_version_is_still_refused(self):
        gh = Gh(files={"package.json": json.dumps({"version": "1.1.1"})})
        self.assertEqual(self.ensure(gh)[0], release_cut.REFUSED)

    def test_the_readers_distinguish_a_missing_file_from_a_failed_read(self):
        with patch("consumer.dev_dispatch._run", side_effect=Gh().run):
            self.assertIsNone(release_cut._file(REPO, "nothing.json", HEAD))
        with patch("consumer.dev_dispatch._run", side_effect=FailingGh("contents/").run):
            self.assertIs(release_cut._file(REPO, "package.json", HEAD), COULD_NOT_READ)
            self.assertEqual(release_cut.version_mismatch(REPO, HEAD, "1.2.0"), release_cut.UNREAD)
        with patch("consumer.dev_dispatch._run", side_effect=FailingGh("git/ref/tags/").run):
            self.assertIs(release_cut._exists(REPO, "v1.2.0"), COULD_NOT_READ)
        with patch("consumer.dev_dispatch._run", side_effect=Gh().run):
            self.assertIs(release_cut._exists(REPO, "v1.2.0"), False)

    def test_no_fall_back_to_the_default_branch_when_the_base_branch_read_fails(self):
        gh = FailingGh("/branches/dev", default="main", branches=("dev",))
        with patch("consumer.dev_dispatch._run", side_effect=gh.run):
            self.assertIs(release_cut.integration_branch(REPO), COULD_NOT_READ)


if __name__ == "__main__":
    unittest.main()
