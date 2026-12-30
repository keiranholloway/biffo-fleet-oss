"""The package manifest, the `biffo-fleet` command, the single agent runner and self-deploy's dependency sync."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from consumer import cli, dispatch, runner, self_deploy

REPO = Path(__file__).resolve().parent.parent

STUB_CLAUDE = """#!/bin/sh
# stub `claude`: records its argv and cwd as the agent's --output-format json result
python3 - "$@" <<'PY'
import json, os, sys
print(json.dumps({"result": "stub ran\\nVERDICT: DONE", "argv": sys.argv[1:], "cwd": os.getcwd(),
                  "no_background": os.environ.get("CLAUDE_CODE_DISABLE_BACKGROUND_TASKS")}))
PY
"""


def stub_env(tmp: Path) -> dict:
    bindir = tmp / "stubbin"
    bindir.mkdir()
    claude = bindir / "claude"
    claude.write_text(STUB_CLAUDE)
    claude.chmod(0o755)
    return {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"}


class ManifestTest(unittest.TestCase):
    def setUp(self):
        self.meta = tomllib.loads((REPO / "pyproject.toml").read_text())

    def test_python_and_dependencies(self):
        project = self.meta["project"]
        self.assertEqual(project["requires-python"], ">=3.13")
        self.assertEqual(sorted(d.lower() for d in project["dependencies"]), ["boto3", "pyyaml"])

    def test_console_script_and_package_data(self):
        self.assertEqual(self.meta["project"]["scripts"]["biffo-fleet"], "consumer.cli:main")
        included = self.meta["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
        for source in (".claude/agents", ".claude/settings", "bin/agent-gh", "bin/tmp_guard.py"):
            self.assertIn(source, included)
            self.assertTrue((REPO / source).exists(), source)

    def test_the_wheel_carries_the_whole_terraform_module(self):
        included = self.meta["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
        module = REPO / "deploy" / "terraform"
        sources = [f"deploy/terraform/{p.name}" for p in [*module.glob("*.tf"), module / ".terraform.lock.hcl"]]
        for source in sources:
            self.assertEqual(included.get(source), f"consumer/_data/{source}", source)
        # Single files only: a directory would sweep a local .terraform/ or state file into the wheel.
        self.assertTrue(all((REPO / s).is_file() for s in included if s.startswith("deploy")))
        # Force-including a package's file moves it out of the package, breaking `import webhook.rules`.
        self.assertFalse([s for s in included if s.startswith(("consumer", "verdict", "webhook"))])

    def test_the_ingress_code_is_an_importable_package(self):
        # consumer imports webhook.rules, so it must ship as a top-level package, not as data.
        self.assertIn("webhook", self.meta["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"])

    def test_requirements_txt_is_not_the_manifest(self):
        self.assertEqual(self_deploy.DEPENDENCY_MANIFESTS, ("pyproject.toml",))
        self.assertEqual(sorted(d.lower() for d in self_deploy.project_dependencies(REPO / "pyproject.toml")),
                         ["boto3", "pyyaml"])


class CliTest(unittest.TestCase):
    def test_run_and_agent_subcommands_exist(self):
        parser = cli.build_parser()
        self.assertEqual(parser.parse_args(["run"]).command, "run")
        self.assertEqual(parser.parse_args(["agent", "builder", "b", "o", "s"]).agent, "builder")

    def test_run_starts_the_poller(self):
        with mock.patch("consumer.poll.main", return_value=0) as poll_main:
            self.assertEqual(cli.main(["run"]), 0)
        poll_main.assert_called_once_with([])


class RunnerTest(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.tmp = Path(holder.name)
        self.out = self.tmp / "out.json"
        self.subject = self.tmp / "subject"
        self.subject.mkdir()

    def test_every_agent_has_a_packaged_brief_and_settings(self):
        home = runner.agent_home()
        for agent in runner.AGENTS:
            self.assertTrue((home / ".claude" / "agents" / f"{agent}.md").is_file(), agent)
            packaged = home / ".claude" / "settings" / f"{agent}.settings.json"
            self.assertTrue(packaged.is_file(), agent)
            source = REPO / ".claude" / "settings" / f"{agent}.settings.json"
            self.assertEqual(json.loads(packaged.read_text()).get("effortLevel"),
                             json.loads(source.read_text()).get("effortLevel"), agent)

    def test_every_agent_pins_its_model_in_frontmatter(self):
        opus = {"planner", "decider", "rebaser"}
        self.assertEqual(len(runner.AGENTS), 9)
        for agent in runner.AGENTS:
            text = (runner.agent_home() / ".claude" / "agents" / f"{agent}.md").read_text()
            front = text.split("---")[1]
            models = [ln.split(":", 1)[1].strip() for ln in front.splitlines() if ln.startswith("model:")]
            self.assertEqual(models, ["opus" if agent in opus else "sonnet"], agent)

    def test_clone_layout_uses_the_clone_root(self):
        self.assertEqual(runner.agent_home(), REPO)

    def test_installed_layout_uses_the_packaged_data(self):
        with mock.patch.object(runner, "_CLONE_ROOT", self.tmp):
            self.assertEqual(runner.agent_home(), runner._PACKAGED_ROOT)

    def test_runner_points_claude_at_the_brief_and_settings(self):
        with mock.patch.dict(os.environ, stub_env(self.tmp)):
            self.assertEqual(runner.run_agent("builder", "do it", str(self.out), str(self.subject)), 0)
        seen = json.loads(self.out.read_text())
        argv = seen["argv"]
        self.assertEqual(argv[:2], ["-p", "do it"])
        self.assertEqual(argv[argv.index("--agent") + 1], "builder")
        settings = Path(argv[argv.index("--settings") + 1])
        self.assertEqual(settings, runner.agent_home() / ".claude" / "settings" / "builder.settings.json")
        self.assertTrue(settings.is_file())
        self.assertEqual(argv[argv.index("--add-dir") + 1], str(self.subject))
        self.assertEqual(Path(seen["cwd"]).resolve(), runner.agent_home().resolve())

    def test_every_agent_runs_without_background_commands(self):
        """A verifier started a background watcher and ended its turn to wait for it, leaving no record."""
        env = stub_env(self.tmp)
        env.pop("CLAUDE_CODE_DISABLE_BACKGROUND_TASKS", None)
        with mock.patch.dict(os.environ, env, clear=True):
            for agent in runner.AGENTS:
                with self.subTest(agent=agent):
                    self.assertEqual(runner.run_agent(agent, "b", str(self.out), str(self.subject)), 0)
                    seen = json.loads(self.out.read_text())
                    self.assertEqual(seen["no_background"], "1")
                    prompt = seen["argv"][seen["argv"].index("--append-system-prompt") + 1]
                    self.assertIn("Never end it to wait", prompt)

    def test_agent_dispatched_through_the_dispatcher_with_a_stub_claude(self):
        args = [sys.executable, "-m", "consumer.runner", "prosecutor", "judge", str(self.out), str(self.subject)]
        run = dispatch.run_bounded(args, cwd=dispatch.ORCHESTRATOR_HOME, env=stub_env(self.tmp), timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("VERDICT: DONE", dispatch.read_result_text(self.out))

    def test_no_output_fails_and_unknown_agent_is_refused(self):
        env = {**os.environ, "PATH": "/nonexistent"}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(runner.run_agent("builder", "b", str(self.out), str(self.subject)), 1)
        self.assertEqual(runner.run_agent("nobody", "b", str(self.out), str(self.subject)), 2)


class CloneLayoutTest(unittest.TestCase):
    """The live systemd unit runs this exact command from the deploy clone; it must keep working."""

    UNIT_COMMAND = "import sys; from consumer.poll import main; sys.exit(main())"

    def _run(self, *extra):
        env = {k: v for k, v in os.environ.items() if k not in ("QUEUE_URL", "PYTHONPATH")}
        return subprocess.run([sys.executable, "-c", self.UNIT_COMMAND, *extra], cwd=REPO, env=env,
                              capture_output=True, text=True, timeout=120)

    def test_poll_main_imports_from_a_clone(self):
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        run = subprocess.run([sys.executable, "-c", "from consumer.poll import main; print(callable(main))"],
                             cwd=REPO, env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.strip(), "True")

    def test_the_unit_command_runs_main(self):
        run = self._run("--preflight")  # no QUEUE_URL: main() answers 1 before touching anything
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertIn("QUEUE_URL must be set", run.stderr)


class DependencySyncTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        self_deploy._stop.clear()
        self_deploy._deployed_sha = None
        self_deploy._pending_since = None
        self.addCleanup(self_deploy._stop.clear)
        self.addCleanup(setattr, self_deploy, "_pending_since", None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        running = base / "deploy.releases" / "old"
        running.mkdir(parents=True)
        (base / "deploy").symlink_to(running)
        patcher = mock.patch.object(self_deploy, "DEPLOY_DIR", running)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _git(calls, changed):
        def fake(*args, cwd=None):
            calls.append(args)
            if args[:2] == ("rev-parse", "HEAD"):
                return mock.Mock(returncode=0, stdout="old\n", stderr="")
            if args[:2] == ("rev-parse", "--abbrev-ref"):
                return mock.Mock(returncode=0, stdout="main\n", stderr="")
            if args[0] == "rev-parse":
                return mock.Mock(returncode=0, stdout="new\n", stderr="")
            if args[:2] == ("worktree", "add"):  # the release directory, with the project's manifest
                Path(args[3]).mkdir(parents=True)
                shutil.copy(REPO / "pyproject.toml", Path(args[3]) / "pyproject.toml")
            if args[0] == "diff":
                return mock.Mock(returncode=0, stdout=changed, stderr="")
            return mock.Mock(returncode=0, stdout="", stderr="")
        return fake

    def test_changed_pyproject_installs_dependencies_before_the_suite(self):
        calls, ran = [], []

        def run(cmd, **kw):
            ran.append(cmd)
            return mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch.object(self_deploy, "_git", self._git(calls, "pyproject.toml\n")), \
             mock.patch.object(self_deploy, "record_pending"), \
             mock.patch.object(self_deploy.subprocess, "run", side_effect=run):
            self.assertEqual(self_deploy.deploy({"action": "closed", "repository": {
                "full_name": self_deploy.FLEET_REPO, "default_branch": "main"},
                "pull_request": {"merged": True, "base": {"ref": "main"}}}), "deployed")
        self.assertEqual(ran[0][:4], [sys.executable, "-m", "pip", "install"])
        self.assertIn("boto3", ran[0])
        self.assertIn("consumer._testing", ran[1])

    def test_failed_sync_rolls_back_without_restart(self):
        calls = []
        with mock.patch.object(self_deploy, "_git", self._git(calls, "pyproject.toml\n")), \
             mock.patch.object(self_deploy, "_file_issue") as issue, \
             mock.patch.object(self_deploy, "record_pending") as pending, \
             mock.patch.object(self_deploy.subprocess, "run",
                               return_value=mock.Mock(returncode=1, stdout="", stderr="no matching distribution")):
            outcome = self_deploy.deploy({"action": "closed", "repository": {
                "full_name": self_deploy.FLEET_REPO, "default_branch": "main"},
                "pull_request": {"merged": True, "base": {"ref": "main"}}})
        self.assertEqual(outcome, "deps-failed")
        self.assertNotIn(("reset", "--hard", "old"), calls)  # the running directory is never touched
        issue.assert_called_once()
        pending.assert_not_called()
        self.assertFalse(self_deploy.restart_requested())

    def test_unrelated_change_does_not_install(self):
        calls = []
        with mock.patch.object(self_deploy, "_git", self._git(calls, "consumer/poll.py\n")), \
             mock.patch.object(self_deploy, "sync_dependencies") as sync, \
             mock.patch.object(self_deploy, "record_pending"), \
             mock.patch.object(self_deploy.subprocess, "run",
                               return_value=mock.Mock(returncode=0, stdout="", stderr="")):
            self_deploy._deploy()
        sync.assert_not_called()


if __name__ == "__main__":
    unittest.main()
