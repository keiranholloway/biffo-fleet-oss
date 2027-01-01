"""The toolchain checks at each poller start (consumer/toolchain.py). GitHub reads and writes are stubbed."""

from __future__ import annotations

import contextlib
import io
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from consumer import (
    capability_gap,
    config,
    escalate,
    intake,
    pool,
    runtimes,
    smoke,
    toolchain,
    transition,
    usage_limit,
)

FLEET = "acme/fleet"
ONE, TWO = "acme/one", "acme/two"
LIBCURL = "smoke command failed (exit 127): missing shared library libcurl.so.4"


class StartupCheckTest(unittest.TestCase):
    def setUp(self):
        self.issues: list[dict] = []
        self.comments: list[list[str]] = []
        self.declared: dict[str, dict] = {}
        self.causes: dict[str, object] = {}
        self.cfg = config.from_dict({"smoke": {"commands": {ONE: "make smoke", TWO: "make smoke"}}})

        def gh(args, env=None):
            if "create" not in args:
                self.comments.append(args)
                return subprocess.CompletedProcess(args, 0, "", "")
            number = len(self.issues) + 1
            title, body = args[args.index("--title") + 1], args[args.index("--body") + 1]
            self.issues.append({"number": number, "title": title, "body": body, "labels": []})
            return subprocess.CompletedProcess(args, 0, f"https://github.com/{FLEET}/issues/{number}\n", "")

        def run_smoke(repo, command, timeout):
            cause = self.causes.get(repo)
            if isinstance(cause, Exception):
                raise cause
            return cause

        for target, name, value in (
            (capability_gap, "FLEET_REPO", FLEET),
            (escalate, "FLEET_REPO", FLEET),
            (capability_gap, "_run", gh),
            (capability_gap, "_list_open", lambda env, repo: list(self.issues)),
            (capability_gap, "env_for", lambda repo: {}),
            (intake, "may_reuse", lambda *a: True),
            (usage_limit, "github_holds", lambda: False),
            (escalate, "transition", mock.Mock()),
            (transition, "transition", mock.Mock()),
            (config, "get", lambda: self.cfg),
            (runtimes, "read_declarations", lambda repo: self.declared.get(repo, {})),
            (runtimes, "installed_version", {"node": "v20.19.2"}.get),
            (smoke, "run", run_smoke),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        toolchain._owed = None
        self.addCleanup(setattr, toolchain, "_owed", None)

    def start(self, repos=(ONE, TWO), new_process=True) -> str:
        if new_process:
            toolchain._owed = None
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            toolchain.startup_check(lambda: repos)
        return out.getvalue()

    def test_a_failing_smoke_command_is_one_critical_fault_naming_repo_and_library(self):
        self.causes[ONE] = LIBCURL
        self.assertIn("toolchain: checked 2 repo(s), 1 fault(s)", self.start())
        self.start()
        [issue] = self.issues
        self.assertTrue(issue["title"].startswith("FLEET FAULT (Critical): "), issue["title"])
        self.assertIn(ONE, issue["title"])
        self.assertIn("libcurl.so.4", issue["title"])

    def test_the_title_of_a_long_repo_name_keeps_the_cause(self):
        repo = "example-owner/biffo-template"
        self.cfg = config.from_dict({"smoke": {"commands": {repo: "make smoke"}}})
        install = "dependency install: `npm ci` failed (exit 1): "
        for cause, wanted in (
            (LIBCURL, "missing libcurl.so.4"),
            (LIBCURL.replace("libcurl.so.4", "libnss3.so"), "missing libnss3.so"),
            (f"{install}missing shared library libatk-1.0.so.0", "missing libatk-1.0.so.0"),
            (f"{LIBCURL}; .nvmrc declares node 24, installed is 20", "missing libcurl.so.4"),
            ("smoke command failed (exit 127): sh: 1: pytest: not found", "pytest: not found"),
            (f"{install}gyp ERR! not ok", "gyp ERR! not ok"),
            ("smoke command timed out after 600s; .nvmrc declares node 24, installed is 20", "declares node 24"),
        ):
            with self.subTest(cause=cause):
                self.issues.clear()
                self.causes[repo] = cause
                self.start(repos=(repo,))
                [issue] = self.issues
                self.assertIn(repo, issue["title"])
                self.assertIn(wanted, issue["title"])

    def test_the_title_of_the_longest_enabled_repo_keeps_the_outcome_and_the_missing_name(self):
        listed = (Path(__file__).parent.parent / "enabled-repos.txt").read_text().splitlines()
        # The public export ships this list with no repo enabled: use a name as long as the longest seen there.
        placeholder = "example-owner/plugin-with-a-long-title"
        repo = max((line.strip() for line in listed if not line.startswith("#")), key=len, default=placeholder)
        self.cfg = config.from_dict({"smoke": {"commands": {repo: "make smoke"}}})
        failed = "smoke command failed (exit 1): "
        install = "dependency install: `pnpm install --frozen-lockfile` timed out after 300s"
        for cause, wanted in (
            (install, ("`pnpm install` timed out",)),
            ("smoke command timed out after 600s", ("smoke command timed out",)),
            (f"{install}: .nvmrc declares node 24, installed is 20", ("`pnpm install` timed out",)),
            (f"{failed}ModuleNotFoundError: No module named 'yaml'", ("missing module yaml",)),
            (f"{failed}ModuleNotFoundError: No module named 'boto3'", ("missing module boto3",)),
            (f"{failed}sh: 1: python3: not found", ("python3: not found",)),
            ("missing package manager: `pnpm` is not installed", ("`pnpm` is not installed",)),
        ):
            with self.subTest(cause=cause):
                self.issues.clear()
                self.causes[repo] = cause
                self.start(repos=(repo,))
                [issue] = self.issues
                for part in (*wanted, repo):
                    self.assertIn(part, issue["title"])

    def test_an_open_issue_filed_under_a_key_with_the_cause_first_is_reused(self):
        for cause, key in (
            ("smoke command timed out after 600s", f"toolchain of {ONE}: smoke command timed out after Ns"),
            (
                "smoke command failed (exit 1): No module named 'boto3'",
                f"toolchain of {ONE}: No module named 'botoN' (smoke command failed (exit 1))",
            ),
            (
                "dependency install: `npm ci` failed (exit 1): missing shared library libnss3.so",
                f"missing libnss3.so in {ONE} (dependency install: `npm ci` failed (exit 1))",
            ),
        ):
            with self.subTest(key=key):
                fault = escalate.Fault(escalate.FAULT_HOST_RESOURCE, "", key, "", keep_paths=True)
                body = f"Gap identity: `{escalate.gap_identity(fault)}`"
                self.issues[:] = [{"number": 1, "title": "an earlier title", "body": body, "labels": []}]
                self.causes[ONE] = cause
                with mock.patch.object(capability_gap, "trusted_issues", lambda items: items):
                    self.start()
                self.assertEqual(len(self.issues), 1)

    def test_the_title_keeps_the_missing_module_python_and_node_print(self):
        repo = "example-owner/biffo-template"
        self.cfg = config.from_dict({"smoke": {"commands": {repo: "make smoke"}}})
        checkout = "/var/work/verifier-ab12cd"
        esm = "Error [ERR_MODULE_NOT_FOUND]: Cannot find"
        for printed, wanted in (
            ("ModuleNotFoundError: No module named 'yaml'", "yaml"),
            ("ModuleNotFoundError: No module named 'boto3'", "boto3"),
            ("/usr/bin/python3: No module named pytest", "pytest"),
            ("Error: Cannot find module '@aws-sdk/client-s3'", "@aws-sdk/client-s3"),
            (f"{esm} package 'left-pad' imported from {checkout}/b.mjs", "left-pad"),
            (f"{esm} module '{checkout}/dist/x2.js' imported from {checkout}/d.mjs", "dist/x2.js"),
        ):
            with self.subTest(printed=printed):
                self.issues.clear()
                self.causes[repo] = f"smoke command failed (exit 1): {printed}"
                self.start(repos=(repo,))
                self.causes[repo] = self.causes[repo].replace("verifier-ab12cd", "verifier-ef34gh")
                self.start(repos=(repo,))
                [issue] = self.issues
                self.assertIn(f"missing module {wanted} in {repo}", issue["title"])

    def test_an_open_issue_filed_under_an_earlier_key_is_reused(self):
        repo = "example-owner/biffo-template"
        self.cfg = config.from_dict({"smoke": {"commands": {repo: "make smoke"}}})
        module = "smoke command failed (exit 1): ModuleNotFoundError: No module named 'boto3'"
        stable = "ModuleNotFoundError: No module named 'botoN'"
        install = "dependency install: `pnpm install --frozen-lockfile` timed out after 300s"
        failed_install = (
            "dependency install: `pnpm install --frozen-lockfile` failed (exit 1): missing shared library libnss3.so"
        )
        for cause, former in (
            (LIBCURL, f"toolchain of {repo}: {LIBCURL}"),
            (LIBCURL, f"missing libcurl.so.4 in {repo} (smoke command failed (exit 127))"),
            (module, f"toolchain of {repo}: smoke command failed (exit 1): {stable}"),
            (module, f"toolchain of {repo}: {stable} (smoke command failed (exit 1))"),
            (install, f"{repo}: {install.replace('300s', 'Ns')}"),
            (f"{failed_install}; .nvmrc declares node 24, installed is 20", f"missing libnss3.so in {repo}; "
             ".nvmrc declares node 24, installed is 20 (dependency install: `pnpm install --frozen-lockfile` failed "
             "(exit 1))"),
            ("smoke command failed (exit 127): sh: 1: python3: not found",
             f"{repo}: sh: N: pythonN: not found (smoke command failed (exit 127))"),
        ):
            with self.subTest(former=former):
                fault = escalate.Fault(escalate.FAULT_HOST_RESOURCE, "", former, "", keep_paths=True)
                body = f"Gap identity: `{escalate.gap_identity(fault)}`"
                self.issues[:] = [{"number": 1, "title": "an earlier title", "body": body, "labels": []}]
                self.causes[repo] = cause
                with mock.patch.object(capability_gap, "trusted_issues", lambda items: items):
                    self.start(repos=(repo,))
                self.assertEqual(len(self.issues), 1)

    def test_a_failure_whose_output_varies_reuses_the_open_issue(self):
        self.causes[ONE] = "smoke command failed (exit 1): 2 failed in 0.12s, see /var/work/verifier-ab/x.log"
        self.start()
        self.causes[ONE] = "smoke command failed (exit 1): 3 failed in 4.5s, see /var/work/verifier-cd/x.log"
        self.start()
        self.assertEqual(len(self.issues), 1)
        self.assertIn("2 failed in 0.12s", self.issues[0]["body"])

    def test_a_runtime_mismatch_alone_is_one_standard_fault(self):
        self.declared[TWO] = {".nvmrc": "24\n"}
        self.assertIn("checked 2 repo(s), 1 fault(s)", self.start())
        self.start()
        [issue] = self.issues
        self.assertEqual(
            issue["title"],
            f"FLEET FAULT (Standard): runtime mismatch in {TWO}: .nvmrc declares node 24, installed is 20",
        )
        self.assertEqual(self.comments, [])

    def test_a_uv_repo_is_faulted_only_when_uv_has_no_matching_python(self):
        self.declared[TWO] = {".python-version": "3.13\n", runtimes.UV_LOCK: ""}
        with mock.patch.object(runtimes, "installed_version", lambda tool, request="": "Python 3.13.14"):
            self.assertIn("checked 2 repo(s), 0 fault(s)", self.start())
        with mock.patch.object(runtimes, "installed_version", lambda tool, request="": None):
            self.assertIn("checked 2 repo(s), 1 fault(s)", self.start())
        [issue] = self.issues
        self.assertIn("declares python 3.13, but uv has no matching Python installed", issue["title"])

    def test_with_no_fleet_repo_the_cause_is_logged(self):
        self.causes[ONE] = LIBCURL
        self.declared[TWO] = {".nvmrc": "24\n"}
        with mock.patch.object(capability_gap, "FLEET_REPO", ""), mock.patch.object(escalate, "FLEET_REPO", ""):
            out = self.start()
        self.assertEqual(self.issues, [])
        self.assertIn(f"{ONE}: {LIBCURL}", out)
        self.assertIn(f"{TWO}: .nvmrc declares node 24, installed is 20.19.2", out)
        self.assertIn("toolchain: checked 2 repo(s), 2 fault(s)", out)

    def test_an_exception_in_one_repo_does_not_stop_the_others(self):
        self.causes = {ONE: RuntimeError("clone failed"), TWO: LIBCURL}
        out = self.start()
        self.assertIn("clone failed", out)
        self.assertIn("checked 2 repo(s), 1 fault(s)", out)
        with mock.patch.object(toolchain, "_check", side_effect=[ValueError("boom"), 1]):
            self.assertIn("checked 2 repo(s), 1 fault(s)", self.start())

    def test_the_summary_is_logged_with_no_repo_and_when_the_repos_cannot_be_read(self):
        self.assertIn("toolchain: checked 0 repo(s), 0 fault(s)", self.start(repos=()))
        toolchain._owed = None
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(OSError):
            toolchain.startup_check(mock.Mock(side_effect=OSError("unreadable")))
        self.assertIn("toolchain: checked 0 repo(s), 0 fault(s)", out.getvalue())

    def test_a_deferred_repo_is_checked_when_the_backstop_runs_again_and_no_other(self):
        self.causes[ONE] = pool.AgentDeferred("a Claude pause holds")
        self.assertIn("checked 1 repo(s), 0 fault(s)", self.start())
        self.causes[ONE] = LIBCURL
        self.assertIn("checked 1 repo(s), 1 fault(s)", self.start(new_process=False))
        self.assertEqual(self.start(new_process=False), "")


if __name__ == "__main__":
    unittest.main()
