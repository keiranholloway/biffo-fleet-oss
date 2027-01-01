import os
import json
import subprocess
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from consumer import dispatch
from consumer.test_no_verdict import Fake
from consumer import no_verdict


def completed(returncode=0, stdout="", stderr=""):
    return MagicMock(returncode=returncode, stdout=stdout, stderr=stderr)


FAKE_ENV = {**os.environ, "GH_TOKEN": "fake-token-for-tests"}


class CheckoutPrTest(unittest.TestCase):
    @patch("consumer.dispatch.env_for")
    @patch("consumer.dispatch._run")
    def test_happy_path_returns_a_real_temp_dir(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(0)
        workdir = dispatch.checkout_pr("owner/repo", "abc123")
        try:
            self.assertTrue(workdir.exists())
            self.assertTrue(str(workdir).startswith("/tmp") or "prosecutor-" in str(workdir))
        finally:
            dispatch.cleanup(workdir)

    @patch("consumer.dispatch.env_for")
    @patch("consumer.dispatch._run")
    def test_uses_the_correct_token_env_for_every_call(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(0)
        workdir = dispatch.checkout_pr("owner/repo", "abc123")
        dispatch.cleanup(workdir)
        mock_env.assert_called_with("owner/repo")
        for call in mock_run.call_args_list:
            self.assertEqual(call.kwargs.get("env"), FAKE_ENV)

    @patch("consumer.dispatch.env_for")
    @patch("consumer.dispatch._run")
    def test_clone_failure_raises_with_stderr(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(1, stderr="repo not found")
        with self.assertRaises(RuntimeError) as ctx:
            dispatch.checkout_pr("owner/repo", "abc123")
        self.assertIn("repo not found", str(ctx.exception))

    @patch("consumer.dispatch.env_for")
    @patch("consumer.dispatch._run")
    def test_fetch_failure_raises_after_successful_clone(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.side_effect = [completed(0), completed(1, stderr="unknown revision")]
        with self.assertRaises(RuntimeError) as ctx:
            dispatch.checkout_pr("owner/repo", "abc123")
        self.assertIn("unknown revision", str(ctx.exception))

    @patch("consumer.dispatch.env_for")
    @patch("consumer.dispatch._run")
    def test_checkout_failure_raises_after_successful_clone_and_fetch(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.side_effect = [completed(0), completed(0), completed(1, stderr="bad object")]
        with self.assertRaises(RuntimeError) as ctx:
            dispatch.checkout_pr("owner/repo", "abc123")
        self.assertIn("bad object", str(ctx.exception))

    @patch("consumer.dispatch.env_for")
    @patch("consumer.dispatch._run")
    def test_clone_failure_cleans_up_the_partially_created_tempdir(self, mock_run, mock_env):
        # The gap: abandoned empty tempdirs in /tmp, because a
        # caller's try/finally never starts until checkout_pr() actually returns -- it
        # can't clean up a workdir a failed checkout never handed back.
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(1, stderr="repo not found")
        real_mkdtemp = dispatch.tempfile.mkdtemp
        created = {}

        def spy_mkdtemp(*args, **kwargs):
            created["path"] = real_mkdtemp(*args, **kwargs)
            return created["path"]

        with patch("consumer.dispatch.tempfile.mkdtemp", side_effect=spy_mkdtemp):
            with self.assertRaises(RuntimeError):
                dispatch.checkout_pr("owner/repo", "abc123")
        self.assertFalse(Path(created["path"]).exists())


class CheckoutPrNotShallowTest(unittest.TestCase):
    @patch("consumer.dispatch.env_for")
    @patch("consumer.dispatch._run")
    def test_head_is_fetched_without_a_depth_limit(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(0)
        workdir = dispatch.checkout_pr("owner/repo", "abc123")
        dispatch.cleanup(workdir)
        fetches = [c.args[0] for c in mock_run.call_args_list if c.args[0][:2] == ["git", "fetch"]]
        self.assertEqual(fetches, [["git", "fetch", "origin", "abc123"]])
        for command in fetches:
            self.assertFalse(any(a.startswith("--depth") or a.startswith("--shallow") for a in command))

    @patch("consumer.dispatch.env_for")
    def test_checkout_leaves_the_repository_not_shallow(self, mock_env):
        mock_env.return_value = FAKE_ENV
        git_env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                   "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
        with tempfile.TemporaryDirectory() as tmp:
            origin = Path(tmp) / "origin"
            origin.mkdir()

            def git(*args, cwd=origin):
                return subprocess.run(["git", *args], cwd=cwd, env=git_env, check=True,
                                      capture_output=True, text=True).stdout.strip()

            git("init", "-q", "-b", "main")
            for n in range(3):
                (origin / "f.txt").write_text(str(n))
                git("add", "f.txt")
                git("commit", "-q", "-m", f"c{n}")
            head_sha = git("rev-parse", "HEAD")

            def real_run(args, cwd=None, env=None, timeout=None):
                if args[:3] == ["gh", "repo", "clone"]:
                    args = ["git", "clone", "-q", str(origin), args[4]]
                # Never the caller's directory: a relative path in a command must not land in this repository.
                return subprocess.run(args, cwd=cwd or tmp, env=git_env, capture_output=True, text=True)

            with patch("consumer.dispatch._run", side_effect=real_run):
                workdir = dispatch.checkout_pr("owner/repo", head_sha)
            try:
                self.assertEqual(git("rev-parse", "--is-shallow-repository", cwd=workdir), "false")
                self.assertEqual(git("rev-parse", "HEAD", cwd=workdir), head_sha)
            finally:
                dispatch.cleanup(workdir)


class NoCommittedGitlinkTest(unittest.TestCase):
    """A clone left inside the checkout gets committed as a gitlink; with no .gitmodules it breaks CI checkouts."""

    def test_the_repository_tracks_no_gitlink(self):
        root = Path(__file__).resolve().parent.parent
        if not (root / ".git").exists():
            self.skipTest("not a git checkout")
        listing = subprocess.run(["git", "ls-files", "--stage"], cwd=root, check=True,
                                 capture_output=True, text=True).stdout
        self.assertEqual([line.split("\t", 1)[1] for line in listing.splitlines() if line.startswith("160000 ")], [])


class WriteDispatchStatusTest(unittest.TestCase):
    def test_writes_repo_number_stage_and_a_timestamp(self):
        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp)
            (workdir / ".git").mkdir()
            dispatch.write_dispatch_status(workdir, "owner/repo", 42, "prosecuting")

            status = json.loads((workdir / ".git" / dispatch.DISPATCH_STATUS_FILENAME).read_text())
            self.assertEqual(status["repo"], "owner/repo")
            self.assertEqual(status["number"], 42)
            self.assertEqual(status["stage"], "prosecuting")
            self.assertIn("started_at", status)

    def test_missing_directory_is_swallowed_silently(self):
        # This is pure observability and must never be able to
        # fail or block the actual dispatch it's describing.
        dispatch.write_dispatch_status(Path("/nonexistent/definitely-not-a-real-dir"), "owner/repo", 1, "building")


class EveryAgentLaunchWritesStatusTest(unittest.TestCase):
    """The implementer, rebaser and decider never wrote the status
    file, so a watcher could name the issue for every stage but those."""

    # Launches that run in a checkout whose owner already wrote the status.
    REUSES_CALLERS_CHECKOUT = {
        ("dispatch.py", "verify_broken_verdict_independently"),  # the prosecutor's checkout
        ("core_upgrade.py", "run_upgrade"),  # the implementer's checkout
        ("build.py", "_run_keeping_work"),  # fix_broken_pr()'s checkout
        ("implement.py", "_run_keeping_work"),  # implement_issue()'s checkout
        ("rebase.py", "_run_marking_work"),  # resolve_conflict()'s checkout
    }

    def test_every_caller_of_an_agent_runner_writes_the_status_first(self):
        import ast
        import re

        def called(node):
            return getattr(node.func, "id", getattr(node.func, "attr", None)) if isinstance(node, ast.Call) else None

        trees = {p.name: ast.parse(p.read_text()) for p in Path(dispatch.__file__).parent.rglob("*.py")
                 if not p.name.startswith("test_")}
        functions = {name: [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)] for name, tree in trees.items()}
        runners = {
            f.name for fs in functions.values() for f in fs if f.name != "_is_agent_run"  # the detector, not a launch
            if any(isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value == "consumer.runner"
                   for n in ast.walk(f))
        }
        self.assertGreaterEqual(len(runners), 9, runners)

        launches, missing = set(), []
        for name, fs in functions.items():
            for f in fs:
                for call in (n for n in ast.walk(f) if called(n) in runners):
                    launches.add((name, f.name))
                    written = any(called(n) == "write_dispatch_status" and n.lineno < call.lineno for n in ast.walk(f))
                    if not written and (name, f.name) not in self.REUSES_CALLERS_CHECKOUT:
                        missing.append(f"{name}:{call.lineno} {f.name}() launches {called(call)}()")
        self.assertEqual(missing, [])
        self.assertLessEqual(self.REUSES_CALLERS_CHECKOUT, launches)


class DetectInstallCommandTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.workdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.workdir, True)

    def tearDown(self):
        dispatch.cleanup(self.workdir)

    def test_no_manifest_returns_none(self):
        self.assertIsNone(dispatch.detect_install_command(self.workdir))

    def test_package_json_alone_picks_npm_install(self):
        (self.workdir / "package.json").write_text("{}")
        self.assertEqual(dispatch.detect_install_command(self.workdir), ["npm", "install"])

    def test_package_lock_picks_npm_ci(self):
        (self.workdir / "package.json").write_text("{}")
        (self.workdir / "package-lock.json").write_text("{}")
        self.assertEqual(dispatch.detect_install_command(self.workdir), ["npm", "ci"])

    def test_yarn_lock_picks_yarn(self):
        (self.workdir / "package.json").write_text("{}")
        (self.workdir / "yarn.lock").write_text("")
        self.assertEqual(dispatch.detect_install_command(self.workdir), ["yarn", "install", "--frozen-lockfile"])

    def test_pnpm_lock_picks_pnpm_and_takes_priority_over_others(self):
        (self.workdir / "package.json").write_text("{}")
        (self.workdir / "package-lock.json").write_text("{}")
        (self.workdir / "yarn.lock").write_text("")
        (self.workdir / "pnpm-lock.yaml").write_text("")
        self.assertEqual(dispatch.detect_install_command(self.workdir), ["pnpm", "install", "--frozen-lockfile"])

    def test_platform_app_layout_installs_in_apps_frontend(self):
        wf = self.workdir / ".github" / "workflows"
        wf.mkdir(parents=True)
        (wf / "ci.yml").write_text(
            "jobs:\n  frontend:\n    runs-on: ubuntu-latest\n    defaults:\n      run:\n"
            "        working-directory: apps/frontend\n    steps:\n      - run: pnpm install --frozen-lockfile\n"
        )
        fe = self.workdir / "apps" / "frontend"
        fe.mkdir(parents=True)
        (fe / "package.json").write_text("{}")
        (fe / "pnpm-lock.yaml").write_text("")
        self.assertEqual(dispatch.detect_install_dir(self.workdir), fe)
        self.assertEqual(dispatch.detect_install_command(self.workdir), ["pnpm", "install", "--frozen-lockfile"])

    def test_apps_lockfile_without_ci_hint(self):
        fe = self.workdir / "apps" / "web"
        fe.mkdir(parents=True)
        (fe / "pnpm-lock.yaml").write_text("")
        self.assertEqual(dispatch.detect_install_dir(self.workdir), fe)

    def test_root_manifest_wins_over_apps(self):
        (self.workdir / "package.json").write_text("{}")
        fe = self.workdir / "apps" / "frontend"
        fe.mkdir(parents=True)
        (fe / "pnpm-lock.yaml").write_text("")
        self.assertEqual(dispatch.detect_install_dir(self.workdir), self.workdir)
        self.assertEqual(dispatch.detect_install_command(self.workdir), ["npm", "install"])


class InstallDependenciesTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.workdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.workdir, True)

    def tearDown(self):
        dispatch.cleanup(self.workdir)

    def test_no_manifest_skips_without_running_anything(self):
        with patch("consumer.dispatch._run") as mock_run:
            status = dispatch.install_dependencies(self.workdir)
        mock_run.assert_not_called()
        self.assertIn("skipped", status)

    @patch("consumer.dispatch._run")
    def test_successful_install_reports_success(self, mock_run):
        (self.workdir / "package.json").write_text("{}")
        (self.workdir / "package-lock.json").write_text("{}")
        mock_run.return_value = completed(0)
        status = dispatch.install_dependencies(self.workdir)
        self.assertIn("npm ci", status)
        self.assertIn("succeeded", status)
        call = mock_run.call_args
        self.assertEqual(call.args[0], ["npm", "ci"])
        self.assertEqual(call.kwargs.get("cwd"), self.workdir)

    @patch("consumer.dispatch._run")
    def test_failed_install_reports_failure_but_does_not_raise(self, mock_run):
        (self.workdir / "package.json").write_text("{}")
        mock_run.return_value = completed(1, stderr="registry unreachable")
        status = dispatch.install_dependencies(self.workdir)
        self.assertIn("failed", status)
        self.assertIn("proceeding without installed deps", status)

    @patch("consumer.dispatch._run")
    def test_timeout_is_caught_and_reported_not_raised(self, mock_run):
        import subprocess as sp
        (self.workdir / "package.json").write_text("{}")
        mock_run.side_effect = sp.TimeoutExpired(cmd="npm install", timeout=300)
        status = dispatch.install_dependencies(self.workdir, timeout=300)
        self.assertIn("timed out", status)
        self.assertIn("proceeding without installed deps", status)

    def _git_workdir(self):
        import subprocess as sp
        sp.run(["git", "init", "-q", str(self.workdir)], check=True)

    @patch("consumer.credentials.packages_token_for", return_value="tok123")
    @patch("consumer.dispatch._run")
    def test_org_scoped_dependency_gets_npmrc_token_and_git_exclude(self, mock_run, _tok):
        import subprocess as sp
        self._git_workdir()
        (self.workdir / "package.json").write_text('{"dependencies": {"@example-org/ui": "1.0.0"}}')
        mock_run.return_value = completed(0)
        dispatch.install_dependencies(self.workdir, {"X": "1"}, repo_full_name="example-org/app")
        npmrc = (self.workdir / ".npmrc").read_text()
        self.assertIn("@example-org:registry=https://npm.pkg.github.com", npmrc)
        self.assertIn("//npm.pkg.github.com/:_authToken=${NODE_AUTH_TOKEN}", npmrc)
        self.assertEqual(mock_run.call_args.kwargs["env"]["NODE_AUTH_TOKEN"], "tok123")
        self.assertEqual(mock_run.call_args.kwargs["env"]["X"], "1")
        status = sp.run(["git", "status", "--porcelain"], cwd=self.workdir, capture_output=True, text=True).stdout
        self.assertNotIn(".npmrc", status)

    @patch("consumer.credentials.packages_token_for", return_value=None)
    @patch("consumer.dispatch._run")
    def test_org_scoped_without_packages_token_leaves_node_auth_unset(self, mock_run, _tok):
        self._git_workdir()
        (self.workdir / "package.json").write_text('{"dependencies": {"@example-org/ui": "1.0.0"}}')
        mock_run.return_value = completed(0)
        dispatch.install_dependencies(self.workdir, {"NODE_AUTH_TOKEN": "inst"}, repo_full_name="example-org/app")
        self.assertNotIn("NODE_AUTH_TOKEN", mock_run.call_args.kwargs["env"])

    @patch("consumer.credentials.gh_token_for", return_value="tok123")
    @patch("consumer.dispatch._run")
    def test_no_org_scoped_dependency_gets_no_npmrc(self, mock_run, _tok):
        self._git_workdir()
        (self.workdir / "package.json").write_text('{"dependencies": {"left-pad": "1.0.0"}}')
        mock_run.return_value = completed(0)
        dispatch.install_dependencies(self.workdir, {"X": "1"}, repo_full_name="example-org/app")
        self.assertFalse((self.workdir / ".npmrc").exists())
        self.assertNotIn("NODE_AUTH_TOKEN", mock_run.call_args.kwargs["env"])


class ProcessFailureDetailTest(unittest.TestCase):
    def test_stdout_only_is_included(self):
        detail = dispatch.process_failure_detail(completed(1, stdout="verify failed: lint\n"))
        self.assertIn("verify failed: lint", detail)

    def test_stderr_only_is_included(self):
        detail = dispatch.process_failure_detail(completed(1, stderr="fatal: not a git repository\n"))
        self.assertIn("fatal: not a git repository", detail)

    def test_both_streams_are_combined_not_just_one(self):
        # The gap, against a repo's own pre-push hook: the real
        # failing check ("verify failed: <check>") went to stdout, and only the hook's
        # generic wrapper message went to stderr -- surfacing stderr alone silently
        # dropped the one line that actually explains the failure.
        detail = dispatch.process_failure_detail(
            completed(1, stdout="verify failed: lint\n", stderr="blocked by the local gate above\n")
        )
        self.assertIn("verify failed: lint", detail)
        self.assertIn("blocked by the local gate above", detail)

    def test_neither_stream_gives_empty_string_not_a_crash(self):
        self.assertEqual(dispatch.process_failure_detail(completed(1)), "")


class AgentOutputPathTest(unittest.TestCase):
    def test_returns_a_path_named_for_the_prefix(self):
        path = dispatch.agent_output_path("builder")
        try:
            self.assertEqual(path.name, "builder-output.json")
        finally:
            dispatch.cleanup(path.parent)

    def test_never_inside_a_given_subject_workdir(self):
        # Fail-first target: builder-output.json,
        # implementer-output.json and rebaser-output.json all ended up committed to
        # `dev` because the output path used to live inside the checked-out subject
        # repo, where `git add -A` could reach it.
        import tempfile
        workdir = Path(tempfile.mkdtemp(prefix="subject-"))
        self.addCleanup(shutil.rmtree, workdir, True)
        try:
            path = dispatch.agent_output_path("builder")
            try:
                self.assertFalse(path.is_relative_to(workdir))
            finally:
                dispatch.cleanup(path.parent)
        finally:
            dispatch.cleanup(workdir)

    def test_two_calls_get_two_separate_directories(self):
        path_a = dispatch.agent_output_path("builder")
        path_b = dispatch.agent_output_path("builder")
        try:
            self.assertNotEqual(path_a.parent, path_b.parent)
        finally:
            dispatch.cleanup(path_a.parent)
            dispatch.cleanup(path_b.parent)


class ReadResultTextTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.workdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.workdir, True)

    def tearDown(self):
        dispatch.cleanup(self.workdir)

    def test_extracts_the_result_field(self):
        path = self.workdir / "out.json"
        path.write_text('{"result": "some real reasoning here"}')
        self.assertEqual(dispatch.read_result_text(path), "some real reasoning here")

    def test_missing_result_field_says_so_rather_than_crashing(self):
        path = self.workdir / "out.json"
        path.write_text('{"other_field": "x"}')
        self.assertIn("no 'result' field", dispatch.read_result_text(path))

    def test_malformed_json_says_so_rather_than_crashing(self):
        path = self.workdir / "out.json"
        path.write_text("not json")
        self.assertIn("could not read", dispatch.read_result_text(path))

    def test_missing_file_says_so_rather_than_crashing(self):
        path = self.workdir / "does-not-exist.json"
        self.assertIn("could not read", dispatch.read_result_text(path))


class RunProsecutionTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.workdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.workdir, True)

    def tearDown(self):
        dispatch.cleanup(self.workdir)

    @patch("consumer.dispatch.agent_output_path")
    @patch("consumer.dispatch.agent_env_for")
    @patch("consumer.dispatch._run")
    def test_happy_path_returns_token_and_full_text(self, mock_run, mock_env, mock_output_path):
        mock_env.return_value = FAKE_ENV
        mock_output_path.return_value = self.workdir / "prosecutor-output.json"
        (self.workdir / "prosecutor-output.json").write_text('{"result": "I checked X and Y.\\nVERDICT: SURVIVES"}')
        mock_run.side_effect = [completed(0), completed(0, stdout="SURVIVES\n")]
        token, full_text = dispatch.run_prosecution(self.workdir, "verify this", "owner/repo")
        self.assertEqual(token, "SURVIVES")
        self.assertIn("I checked X and Y", full_text)
        # Fail-first target: the output path used to be
        # workdir / "prosecutor-output.json", constructed inline, never via this helper.
        mock_output_path.assert_called_once_with("prosecutor")

    @patch("consumer.dispatch.agent_output_path")
    @patch("consumer.dispatch.agent_env_for")
    @patch("consumer.dispatch._run")
    def test_run_prosecutor_invoked_from_orchestrator_home_with_workdir_as_subject_arg(self, mock_run, mock_env, mock_output_path):
        # This repo's own tooling (consumer/runner/, the agent definition) must run
        # from ORCHESTRATOR_HOME, not from `workdir` -- workdir is a separately cloned
        # subject repo that, for any repo other than this one, would not contain a copy
        # of this tooling at all.
        mock_env.return_value = FAKE_ENV
        mock_output_path.return_value = self.workdir / "prosecutor-output.json"
        (self.workdir / "prosecutor-output.json").write_text('{"result": "VERDICT: SURVIVES"}')
        mock_run.side_effect = [completed(0), completed(0, stdout="SURVIVES\n")]
        dispatch.run_prosecution(self.workdir, "verify this", "owner/repo")

        run_call = mock_run.call_args_list[0]
        args, kwargs = run_call
        self.assertEqual(kwargs.get("cwd"), dispatch.ORCHESTRATOR_HOME)
        self.assertEqual(kwargs.get("env"), FAKE_ENV)
        script_args = args[0]
        self.assertEqual(script_args[1:4], ["-m", "consumer.runner", "prosecutor"])
        self.assertEqual(script_args[-1], str(self.workdir))

        extract_call = mock_run.call_args_list[1]
        extract_args, extract_kwargs = extract_call
        self.assertEqual(extract_kwargs.get("cwd"), dispatch.ORCHESTRATOR_HOME)

    @patch("consumer.dispatch.agent_env_for")
    @patch("consumer.dispatch._run")
    def test_run_prosecutor_nonzero_exit_returns_none_with_explanation(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(1)
        token, full_text = dispatch.run_prosecution(self.workdir, "verify this", "owner/repo")
        self.assertIsNone(token)
        self.assertIn("no output at all", full_text)

    @patch("consumer.dispatch.agent_env_for")
    @patch("consumer.dispatch._run")
    def test_output_file_missing_despite_exit_zero_returns_none(self, mock_run, mock_env):
        # A real, previously-costly failure shape: the script exits 0 but produced
        # nothing (e.g. claude crashed before writing anything at all).
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(0)
        token, full_text = dispatch.run_prosecution(self.workdir, "verify this", "owner/repo")
        self.assertIsNone(token)
        self.assertIn("no output at all", full_text)

    @patch("consumer.dispatch.agent_output_path")
    @patch("consumer.dispatch.agent_env_for")
    @patch("consumer.dispatch._run")
    def test_extract_verdict_nonzero_exit_returns_none_but_keeps_full_text(self, mock_run, mock_env, mock_output_path):
        # The gap: extraction can fail (or find
        # nothing) while the prosecutor still said something real -- that reasoning
        # must survive even though there's no token.
        mock_env.return_value = FAKE_ENV
        mock_output_path.return_value = self.workdir / "prosecutor-output.json"
        (self.workdir / "prosecutor-output.json").write_text('{"result": "reasoning with no VERDICT line"}')
        mock_run.side_effect = [completed(0), completed(1, stderr="no VERDICT line found")]
        token, full_text = dispatch.run_prosecution(self.workdir, "verify this", "owner/repo")
        self.assertIsNone(token)
        self.assertIn("reasoning with no VERDICT line", full_text)


class BuildBriefTest(unittest.TestCase):
    def test_includes_the_title_as_the_claim(self):
        brief = dispatch.build_brief("fix: the checkout race", Path("/tmp/some-workdir"))
        self.assertIn("fix: the checkout race", brief)

    def test_instructs_unrelated_findings_must_not_force_broken_or_incomplete(self):
        # The gap (BROKEN, and again SURVIVES-INCOMPLETE on real
        # prosecutions): an unrelated finding must never downgrade
        # an otherwise-sound claim's own verdict, in either direction.
        brief = dispatch.build_brief("some claim", Path("/tmp/some-workdir"))
        self.assertIn("BROKEN", brief)
        self.assertIn("SURVIVES-INCOMPLETE", brief)

    def test_instructs_the_unrelated_defect_block_format(self):
        brief = dispatch.build_brief("some claim", Path("/tmp/some-workdir"))
        self.assertIn("### Unrelated defect found", brief)

    def test_includes_the_subject_repos_absolute_path(self):
        # Required now that the prosecutor's own cwd is the orchestrator's checkout, not
        # the repo under test -- it has no other way to find the subject.
        brief = dispatch.build_brief("some claim", Path("/tmp/some-workdir"))
        self.assertIn("/tmp/some-workdir", brief)

    def test_install_status_included_when_given(self):
        brief = dispatch.build_brief("some claim", Path("/tmp/some-workdir"), "npm ci succeeded")
        self.assertIn("npm ci succeeded", brief)

    def test_no_install_status_line_when_omitted(self):
        brief = dispatch.build_brief("some claim", Path("/tmp/some-workdir"))
        self.assertNotIn("Dependency install status", brief)

    def test_instructs_the_claim_is_a_problem_the_pr_claims_to_have_fixed(self):
        # Seen repeatedly: the prosecutor correctly confirmed the described problem
        # was gone, then still verdicted BROKEN because "the claim does not hold" read as
        # the literal problem statement being false. This instruction is the fix.
        brief = dispatch.build_brief("X is dropped from Y", Path("/tmp/some-workdir"))
        self.assertIn("PROBLEM the PR claims to have fixed", brief)
        self.assertIn("no longer exists in this checkout, that is a SUCCESSFUL fix", brief)
        self.assertIn("never BROKEN", brief)


class ProsecutePrUsesScopedBriefTest(unittest.TestCase):
    @patch("consumer.dispatch.env_for")
    @patch("consumer.dispatch.install_dependencies")
    @patch("consumer.dispatch.post_comment")
    @patch("consumer.dispatch.run_prosecution")
    @patch("consumer.dispatch.checkout_pr")
    @patch("consumer.dispatch.cleanup")
    def test_passes_a_brief_built_from_the_title_not_a_generic_one(
        self, mock_cleanup, mock_checkout, mock_run_pros, mock_comment, mock_install, mock_env
    ):
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run_pros.return_value = ("SURVIVES", "reasoning")
        mock_install.return_value = "no package manifest found -- install skipped"
        mock_env.return_value = FAKE_ENV

        dispatch.prosecute_pr("owner/repo", 5, "abc123", "docs: trivial readme fix")

        passed_brief = mock_run_pros.call_args[0][1]
        self.assertIn("docs: trivial readme fix", passed_brief)

    @patch("consumer.dispatch.env_for")
    @patch("consumer.dispatch.install_dependencies")
    @patch("consumer.dispatch.post_comment")
    @patch("consumer.dispatch.run_prosecution")
    @patch("consumer.dispatch.checkout_pr")
    @patch("consumer.dispatch.cleanup")
    def test_install_runs_before_prosecution_and_its_status_reaches_the_brief(
        self, mock_cleanup, mock_checkout, mock_run_pros, mock_comment, mock_install, mock_env
    ):
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run_pros.return_value = ("SURVIVES", "reasoning")
        mock_install.return_value = "npm ci succeeded"
        mock_env.return_value = FAKE_ENV

        dispatch.prosecute_pr("owner/repo", 5, "abc123", "a claim")

        mock_install.assert_called_once()
        self.assertEqual(mock_install.call_args[0][0], Path("/tmp/fake-workdir"))
        passed_brief = mock_run_pros.call_args[0][1]
        self.assertIn("npm ci succeeded", passed_brief)


class IssueTextClaimTest(unittest.TestCase):
    @patch("consumer.closure.env_for", return_value=FAKE_ENV)
    @patch("consumer.closure._run")
    def test_referenced_issue_title_and_body_become_the_claim(self, mock_run, mock_env):
        mock_run.return_value = subprocess.CompletedProcess(
            [], 0, stdout=json.dumps({"title": "Issue title", "body": "Acceptance: it works"}), stderr=""
        )
        text = dispatch.fetch_claim_text("owner/repo", "feat: pr title", "Refs #12\n\nbody")
        self.assertIn("Issue title", text)
        self.assertIn("Acceptance: it works", text)
        self.assertIn("12", mock_run.call_args[0][0])
        brief = dispatch.build_brief("feat: pr title", Path("/tmp/w"), "", text)
        self.assertIn("Acceptance: it works", brief)

    @patch("consumer.dispatch._run")
    def test_no_issue_reference_falls_back_to_pr_title_without_calling_gh(self, mock_run):
        self.assertEqual(dispatch.fetch_claim_text("owner/repo", "feat: pr title", "no ref"), "feat: pr title")
        self.assertEqual(dispatch.fetch_claim_text("owner/repo", "feat: pr title", None), "feat: pr title")
        mock_run.assert_not_called()

    @patch("consumer.reads.sleep")
    @patch("consumer.closure.env_for", return_value=FAKE_ENV)
    @patch("consumer.closure._run")
    def test_failed_or_garbled_fetch_is_left_for_redelivery_not_the_pr_title(self, mock_run, mock_env, _sleep):
        # The PR title is a weaker claim than the issue's Done-when: a fetch that failed must not substitute it,
        # or a SURVIVES merges a PR short of the issue (#1165). A real "not an issue" still falls back.
        from consumer import pool

        for result in (subprocess.CompletedProcess([], 1, stdout="", stderr="boom"),
                       subprocess.CompletedProcess([], 0, stdout="not json", stderr="")):
            mock_run.return_value = result
            with self.assertRaises(pool.RecordUnread):
                dispatch.fetch_claim_text("owner/repo", "t", "Refs #12")
            pool.clear_deferred()
            self.assertTrue(mock_run.called)  # the issue read itself failed, not some other unmocked call
            mock_run.reset_mock()

    @patch("consumer.closure.fetch_issue", return_value={"title": "Issue title", "body": "Do X"})
    @patch("consumer.dispatch.env_for", return_value=FAKE_ENV)
    @patch("consumer.dispatch.install_dependencies", return_value="")
    @patch("consumer.dispatch.post_comment")
    @patch("consumer.dispatch.run_prosecution", return_value=("SURVIVES", "r"))
    @patch("consumer.dispatch.checkout_pr", return_value=Path("/tmp/fake-workdir"))
    @patch("consumer.dispatch.cleanup")
    def test_prosecute_pr_brief_carries_issue_text(self, *mocks):
        run_pros = mocks[2]
        dispatch.prosecute_pr("owner/repo", 5, "abc", "pr title", "Refs #3")
        self.assertIn("Do X", run_pros.call_args[0][1])


class FormatCommentTest(unittest.TestCase):
    def test_with_a_token_names_it_plainly(self):
        body = dispatch.format_comment("BROKEN", "the reasoning")
        self.assertIn("**BROKEN**", body)
        self.assertIn("the reasoning", body)

    def test_without_a_token_says_none_rather_than_omitting_the_line(self):
        body = dispatch.format_comment(None, "why nothing was found")
        self.assertIn("**NONE**", body)
        self.assertIn("why nothing was found", body)


class PostCommentTest(unittest.TestCase):
    @patch("consumer.dispatch.env_for")
    @patch("consumer.dispatch._run")
    def test_success_returns_true(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(0)
        self.assertTrue(dispatch.post_comment("owner/repo", 5, "body"))

    @patch("consumer.dispatch.env_for")
    @patch("consumer.dispatch._run")
    def test_failure_returns_false_not_raises(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(1, stderr="not found")
        self.assertFalse(dispatch.post_comment("owner/repo", 5, "body"))


class ProsecutePrTest(unittest.TestCase):
    @patch("consumer.dispatch.dispatch_prosecutor_defects")
    @patch("consumer.dispatch.env_for")
    @patch("consumer.dispatch.install_dependencies")
    @patch("consumer.dispatch.post_comment")
    @patch("consumer.dispatch.run_prosecution")
    @patch("consumer.dispatch.checkout_pr")
    @patch("consumer.dispatch.cleanup")
    def test_happy_path_comments_with_reasoning_and_returns_token(
        self, mock_cleanup, mock_checkout, mock_run_pros, mock_comment, mock_install, mock_env, mock_defects
    ):
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run_pros.return_value = ("SURVIVES", "here is why")
        mock_install.return_value = "no package manifest found -- install skipped"
        mock_env.return_value = FAKE_ENV

        token = dispatch.prosecute_pr("owner/repo", 5, "abc123", "a test claim")

        self.assertEqual(token, "SURVIVES")
        mock_comment.assert_called_once()
        posted_body = mock_comment.call_args[0][2]
        self.assertIn("SURVIVES", posted_body)
        self.assertIn("here is why", posted_body)
        mock_cleanup.assert_called_once_with(Path("/tmp/fake-workdir"))

    @patch("consumer.dispatch.dispatch_prosecutor_defects")
    @patch("consumer.dispatch.env_for")
    @patch("consumer.dispatch.install_dependencies")
    @patch("consumer.dispatch.post_comment")
    @patch("consumer.dispatch.run_prosecution")
    @patch("consumer.dispatch.checkout_pr")
    @patch("consumer.dispatch.cleanup")
    def test_no_verdict_still_comments_with_the_reasoning(
        self, mock_cleanup, mock_checkout, mock_run_pros, mock_comment, mock_install, mock_env, mock_defects
    ):
        # The gap: a bare "no verdict" used to post nothing at
        # all, leaving no way to see why -- it must now always comment.
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run_pros.return_value = (None, "ran out of turns before concluding")
        mock_install.return_value = "no package manifest found -- install skipped"
        mock_env.return_value = FAKE_ENV

        token = dispatch.prosecute_pr("owner/repo", 5, "abc123", "a test claim")

        self.assertIsNone(token)
        mock_comment.assert_called_once()
        self.assertIn("ran out of turns", mock_comment.call_args[0][2])

    @patch("consumer.dispatch.dispatch_prosecutor_defects")
    @patch("consumer.dispatch.env_for")
    @patch("consumer.dispatch.install_dependencies")
    @patch("consumer.dispatch.post_comment")
    @patch("consumer.dispatch.run_prosecution")
    @patch("consumer.dispatch.checkout_pr")
    @patch("consumer.dispatch.cleanup")
    def test_cleanup_runs_even_if_prosecution_raises(
        self, mock_cleanup, mock_checkout, mock_run_pros, mock_comment, mock_install, mock_env, mock_defects
    ):
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run_pros.side_effect = RuntimeError("boom")
        mock_install.return_value = "no package manifest found -- install skipped"
        mock_env.return_value = FAKE_ENV

        with self.assertRaises(RuntimeError):
            dispatch.prosecute_pr("owner/repo", 5, "abc123", "a test claim")

        mock_cleanup.assert_called_once_with(Path("/tmp/fake-workdir"))
        mock_defects.assert_not_called()

    @patch("consumer.dispatch.verify_broken_verdict_independently")
    @patch("consumer.dispatch.dispatch_prosecutor_defects")
    @patch("consumer.dispatch.env_for")
    @patch("consumer.dispatch.install_dependencies")
    @patch("consumer.dispatch.post_comment")
    @patch("consumer.dispatch.run_prosecution")
    @patch("consumer.dispatch.checkout_pr")
    @patch("consumer.dispatch.cleanup")
    def test_dispatches_unrelated_defects_after_commenting_regardless_of_token(
        self, mock_cleanup, mock_checkout, mock_run_pros, mock_comment, mock_install, mock_env, mock_defects, mock_verify
    ):
        # Deliberately decoupled from the verdict: a BROKEN claim can still carry a real,
        # separately-filed unrelated defect -- this must run every time full_text exists,
        # never gated on what the token turned out to be.
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run_pros.return_value = ("BROKEN", "the claim fails, and separately:\n\n### Unrelated defect found\nx\ny")
        mock_install.return_value = "no package manifest found -- install skipped"
        mock_env.return_value = FAKE_ENV
        mock_verify.return_value = (False, "closer agrees it's still broken")

        token = dispatch.prosecute_pr("owner/repo", 5, "abc123", "a test claim")

        self.assertEqual(token, "BROKEN")
        mock_defects.assert_called_once_with(
            "owner/repo", 5, "the claim fails, and separately:\n\n### Unrelated defect found\nx\ny", ()
        )

    @patch("consumer.dispatch.verify_broken_verdict_independently")
    @patch("consumer.dispatch.dispatch_prosecutor_defects")
    @patch("consumer.dispatch.env_for")
    @patch("consumer.dispatch.install_dependencies")
    @patch("consumer.dispatch.post_comment")
    @patch("consumer.dispatch.run_prosecution")
    @patch("consumer.dispatch.checkout_pr")
    @patch("consumer.dispatch.cleanup")
    def test_closer_confirms_still_broken_leaves_verdict_alone(
        self, mock_cleanup, mock_checkout, mock_run_pros, mock_comment, mock_install, mock_env, mock_defects, mock_verify
    ):
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run_pros.return_value = ("BROKEN", "genuinely still broken")
        mock_install.return_value = ""
        mock_env.return_value = FAKE_ENV
        mock_verify.return_value = (False, "closer agrees: still not done")

        token = dispatch.prosecute_pr("owner/repo", 5, "abc123", "a test claim")

        self.assertEqual(token, "BROKEN")
        posted_body = mock_comment.call_args[0][2]
        self.assertNotIn("overrode this BROKEN verdict", posted_body)

    @patch("consumer.dispatch.verify_broken_verdict_independently")
    @patch("consumer.dispatch.dispatch_prosecutor_defects")
    @patch("consumer.dispatch.env_for")
    @patch("consumer.dispatch.install_dependencies")
    @patch("consumer.dispatch.post_comment")
    @patch("consumer.dispatch.run_prosecution")
    @patch("consumer.dispatch.checkout_pr")
    @patch("consumer.dispatch.cleanup")
    def test_closer_independently_confirms_resolved_overrides_to_survives(
        self, mock_cleanup, mock_checkout, mock_run_pros, mock_comment, mock_install, mock_env, mock_defects, mock_verify
    ):
        # The fix: a prosecutor
        # BROKEN on an already-fixed problem gets a second, differently-framed opinion
        # before it's trusted, same as triage's LOOKS_DONE -> closer.
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run_pros.return_value = ("BROKEN", "the claim describes a defect already fixed here")
        mock_install.return_value = ""
        mock_env.return_value = FAKE_ENV
        mock_verify.return_value = (True, "closer independently confirms: this is done")

        token = dispatch.prosecute_pr("owner/repo", 5, "abc123", "a test claim")

        self.assertEqual(token, "SURVIVES")
        posted_body = mock_comment.call_args[0][2]
        self.assertIn("overrode this BROKEN verdict to SURVIVES", posted_body)
        self.assertIn("closer independently confirms: this is done", posted_body)

    @patch("consumer.dispatch.verify_broken_verdict_independently")
    @patch("consumer.dispatch.dispatch_prosecutor_defects")
    @patch("consumer.dispatch.env_for")
    @patch("consumer.dispatch.install_dependencies")
    @patch("consumer.dispatch.post_comment")
    @patch("consumer.dispatch.run_prosecution")
    @patch("consumer.dispatch.checkout_pr")
    @patch("consumer.dispatch.cleanup")
    def test_survives_verdict_never_triggers_the_independent_check(
        self, mock_cleanup, mock_checkout, mock_run_pros, mock_comment, mock_install, mock_env, mock_defects, mock_verify
    ):
        # Cost discipline: only a BROKEN verdict is suspicious enough to warrant a second
        # full closer dispatch -- every other token must not pay for it.
        mock_checkout.return_value = Path("/tmp/fake-workdir")
        mock_run_pros.return_value = ("SURVIVES", "clean pass")
        mock_install.return_value = ""
        mock_env.return_value = FAKE_ENV

        token = dispatch.prosecute_pr("owner/repo", 5, "abc123", "a test claim")

        self.assertEqual(token, "SURVIVES")
        mock_verify.assert_not_called()


class VerifyBrokenVerdictIndependentlyTest(unittest.TestCase):
    @patch("consumer.closure.run_closure_check")
    @patch("consumer.closure.build_closure_brief")
    def test_close_verdict_from_closer_overrides(self, mock_brief, mock_run):
        mock_brief.return_value = "a brief"
        mock_run.return_value = ("CLOSE", "confirmed resolved")

        overridden, text = dispatch.verify_broken_verdict_independently(
            "owner/repo", "some claim", Path("/tmp/fake-workdir"),
            pr_number=3, head_sha="abc",
        )

        self.assertTrue(overridden)
        self.assertEqual(text, "confirmed resolved")

    @patch("consumer.closure.run_closure_check")
    @patch("consumer.closure.build_closure_brief")
    def test_not_close_never_overrides(self, mock_brief, mock_run):
        mock_brief.return_value = "a brief"
        mock_run.return_value = ("NOT_CLOSE", "still a real gap")

        overridden, _ = dispatch.verify_broken_verdict_independently(
            "owner/repo", "some claim", Path("/tmp/fake-workdir"),
            pr_number=3, head_sha="abc",
        )

        self.assertFalse(overridden)

    @patch("consumer.closure.run_closure_check")
    @patch("consumer.closure.build_closure_brief")
    def test_no_verdict_never_overrides(self, mock_brief, mock_run):
        # Fail toward keeping the block, never toward silently overriding a real defect.
        mock_brief.return_value = "a brief"
        mock_run.return_value = (None, "ran out of turns")

        fake, result = Fake(self), {}

        overridden, _ = dispatch.verify_broken_verdict_independently(
            "owner/repo", "some claim", Path("/tmp/fake-workdir"),
            pr_number=3, head_sha="abc", result=result,
        )

        self.assertFalse(overridden)
        self.assertEqual(mock_run.call_count, 2)
        self.assertTrue(no_verdict.waited(result["waiting"]))
        self.assertEqual(fake.needs_human, [])

    @patch("consumer.closure.run_closure_check")
    @patch("consumer.closure.build_closure_brief")
    def test_owner_comments_reach_closer_brief(self, mock_brief, mock_run):
        mock_brief.return_value = "a brief"
        mock_run.return_value = ("NOT_CLOSE", "x")

        dispatch.verify_broken_verdict_independently(
            "owner/repo", "some claim", Path("/tmp/fake-workdir"), "", "OWNER DECISION",
            pr_number=3, head_sha="abc",
        )

        self.assertEqual(mock_brief.call_args.kwargs.get("owner_comments_text"), "OWNER DECISION")


if __name__ == "__main__":
    unittest.main()


class ScopeUnitNameTest(unittest.TestCase):
    def test_runner_scope_is_named_after_the_agent(self):
        unit = dispatch._scope_unit(["python", "-m", "consumer.runner", "implementer", "brief", "out", "wd"])
        self.assertRegex(unit, r"^fleet-agent-implementer-[0-9a-f]{12}$")

    def test_legacy_script_scope_is_named_after_the_script(self):
        unit = dispatch._scope_unit(["sh", "/x/bin/run_builder.sh", "brief"])
        self.assertTrue(unit.startswith("fleet-agent-builder-"))
