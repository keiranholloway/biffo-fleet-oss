"""The per-repo smoke command `doctor` runs (consumer/smoke.py). The clone, the token mint and the install are
faked; the command itself really runs, in a temp checkout."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from consumer import config, credentials, dispatch, doctor, release_cut, runtimes, smoke, tmp_hygiene

REPO = "acme/one"

# Real output of npm 10.9.8, pnpm 9.15.9 and yarn 1.22.22 on Node 22, paths shortened and some lines cut.
NPM_USAGE = """\
npm error
npm error Clean install a project
npm error
npm error Usage:
npm error npm ci
npm error
npm error Options:
npm error [--install-strategy <hoisted|nested|shallow|linked>] [--legacy-bundling]
npm error [-ws|--workspaces] [--include-workspace-root] [--install-links]
npm error
npm error aliases: clean-install, ic, install-clean, isntall-clean
npm error
npm error Run "npm help ci" for more info
npm error A complete log of this run can be found in: /c/_logs/2026-12-31T10_40_09_523Z-debug-0.log
"""
NPM_CI_OUT_OF_SYNC = (
    """\
npm error code EUSAGE
npm error
npm error `npm ci` can only install packages when your package.json and package-lock.json are in sync.
npm error
npm error Missing: left-pad@1.3.0 from lock file
"""
    + NPM_USAGE
)
NODE_CRASH = """\
/w/packages/core/t.js:1
function eq(){ throw new Error("expected 2 to equal 3") } eq()
               ^

Error: expected 2 to equal 3
    at eq (/w/packages/core/t.js:1:22)
    at Module._compile (node:internal/modules/cjs/loader:1781:14)
    at node:internal/main/run_main_module:36:49

Node.js v22.22.3
"""
NPM_TEST_WORKSPACE = (
    """
> @x/core@1.0.0 test
> node t.js

"""
    + NODE_CRASH
    + """\
npm error Lifecycle script `test` failed with error:
npm error code 1
npm error path /w/packages/core
npm error workspace @x/core@1.0.0
npm error location /w/packages/core
npm error command failed
npm error command sh -c node t.js
"""
)
NPM_MISSING_MODULE = """\
node:internal/modules/cjs/loader:1433
  throw err;
  ^

Error: Cannot find module '/w/nope.js'
    at Function._resolveFilename (node:internal/modules/cjs/loader:1430:15)
    at node:internal/main/run_main_module:36:49 {
  code: 'MODULE_NOT_FOUND',
  requireStack: []
}

Node.js v22.22.3
"""
# Printed by Node 22 for a `require()` of a package that is not installed.
NODE_REQUIRE_STACK = """\
node:internal/modules/cjs/loader:1433
  throw err;
  ^

Error: Cannot find module 'left-pad'
Require stack:
- /w/lib/b.js
- /w/a.js
    at Function._resolveFilename (node:internal/modules/cjs/loader:1430:15)
    at Object..js (node:internal/modules/cjs/loader:1913:10) {
  code: 'MODULE_NOT_FOUND',
  requireStack: [ '/w/lib/b.js', '/w/a.js' ]
}

Node.js v22.22.3
"""
NPM_CI_DEPENDENCY_SCRIPT = """\
npm error code 1
npm error path /w/node_modules/dep
npm error command failed
npm error command sh -c node p.js
npm error /w/node_modules/dep/p.js:1
npm error throw new Error("boom in dep postinstall")
npm error ^
npm error
npm error Error: boom in dep postinstall
npm error     at Object.<anonymous> (/w/node_modules/dep/p.js:1:7)
npm error     at node:internal/main/run_main_module:36:49
npm error
npm error Node.js v22.22.3
npm error A complete log of this run can be found in: /c/_logs/2026-12-31T10_40_40_839Z-debug-0.log
"""
PNPM_RECURSIVE_TEST = (
    NODE_CRASH
    + """\
/w/packages/core:
 ERR_PNPM_RECURSIVE_RUN_FIRST_FAIL  @x/core@1.0.0 test: `node t.js`
Exit status 1
 WARN   Local package.json exists, but node_modules missing, did you mean to install?
"""
)
PNPM_TEST = NODE_CRASH + " ELIFECYCLE  Test failed. See above for more details.\n"
YARN_TEST = (
    NODE_CRASH
    + """\
error Command failed with exit code 1.
info Visit https://yarnpkg.com/en/docs/cli/run for documentation about this command.
"""
)

NPM_404 = """\
npm error code E404
npm error 404 Not Found - GET https://registry.npmjs.org/zzz-not-here - Not found
npm error 404
npm error 404  'zzz-not-here@1.0.0' is not in this registry.
npm error 404
npm error 404 Note that you can also install from a
npm error 404 tarball, folder, http url, or git url.
npm error A complete log of this run can be found in: /c/_logs/2026-12-31T10_42_42_220Z-debug-0.log
"""
NPM_ERESOLVE = """\
npm error code ERESOLVE
npm error ERESOLVE unable to resolve dependency tree
npm error
npm error Could not resolve dependency:
npm error peer react@"^18.2.0" from react-dom@18.2.0
npm error node_modules/react-dom
npm error   react-dom@"18.2.0" from the root project
npm error
npm error Fix the upstream dependency conflict, or retry
npm error this command with --force or --legacy-peer-deps
npm error to accept an incorrect (and potentially broken) dependency resolution.
npm error
npm error
npm error For a full report see:
npm error /c/_logs/2026-12-31T10_42_42_721Z-eresolve-report.txt
npm error A complete log of this run can be found in: /c/_logs/2026-12-31T10_42_42_721Z-debug-0.log
"""


class MissingModuleLineTest(unittest.TestCase):
    def test_the_files_that_asked_for_a_missing_module_are_not_the_cause(self):
        in_npm = "".join(f"npm error {line}\n" for line in NODE_REQUIRE_STACK.splitlines())
        self.assertEqual(smoke._last_line(NODE_REQUIRE_STACK), "Error: Cannot find module 'left-pad'")
        self.assertEqual(smoke._last_line(in_npm), "npm error Error: Cannot find module 'left-pad'")


class RunTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.files: dict[str, str] = {}
        self.workdirs: list[Path] = []

        def checkout(repo, workdir):
            self.workdirs.append(workdir)
            for name, text in self.files.items():
                (workdir / name).write_text(text)

        for patcher in (
            mock.patch.object(tmp_hygiene, "WORK_ROOT", Path(tmp.name)),
            mock.patch.object(tmp_hygiene, "CACHE_ROOT", Path(tmp.name)),
            mock.patch.object(smoke, "_checkout", checkout),
            mock.patch.object(credentials, "readonly_gh_token_for", lambda *a, **k: "read-only-token"),
            mock.patch.object(runtimes, "installed_version", {"node": "v20.19.2"}.get),
            mock.patch.object(runtimes, "agent_path", lambda: None),
            mock.patch.dict(
                os.environ, {"GH_TOKEN": "write-token", "GITHUB_TOKEN": "write-token", "NODE_AUTH_TOKEN": "write-token"}
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_smoke(self, command, timeout=30):
        cause = smoke.run(REPO, command, timeout)
        self.assertFalse(self.workdirs[-1].exists(), "the checkout is always removed")
        return cause

    def test_passing_command(self):
        self.assertIsNone(self.run_smoke("true"))

    def test_output_that_is_not_utf8(self):
        self.assertIsNone(self.run_smoke("printf '\\377\\n'"))
        self.assertIn("exit 2", self.run_smoke("printf '\\377 broke\\n'; exit 2"))

    def test_missing_library_is_named(self):
        cause = self.run_smoke(
            "echo 'mongod: error while loading shared libraries: libcurl.so.4: cannot open shared object file: "
            "No such file or directory' >&2; exit 127"
        )
        self.assertEqual(cause, "smoke command failed (exit 127): missing shared library libcurl.so.4")

    def test_mismatched_node_major_names_both_versions(self):
        self.files[".nvmrc"] = "24\n"
        cause = self.run_smoke("echo 'Cannot find module'; exit 1")
        self.assertEqual(cause, "smoke command failed (exit 1): .nvmrc declares node 24, installed is 20.19.2")

    def test_otherwise_exit_status_and_last_relevant_line(self):
        cause = self.run_smoke("echo 'AssertionError: nope'; echo '-----'; echo; exit 3")
        self.assertEqual(cause, "smoke command failed (exit 3): AssertionError: nope")

    def install_fails(self, stderr):
        self.files["package-lock.json"] = "{}"
        real = dispatch.run_bounded

        def fake(args, **kwargs):
            if args == ["npm", "ci"]:
                return subprocess.CompletedProcess(args, 1, "", stderr)
            return real(args, **kwargs)

        with (
            mock.patch.object(dispatch, "run_bounded", side_effect=fake),
            mock.patch.object(dispatch, "_run", side_effect=fake),
            mock.patch.object(smoke.shutil, "which", return_value="/usr/bin/npm"),
        ):
            return self.run_smoke("echo never; exit 9")

    def test_failed_install(self):
        cause = self.install_fails("npm error code EBADENGINE\n")
        self.assertEqual(cause, "dependency install: `npm ci` failed (exit 1): npm error code EBADENGINE")

    def test_failed_install_skips_npm_usage(self):
        cause = self.install_fails(NPM_CI_OUT_OF_SYNC)
        self.assertEqual(
            cause, "dependency install: `npm ci` failed (exit 1): npm error Missing: left-pad@1.3.0 from lock file"
        )

    def test_failed_dependency_script_names_its_error(self):
        cause = self.install_fails(NPM_CI_DEPENDENCY_SCRIPT)
        self.assertEqual(
            cause, "dependency install: `npm ci` failed (exit 1): npm error Error: boom in dep postinstall"
        )

    def test_failed_install_skips_npm_advice(self):
        for stderr, line in (
            (NPM_404, "npm error 404  'zzz-not-here@1.0.0' is not in this registry."),
            (NPM_ERESOLVE, 'npm error   react-dom@"18.2.0" from the root project'),
        ):
            with self.subTest(line=line):
                self.assertEqual(self.install_fails(stderr), f"dependency install: `npm ci` failed (exit 1): {line}")

    def test_package_manager_and_node_trailers_are_not_the_cause(self):
        for output, line in (
            (NPM_TEST_WORKSPACE, "Error: expected 2 to equal 3"),
            (PNPM_TEST, "Error: expected 2 to equal 3"),
            (PNPM_RECURSIVE_TEST, "Error: expected 2 to equal 3"),
            (YARN_TEST, "Error: expected 2 to equal 3"),
            (NPM_MISSING_MODULE, "Error: Cannot find module '/w/nope.js'"),
        ):
            with self.subTest(output=output):
                self.files["out.txt"] = output
                self.assertEqual(self.run_smoke("cat out.txt; exit 1"), f"smoke command failed (exit 1): {line}")

    def test_output_that_is_only_trailer_is_still_quoted(self):
        cause = self.run_smoke(
            "echo 'npm error code 1'; echo 'npm error command sh -c exit 1'; "
            "echo 'npm error A complete log of this run can be found in: /c/debug-0.log'; exit 1"
        )
        self.assertEqual(cause, "smoke command failed (exit 1): npm error command sh -c exit 1")

    def test_timed_out_install(self):
        self.files["package-lock.json"] = "{}"
        with (
            mock.patch.object(dispatch, "_run", side_effect=subprocess.TimeoutExpired("npm", 300)),
            mock.patch.object(smoke.shutil, "which", return_value="/usr/bin/npm"),
        ):
            cause = self.run_smoke("true")
        self.assertEqual(cause, "dependency install: `npm ci` timed out after 300s")

    def test_missing_package_manager(self):
        self.files["pnpm-lock.yaml"] = ""
        with (
            mock.patch.object(smoke.shutil, "which", return_value=None),
            mock.patch.object(dispatch, "install_dependencies") as install,
        ):
            cause = self.run_smoke("true")
        self.assertEqual(cause, "missing package manager: `pnpm` is not installed")
        install.assert_not_called()

    def test_timeout(self):
        self.assertEqual(self.run_smoke("sleep 30", timeout=1), "smoke command timed out after 1s")

    def test_environment_holds_no_write_token(self):
        self.assertIsNone(
            self.run_smoke(
                '! env | grep -q write-token && test "$GH_TOKEN" = read-only-token && test -d "$TMPDIR" '
                '&& test -n "$UV_CACHE_DIR"'
            )
        )

    def test_checkout_is_removed_when_it_fails(self):
        seen = []

        def broken(repo, workdir):
            seen.append(workdir)
            raise RuntimeError("clone failed")

        with mock.patch.object(smoke, "_checkout", broken), self.assertRaises(RuntimeError):
            smoke.run(REPO, "true", 5)
        self.assertFalse(seen[0].exists())


class CheckoutTest(unittest.TestCase):
    def test_clones_the_base_branch(self):
        done = subprocess.CompletedProcess([], 0, "", "")
        with (
            mock.patch.object(release_cut, "integration_branch", return_value="dev"),
            mock.patch.object(credentials, "env_for", return_value={}),
            mock.patch.object(dispatch, "run_bounded", return_value=done) as run,
        ):
            smoke._checkout(REPO, Path("/nowhere"))
        self.assertEqual(run.call_args.args[0], ["gh", "repo", "clone", REPO, "/nowhere", "--", "--branch", "dev"])
        failed = subprocess.CompletedProcess([], 1, "", "no access\n")
        with (
            mock.patch.object(release_cut, "integration_branch", return_value="dev"),
            mock.patch.object(credentials, "env_for", return_value={}),
            mock.patch.object(dispatch, "run_bounded", return_value=failed),
            self.assertRaisesRegex(RuntimeError, "clone of dev failed: no access"),
        ):
            smoke._checkout(REPO, Path("/nowhere"))


class DoctorTest(unittest.TestCase):
    def results(self, commands, probe):
        cfg = config.from_dict({"repos": {"enabled": [REPO]}, "smoke": {"commands": commands}})
        return doctor.check_smoke(doctor.Probes(smoke=probe), cfg)

    def test_no_command_configured_makes_no_checkout(self):
        with (
            mock.patch.object(smoke, "_checkout") as checkout,
            mock.patch.object(tmp_hygiene, "make_fleet_dir") as make,
        ):
            self.assertEqual(self.results({}, smoke.run), [])
            self.assertEqual(self.results({"acme/not-enabled": "true", REPO: " "}, smoke.run), [])
        checkout.assert_not_called()
        make.assert_not_called()

    def test_a_cause_is_a_fail_and_a_pass_is_ok(self):
        [bad] = self.results({REPO: "x"}, lambda *a: "missing shared library libcurl.so.4")
        self.assertEqual((bad.name, bad.status), ("smoke:acme/one", doctor.FAIL))
        self.assertIn("libcurl.so.4", bad.detail)
        [good] = self.results({REPO: "x"}, lambda *a: None)
        self.assertEqual(good.status, doctor.OK)
        [broken] = self.results({REPO: "x"}, mock.Mock(side_effect=RuntimeError("clone failed:\nno access")))
        self.assertEqual(broken.detail, "could not be run: clone failed: no access")

    def test_time_limit_must_be_positive(self):
        with self.assertRaises(config.ConfigError):
            config.from_dict({"smoke": {"timeout_seconds": 0}})


if __name__ == "__main__":
    unittest.main()
