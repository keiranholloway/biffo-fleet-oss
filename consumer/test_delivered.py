"""checks.delivered(repo, sha): when is a merged change running where the repo's code runs; and the closer and live
verifier never run a live check (or a paid run) while it is not."""
import dataclasses
import io
import json
import subprocess
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

from consumer import checks, closure, config
from consumer.test_needs_human import R
from consumer.test_verification_outcomes import CloserBase

SHA = "a" * 40
LATER = "b" * 40
OLDER = "c" * 40
PLUGIN = "o/biffo-plugin-scout"
INSTANCE = "o/platform"
PROV = "services/scout/.biffo-plugin-provenance.json"
WORKDIR = Path("workdir")
APP_USER = {"login": "biffo-fleet[bot]", "type": "Bot"}


def ok(evidence="x"):
    return {"ok": True, "evidence": evidence}


def pending(evidence="not yet"):
    return {"ok": False, "evidence": evidence}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = dataclasses.replace(config.get(), state_dir=Path(self.tmp.name), template_repo="o/template",
                                       fleet_repo="o/fleet", local_deploy_clones={})
        p = patch("consumer.checks.config.get", return_value=self.cfg)
        p.start()
        self.addCleanup(p.stop)


class InstanceTest(Base):
    def delivered(self, deploy):
        with patch("consumer.checks._read_file", return_value=("absent", None)), \
             patch("consumer.deploy_gate.deploy_workflows", return_value=["deploy.yml"]), \
             patch("consumer.checks.workflow_succeeded", return_value=deploy), \
             patch("consumer.dev_dispatch.will_run", return_value=True):
            return checks.delivered("o/app", SHA)

    def test_a_deploy_success_at_a_containing_commit_is_met(self):
        self.assertTrue(self.delivered(ok("met by the later successful run at bbbb, which contains it"))["ok"])

    def test_a_deploy_not_yet_succeeded_is_not_met(self):
        r = self.delivered(pending())
        self.assertFalse(r["ok"])
        self.assertFalse(r.get("failed"))

    def test_a_failed_deploy_is_failed(self):
        self.assertTrue(self.delivered({**pending("failure"), "failed": True}).get("failed"))

    def test_a_change_with_nothing_to_deploy_does_not_fail_with_an_earlier_deploy(self):
        def deploy(repo, workflow, sha):
            return pending() if sha == SHA else {**pending("failure"), "failed": True}

        with patch("consumer.checks._read_file", return_value=("absent", None)), \
             patch("consumer.deploy_gate.deploy_workflows", return_value=["deploy.yml"]), \
             patch("consumer.checks.workflow_succeeded", side_effect=deploy), \
             patch("consumer.dev_dispatch.will_run", return_value=False), \
             patch("consumer.dev_dispatch._trigger_events", return_value={"push": {}}), \
             patch("consumer.dev_dispatch._deploy_matching_ancestor", return_value="b" * 40):
            self.assertTrue(checks.delivered("o/app", SHA)["ok"])

    def test_no_running_system_is_met_at_merge(self):
        with patch("consumer.checks._read_file", return_value=("absent", None)), \
             patch("consumer.deploy_gate.deploy_workflows", return_value=[]):
            r = checks.delivered("o/lib", SHA)
        self.assertTrue(r["ok"])
        self.assertIn("at merge", r["evidence"])


class PluginTest(Base):
    def delivered(self, vendored_sha, deploy, contains=True):
        prov = json.dumps({"origin": f"https://github.com/{PLUGIN}", "sha": vendored_sha})

        def read(repo, path, ref=None):
            if repo == PLUGIN:
                return "ok", '{"name": "scout"}'
            if repo == INSTANCE and path == PROV:
                return "ok", prov
            return "absent", None

        with patch("consumer.checks._read_file", side_effect=read), \
             patch("consumer.repos.load_enabled_repos", return_value=frozenset({PLUGIN, INSTANCE, "o/other"})), \
             patch("consumer.checks._compare", return_value=contains), \
             patch("consumer.checks._last_commit_touching", return_value="d" * 40), \
             patch("consumer.deploy_gate.deploy_workflows", return_value=["deploy.yml"]), \
             patch("consumer.checks.workflow_succeeded", return_value=deploy), \
             patch("consumer.checks._gh", return_value=MagicMock(returncode=0, stdout="", stderr="")) as gh:
            r = checks.delivered(PLUGIN, SHA)
            again = checks.delivered(PLUGIN, SHA)
        return r, again, gh

    @staticmethod
    def resyncs(gh):
        return [c for c in gh.call_args_list if c.args[0][:2] == ["workflow", "run"]]

    def test_vendored_at_an_older_sha_is_not_met_and_one_resync_is_dispatched(self):
        r, again, gh = self.delivered(OLDER, ok(), contains=False)
        self.assertFalse(r["ok"])
        self.assertFalse(again["ok"])
        runs = self.resyncs(gh)
        self.assertEqual(len(runs), 1)  # at most once per plugin sha
        self.assertEqual(runs[0].args[0], ["workflow", "run", checks.RESYNC_WORKFLOW, "--repo", "o/template"])

    def test_a_failed_dispatch_is_not_recorded_so_the_next_recheck_retries(self):
        def gh_call(args, repo=None, *a, **k):  # the issue listing is read (none open); the dispatch fails
            if args[:2] == ["workflow", "run"]:
                return MagicMock(returncode=1, stdout="", stderr="x")
            return MagicMock(returncode=0, stdout="[]", stderr="")

        with patch("consumer.checks._gh", side_effect=gh_call) as gh:
            checks._start_resync(PLUGIN, SHA, [INSTANCE], ["scout"])
            checks._start_resync(PLUGIN, SHA, [INSTANCE], ["scout"])
        self.assertEqual(len(self.resyncs(gh)), 2)
        with patch("consumer.checks._gh", return_value=MagicMock(returncode=0, stdout="", stderr="")) as gh:
            checks._start_resync(PLUGIN, SHA, [INSTANCE], ["scout"])
            checks._start_resync(PLUGIN, SHA, [INSTANCE], ["scout"])
        self.assertEqual(len(self.resyncs(gh)), 1)

    def test_a_raised_dispatch_clears_the_record_and_reraises(self):
        def gh_call(args, repo=None, *a, **k):
            if args[:2] == ["workflow", "run"]:
                raise OSError("no gh")
            return MagicMock(returncode=0, stdout="[]", stderr="")

        with patch("consumer.checks._gh", side_effect=gh_call) as gh:
            with self.assertRaises(OSError):
                checks._start_resync(PLUGIN, SHA, [INSTANCE], ["scout"])
        self.assertEqual(len(self.resyncs(gh)), 1)
        with patch("consumer.checks._gh", return_value=MagicMock(returncode=0, stdout="", stderr="")) as gh:
            checks._start_resync(PLUGIN, SHA, [INSTANCE], ["scout"])
        self.assertEqual(len(self.resyncs(gh)), 1)

    def test_an_open_resync_issue_means_no_dispatch(self):
        issues = json.dumps([{"title": "plugin staleness: scout is behind", "number": 3, "user": APP_USER}])
        real = MagicMock(returncode=0, stdout=issues, stderr="")
        with patch("consumer.checks._open_resync_issue", wraps=checks._open_resync_issue):
            prov = json.dumps({"origin": f"https://github.com/{PLUGIN}", "sha": OLDER})

            def read(repo, path, ref=None):
                if repo == PLUGIN:
                    return "ok", '{"name": "scout"}'
                return ("ok", prov) if repo == INSTANCE and path == PROV else ("absent", None)

            with patch("consumer.checks._read_file", side_effect=read), \
                 patch("consumer.repos.load_enabled_repos", return_value=frozenset({PLUGIN, INSTANCE})), \
                 patch("consumer.checks._compare", return_value=False), \
                 patch("consumer.checks._gh", return_value=real) as gh:
                r = checks.delivered(PLUGIN, SHA)
        self.assertFalse(r["ok"])
        self.assertEqual(self.resyncs(gh), [])

    def _resync_with_issue(self, issue):
        real = MagicMock(returncode=0, stdout=json.dumps([{**issue, "user": APP_USER}]), stderr="")
        with patch("consumer.checks._gh", return_value=real) as gh, \
             patch("consumer.checks._compare", return_value=False):
            checks._start_resync(PLUGIN, SHA, [INSTANCE], ["scout"])
        return gh

    def test_a_waiting_issue_for_an_older_commit_does_not_suppress_the_dispatch(self):
        gh = self._resync_with_issue({"title": f"Resync scout plugin at {OLDER[:7]} into platform",
                                      "labels": [{"name": "waiting"}]})
        self.assertEqual(len(self.resyncs(gh)), 1)

    def test_an_issue_naming_an_older_commit_does_not_suppress_the_dispatch(self):
        gh = self._resync_with_issue({"title": f"Resync scout plugin at {OLDER[:7]}", "labels": [{"name": "ready"}]})
        self.assertEqual(len(self.resyncs(gh)), 1)

    def test_a_ready_staleness_issue_with_no_named_commit_still_suppresses(self):
        gh = self._resync_with_issue({"title": "plugin staleness: scout", "labels": [{"name": "ready"}]})
        self.assertEqual(self.resyncs(gh), [])

    def test_vendored_at_a_containing_sha_with_a_deploy_success_is_met(self):
        r, _, gh = self.delivered(LATER, ok())
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.resyncs(gh), [])

    def test_vendored_but_not_deployed_is_not_met_and_starts_no_resync(self):
        r, _, gh = self.delivered(LATER, pending())
        self.assertFalse(r["ok"])
        self.assertEqual(self.resyncs(gh), [])

    def test_a_failed_instance_deploy_is_failed(self):
        r, _, _ = self.delivered(LATER, {**pending("failure"), "failed": True})
        self.assertTrue(r.get("failed"))


class NonPluginTest(Base):
    def test_a_non_plugin_repo_never_dispatches(self):
        with patch("consumer.checks._read_file", return_value=("absent", None)), \
             patch("consumer.deploy_gate.deploy_workflows", return_value=["deploy.yml"]), \
             patch("consumer.checks.workflow_succeeded", return_value=pending()), \
             patch("consumer.dev_dispatch.will_run", return_value=True), \
             patch("consumer.checks._gh", return_value=MagicMock(returncode=0, stdout="", stderr="")) as gh:
            checks.delivered("o/app", SHA)
        self.assertEqual([c for c in gh.call_args_list if c.args[0][:2] == ["workflow", "run"]], [])


class ReconcileTest(PluginTest):
    MANIFEST = '{"name": "scout", "reconcile": {"status_url": "https://x/reconcile"}}'

    def run_with(self, manifest, reported, contains=True):
        prov = json.dumps({"origin": f"https://github.com/{PLUGIN}", "sha": LATER})

        def read(repo, path, ref=None):
            if repo == PLUGIN:
                return "ok", manifest
            if repo == INSTANCE and path == PROV:
                return "ok", prov
            return "absent", None

        with patch("consumer.checks._read_file", side_effect=read), \
             patch("consumer.repos.load_enabled_repos", return_value=frozenset({PLUGIN, INSTANCE})), \
             patch("consumer.checks._compare", return_value=contains), \
             patch("consumer.checks._last_commit_touching", return_value="d" * 40), \
             patch("consumer.deploy_gate.deploy_workflows", return_value=["deploy.yml"]), \
             patch("consumer.checks.workflow_succeeded", return_value=ok()), \
             patch("consumer.checks._dir_exists", return_value=False), \
             patch("consumer.checks._fetch_reconcile", return_value=reported):
            return checks.delivered(PLUGIN, SHA)

    def test_a_reconcile_older_than_the_deployed_sha_is_not_met(self):
        r = self.run_with(self.MANIFEST, OLDER, contains=False)
        self.assertFalse(r["ok"])
        self.assertFalse(r.get("failed"))

    def test_a_reconcile_at_or_after_the_deployed_sha_is_met(self):
        self.assertTrue(self.run_with(self.MANIFEST, SHA)["ok"])
        self.assertTrue(self.run_with(self.MANIFEST, LATER, contains=True)["ok"])

    def test_no_reconcile_reporting_is_met_but_marked_unverified(self):
        r = self.run_with('{"name": "scout"}', None)
        self.assertTrue(r["ok"])
        self.assertEqual(r["core_state"], "unverified")

    def test_the_verification_record_carries_the_unverified_marker(self):
        from consumer import verify

        with patch("consumer.waiting._merged_referencing_pr_commits", return_value=[SHA]), \
             patch("consumer.checks.delivered", return_value={**ok(), "core_state": "unverified"}):
            self.assertIn("Core-side state unverified", verify.core_state_note(PLUGIN, 5))
        with patch("consumer.waiting._merged_referencing_pr_commits", return_value=[SHA]), \
             patch("consumer.checks.delivered", return_value=ok()):
            self.assertEqual(verify.core_state_note(PLUGIN, 5), "")


class MergedPrMarkerTest(unittest.TestCase):
    def test_the_merged_pr_path_marks_the_posted_record_and_the_closer_evidence(self):
        from consumer import verify
        from consumer.owner_comments import OwnerInput

        record = ("<!-- biffo-verification-record v1 -->\n### Verification record\n\n"
                  "- [pass] the page works live in production\n  - evidence: saw it\n")
        body = "## Done when\n- the page works live in production\n"
        stubs = {"fetch_issue": {"title": "t", "body": body}, "already_verified": "", "delivery_gate": None,
                 "checkout_pr": WORKDIR, "write_dispatch_status": None, "install_dependencies": "", "env_for": {},
                 "cleanup": None, "owner_input": OwnerInput([], ""), "fleet_evidence_for": "",
                 "run_verifier": (record, "full"), "post_issue_comment": True, "check_issue_closure": "CLOSE"}
        mocks = {}
        for name, value in stubs.items():
            p = patch(f"consumer.verify.{name}", return_value=value)
            mocks[name] = p.start()
            self.addCleanup(p.stop)
        with patch("consumer.waiting._merged_referencing_pr_commits", return_value=[SHA]), \
             patch("consumer.checks.delivered", return_value={**ok(), "core_state": "unverified"}):
            verify.verify_from_merged_pr(PLUGIN, 9, "Refs #5", "main")
        self.assertIn("Core-side state unverified", mocks["post_issue_comment"].call_args.args[2])
        self.assertIn("Core-side state unverified",
                      mocks["check_issue_closure"].call_args.kwargs["extra_evidence"])


class ReconcileReadTest(Base):
    """The real _fetch_reconcile against the plugin host's answers."""

    URL = "https://x/reconcile"
    MANIFEST = json.dumps({"name": "scout", "reconcile": {"status_url": URL}})
    NOT_YET = "Plugin 'scout' has not reported a successful reconcile."

    def answer(self, code, detail):
        err = urllib.error.HTTPError(self.URL, code, "x", {}, io.BytesIO(json.dumps({"detail": detail}).encode()))
        return patch("urllib.request.urlopen", side_effect=err)

    def core_state(self):
        return checks._core_state(PLUGIN, SHA, "delivered", self.MANIFEST)

    def test_the_hosts_not_reconciled_503_is_not_met_and_not_an_error(self):
        with self.answer(503, self.NOT_YET):
            state, why = self.core_state()
        self.assertEqual(state, "stale")
        self.assertFalse(why.startswith("error:"), why)

    def test_any_other_failure_is_unreadable(self):
        for code, detail in ((503, "Service Unavailable"),
                             (503, "Plugin 'scout' reconciled, but its vendored sha is not recorded."),
                             (500, self.NOT_YET), (404, "Not Found")):
            with self.answer(code, detail):
                self.assertEqual(self.core_state()[0], "unreadable", (code, detail))
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("down")):
            self.assertEqual(self.core_state()[0], "unreadable")

    def gate(self, code, detail):
        from consumer import pool, verify

        prov = json.dumps({"origin": f"https://github.com/{PLUGIN}", "sha": SHA})

        def read(repo, path, ref=None):
            if repo == PLUGIN:
                return "ok", self.MANIFEST
            return ("ok", prov) if (repo, path) == (INSTANCE, PROV) else ("absent", None)

        with self.answer(code, detail), patch("consumer.checks._read_file", side_effect=read), \
             patch("consumer.repos.load_enabled_repos", return_value=frozenset({PLUGIN, INSTANCE})), \
             patch("consumer.checks._dir_exists", return_value=False), \
             patch("consumer.checks._last_commit_touching", return_value="d" * 40), \
             patch("consumer.deploy_gate.deploy_workflows", return_value=["deploy.yml"]), \
             patch("consumer.checks.workflow_succeeded", return_value=ok()), \
             patch("consumer.waiting._merged_referencing_pr_commits", return_value=[SHA]), \
             patch("consumer.waiting.wait_or_keep", return_value=True) as wait:
            try:
                return verify.delivery_gate(PLUGIN, 5), wait
            except pool.RecordUnread:
                return pool.RecordUnread, wait

    def test_the_gate_waits_on_delivered_while_not_reconciled(self):
        out, wait = self.gate(503, self.NOT_YET)
        self.assertIn("WAITING", out)
        self.assertEqual(wait.call_args.kwargs["checks"], [("delivered", (PLUGIN, SHA))])

    def test_the_gate_still_defers_on_a_real_read_failure(self):
        out, wait = self.gate(503, "Service Unavailable")
        from consumer import pool

        self.assertIs(out, pool.RecordUnread)
        wait.assert_not_called()


class LocalTest(Base):
    def setUp(self):
        super().setUp()
        self.clone = Path(self.tmp.name) / "clone"
        self.clone.mkdir()
        self.git("init", "-q")
        self.git("commit", "-q", "--allow-empty", "-m", "one")
        self.old = self.git("rev-parse", "HEAD")
        self.git("commit", "-q", "--allow-empty", "-m", "two")
        self.new = self.git("rev-parse", "HEAD")
        self.cfg.local_deploy_clones["o/dash"] = self.clone

    def git(self, *a):
        return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *a], cwd=self.clone, check=True,
                              capture_output=True, text=True).stdout.strip()

    def test_a_clone_at_an_older_head_is_not_met(self):
        self.git("checkout", "-q", self.old)
        self.assertFalse(checks.delivered("o/dash", self.new)["ok"])

    def test_a_clone_whose_head_contains_the_sha_is_met(self):
        self.assertTrue(checks.delivered("o/dash", self.old)["ok"])
        self.assertTrue(checks.delivered("o/dash", self.new)["ok"])


class PrimitiveTest(unittest.TestCase):
    def test_delivered_is_a_listed_primitive(self):
        from consumer import bounds

        self.assertTrue(bounds.is_allowed("check_primitives", "delivered"))
        self.assertIn("delivered", checks.CHECKS)


class CloserTest(CloserBase):
    def test_a_post_merge_live_item_in_a_plugin_repo_not_vendored_yet_waits_on_delivered_and_runs_no_verifier(self):
        body = "## Verified after merge\n- on dev, a founder scout completes ranking\n"
        patch.stopall()  # the base scripts verify_live_issue; this test exercises the real one
        with patch("consumer.closure.env_for", return_value={}), \
             patch("consumer.closure.install_dependencies", return_value=""), \
             patch("consumer.closure.cleanup"), patch("consumer.closure.checkout_pr", return_value=WORKDIR), \
             patch("consumer.closure.owner_input", return_value=MagicMock(section=lambda: "", comments=[])), \
             patch("consumer.closure.write_dispatch_status"), \
             patch("consumer.closure.fetch_pending_items", return_value=[]), \
             patch("consumer.closure.post_issue_comment", return_value=True), \
             patch("consumer.closure.default_branch_ci_evidence", return_value=""), \
             patch("consumer.closure.live_instance_gate", return_value=None), \
             patch("consumer.closure.owner_blocks_close", return_value=None), \
             patch("consumer.closure.unanswered_owner_scope", return_value=[]), \
             patch("consumer.closure.run_closure_check",
                   return_value=("UNVERIFIED", "could not observe\nVERDICT: UNVERIFIED")), \
             patch("consumer.waiting._merged_referencing_pr_commits", return_value=[SHA]), \
             patch("consumer.checks.delivered", return_value=pending("vendors cccccccccc")), \
             patch("consumer.waiting.wait_on", return_value=True) as wait, \
             patch("consumer.verify.run_verifier") as run_verifier, \
             patch("consumer.verify.checkout_pr") as checkout:
            out = closure.check_issue_closure(R, 5, "t", body, "main")
        wait.assert_called_once()
        self.assertEqual(wait.call_args.kwargs["checks"], [("delivered", (R, SHA))])
        run_verifier.assert_not_called()
        checkout.assert_not_called()
        self.assertIn("delivered", out)


class VerifierRoutingTest(unittest.TestCase):
    BODY = "## Done when\n- [ ] the live run on dev passes\n"

    def test_no_live_check_runs_for_an_undelivered_change(self):
        from consumer import verify

        with patch("consumer.waiting._merged_referencing_pr_commits", return_value=[SHA]), \
             patch("consumer.checks.delivered", return_value=pending()), \
             patch("consumer.waiting.wait_on", return_value=True) as wait, \
             patch("consumer.verify.run_verifier") as run, patch("consumer.verify.checkout_pr") as co:
            out = verify.verify_live_issue("o/r", 5, "t", self.BODY, "main")
        run.assert_not_called()
        co.assert_not_called()
        wait.assert_called_once()
        self.assertTrue(out.startswith("WAITING"))

    def test_a_delivered_change_is_verified(self):
        from consumer import no_verdict, verify
        from consumer.test_no_verdict import Fake

        Fake(self)

        with patch("consumer.waiting._merged_referencing_pr_commits", return_value=[SHA]), \
             patch("consumer.checks.delivered", return_value=ok()), \
             patch("consumer.verify.checkout_pr", return_value=WORKDIR), \
             patch("consumer.verify.env_for", return_value={}), \
             patch("consumer.verify.install_dependencies", return_value=""), \
             patch("consumer.verify.write_dispatch_status"), patch("consumer.verify.cleanup"), \
             patch("consumer.verify.owner_input", return_value=MagicMock(section=lambda: "")), \
             patch("consumer.verify.fleet_evidence_for", return_value=""), \
             patch("consumer.verify.run_verifier", return_value=(None, "")) as run:
            out = verify.verify_live_issue("o/r", 5, "t", self.BODY, "main")
        self.assertEqual(run.call_count, 2)
        self.assertTrue(no_verdict.waited(out), out)


if __name__ == "__main__":
    unittest.main()


class LocalOriginTest(Base):
    REPO = "o/biffo-plugin-idea-scout"
    PATH = "services/idea-scout/.biffo-plugin-provenance.json"
    LOCAL = "/home/u/work/agent-tmp-x/src"

    def run_delivered(self, prov, deploy=None, dir_listing="", contains=True):
        def read(repo, path, ref=None):
            if repo == self.REPO:
                return "ok", '{"name": "idea-scout"}'
            if repo == INSTANCE and path == self.PATH and prov is not None:
                return "ok", prov
            return "absent", None

        def gh_call(args, repo=None, *a, **k):
            if args[:1] == ["api"] and args[1].endswith("contents/services/idea-scout"):
                if dir_listing:
                    return MagicMock(returncode=0, stdout=dir_listing, stderr="")
                return MagicMock(returncode=1, stdout="", stderr="gh: Not Found (HTTP 404)")
            return MagicMock(returncode=0, stdout="", stderr="")

        with patch("consumer.checks._read_file", side_effect=read), \
             patch("consumer.repos.load_enabled_repos", return_value=frozenset({self.REPO, INSTANCE})), \
             patch("consumer.checks._compare", return_value=contains), \
             patch("consumer.checks._last_commit_touching", return_value="d" * 40), \
             patch("consumer.deploy_gate.deploy_workflows", return_value=["deploy.yml"]), \
             patch("consumer.checks.workflow_succeeded", return_value=deploy or ok()), \
             patch("consumer.checks._gh", side_effect=gh_call) as gh, \
             patch("consumer.checks._start_resync", return_value="resync started") as resync:
            return checks.delivered(self.REPO, SHA), resync, gh

    def test_a_local_path_origin_at_an_older_sha_is_behind_and_starts_a_resync(self):
        prov = json.dumps({"origin": self.LOCAL, "sha": OLDER})
        r, resync, _ = self.run_delivered(prov, contains=False)
        self.assertFalse(r["ok"])
        self.assertIn(INSTANCE, r["evidence"])
        resync.assert_called_once()
        self.assertEqual(resync.call_args.args[2], [INSTANCE])

    def test_a_local_path_origin_at_a_containing_sha_with_a_deploy_is_met(self):
        prov = json.dumps({"origin": self.LOCAL, "sha": LATER})
        r, resync, _ = self.run_delivered(prov)
        self.assertTrue(r["ok"], r)
        resync.assert_not_called()

    def test_no_vendored_directory_is_delivered_at_merge(self):
        r, _, _ = self.run_delivered(None)
        self.assertTrue(r["ok"])
        self.assertIn("at merge", r["evidence"])

    def test_a_directory_without_a_provenance_file_fails_closed(self):
        r, _, _ = self.run_delivered(None, dir_listing='[{"name": "x"}]')
        self.assertFalse(r["ok"])
        self.assertIn("services/idea-scout/", r["evidence"])

    def test_an_unparseable_provenance_fails_closed(self):
        r, _, _ = self.run_delivered("not json")
        self.assertFalse(r["ok"])
        self.assertIn("not readable", r["evidence"])
