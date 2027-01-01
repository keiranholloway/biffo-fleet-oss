"""A wait on a public repo whose owner has no App installation is read with a read-only token the fleet holds.
Writes there, and every other token failure, are still refused."""
import base64
import json
import subprocess
import time
import unittest
from unittest.mock import patch

from consumer import (
    checks,
    credentials,
    gh_app,
    open_pr_dependency,
    referenced_specs,
    waiting,
)

UP = "upstream-org/lib"
OWN = "example-owner"
NOT_FOUND = (1, "", "gh: Not Found (HTTP 404)")


class UpstreamCase(unittest.TestCase):
    def setUp(self):
        self.answers: dict = {}
        self.calls: list = []
        self.mints: list = []
        self.mint_error: Exception | None = None
        for p in (patch.object(gh_app, "INSTALLATIONS", {OWN: 1}),
                  patch.object(gh_app, "discover_installations", lambda force=False: {OWN: 1}),
                  patch.object(gh_app, "_mint", self._mint),
                  patch.object(subprocess, "run", self._run)):
            p.start()
            self.addCleanup(p.stop)
        gh_app.reset_cache()
        self.addCleanup(gh_app.reset_cache)

    def _mint(self, installation_id, body):
        if self.mint_error:
            raise self.mint_error
        self.mints.append(body)
        return ("full-token" if body is None else "read-token"), time.time() + 3600

    def _run(self, args, **kw):
        self.calls.append((list(args), kw["env"]["GH_TOKEN"]))
        path = next((a for a in args if a.startswith("repos/")), "")
        rc, out, err = self.answers.get(path, NOT_FOUND)
        return subprocess.CompletedProcess(args, rc, out, err)

    def answer(self, path, data):
        self.answers[f"repos/{UP}{path}"] = (0, json.dumps(data), "")

    def assert_read_only(self):
        self.assertTrue(self.calls)
        self.assertEqual({token for _, token in self.calls}, {"read-token"})
        self.assertTrue(all(body and set(body["permissions"].values()) == {"read"} for body in self.mints))


class UpstreamChecks(UpstreamCase):
    def test_release_not_yet_published(self):
        self.answer("/releases?per_page=1", [{"tag_name": "1.0.0"}])
        result = checks.release_published(UP, "2.0.0")
        self.assertEqual(result, {"ok": False, "evidence": f"release_published({UP}, 2.0.0): absent"})
        self.assertIs(waiting.check_met(("release_published", (UP, "2.0.0"))), False)
        self.assert_read_only()

    def test_published_release(self):
        self.answer("/releases/tags/2.0.0", {"draft": False, "published_at": "2026-01-01T00:00:00Z"})
        self.assertTrue(checks.release_published(UP, "2.0.0")["ok"])
        self.assertIs(waiting.check_met(("release_published", (UP, "2.0.0"))), True)
        self.assert_read_only()

    def test_tag_only_repo_reads_its_workflows(self):
        workflow = "on:\n  push:\n    branches: [main]\n"
        self.answer("/releases?per_page=1", [])
        self.answer("/git/ref/tags/v2", {"ref": "refs/tags/v2"})
        self.answer("/contents/.github/workflows", [{"name": "ci.yml"}])
        self.answer("/contents/.github/workflows/ci.yml?ref=v2", {"content": base64.b64encode(workflow.encode()).decode()})
        self.assertTrue(checks.release_published(UP, "v2")["ok"])
        self.assert_read_only()

    def test_open_and_closed_issue(self):
        self.answer("/issues/7", {"state": "open"})
        self.assertEqual(checks.issue_closed(f"{UP}#7"), {"ok": False, "evidence": f"issue_closed({UP}#7): state=open"})
        self.answer("/issues/7", {"state": "closed"})
        self.assertTrue(checks.issue_closed(f"{UP}#7")["ok"])
        self.assert_read_only()

    def test_merged_pr(self):
        self.answer("/pulls/8", {"merged": True})
        self.assertTrue(checks.pr_merged(f"{UP}#8")["ok"])
        self.assert_read_only()

    def test_wait_targets_are_read(self):
        self.answer("/issues/7", {"state": "open"})
        self.assertEqual(waiting.read_target((UP, 7))["state"], "open")
        self.assert_read_only()

    def test_a_repo_that_cannot_be_read_is_never_met(self):  # private or missing: GitHub answers 404
        self.assertEqual(checks.issue_closed(f"{UP}#7")["evidence"], f"issue_closed({UP}#7): not found")
        self.assertEqual(checks.pr_merged(f"{UP}#8")["evidence"], f"pr_merged({UP}#8): not found")
        self.assertTrue(checks.release_published(UP, "2.0.0")["evidence"].startswith("error:"))
        self.assertEqual(waiting.check_met(("release_published", (UP, "2.0.0"))), waiting.UNKNOWN)
        self.assert_read_only()

    def test_writes_are_still_refused(self):
        with self.assertRaises(RuntimeError):
            credentials.env_for(UP)
        for args in (["workflow", "run", "x.yml", "--repo", UP], ["api", f"repos/{UP}/issues", "-f", "title=x"],
                     ["api", "-XDELETE", f"repos/{UP}/git/refs/tags/v1"], ["api", "--method=POST", f"repos/{UP}/forks"]):
            with self.assertRaises(RuntimeError, msg=args):
                checks._gh(args, UP)
        self.assertIsNone(waiting._gh(UP, ["label", "create", "waiting", "--repo", UP]))
        self.assertEqual(self.calls, [])

    def test_failed_mint_for_an_installed_owner_is_still_an_error(self):
        self.mint_error = gh_app.AppAuthError("no GitHub App private key")
        result = checks.issue_closed(f"{OWN}/repo#1")
        self.assertTrue(result["evidence"].startswith("error:"), result)
        self.assertIsNone(waiting._gh(f"{OWN}/repo", ["api", f"repos/{OWN}/repo/issues/1"]))
        self.assertEqual(self.calls, [])

    def test_failed_read_token_mint_is_an_error(self):
        self.mint_error = gh_app.AppAuthError("no GitHub App private key")
        self.assertTrue(checks.issue_closed(f"{UP}#7")["evidence"].startswith("error:"))
        self.assertEqual(self.calls, [])

    def test_failed_installation_lookup_is_an_error(self):
        def fail(force=False):
            raise gh_app.AppAuthError("GET /app/installations failed: HTTP 500")

        with patch.object(gh_app, "discover_installations", fail):
            self.assertTrue(checks.issue_closed(f"{UP}#7")["evidence"].startswith("error:"))
        self.assertEqual(self.calls, [])

    def test_other_reads_of_the_repo(self):
        issue = {"number": 7, "title": "t", "state": "OPEN"}
        with patch.object(subprocess, "run", lambda args, **kw: subprocess.CompletedProcess(args, 0, json.dumps(issue), "")):
            self.assertEqual(open_pr_dependency._view_issue(UP, 7), issue)
        section = referenced_specs.fetch_referenced_specs_section(f"{OWN}/repo", 1, f"See {UP}#7")
        self.assertIn(f"{UP}#7: (could not be read)", section)  # text for an agent's brief: listed, not fetched

    def test_check_pass_lists_an_upstream_wait(self):
        record = {"checks": [("issue_closed", (f"{UP}#7",))]}
        with patch.object(waiting, "_listing", lambda _r, _repo, args: [{"number": 3}] if args[0] == "issue" else []), \
                patch.object(waiting, "with_comments", lambda _repo, rows: rows), \
                patch.object(waiting, "record_from_comments", lambda _c: record):
            self.assertEqual([i.number for i in waiting.waiting_with_checks(f"{OWN}/repo")], [3])


if __name__ == "__main__":
    unittest.main()
