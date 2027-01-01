import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from consumer import config, credentials

WRAPPER = Path(__file__).resolve().parent.parent / "bin" / "agent-gh" / "gh"


class AgentGhWrapperTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.real = Path(self.tmp.name) / "realgh"
        self.real.write_text('#!/bin/sh\necho "REAL $*"\necho "TOK $GH_TOKEN"\n')
        self.real.chmod(self.real.stat().st_mode | stat.S_IXUSR)

    def run_gh(self, *args):
        env = {"PATH": "/usr/bin:/bin", "FLEET_REAL_GH": str(self.real),
               "GH_TOKEN": "KH", "GH_TOKEN_EXAMPLE_ORG": "TC"}
        return subprocess.run(["sh", str(WRAPPER), *args], env=env, capture_output=True, text=True)

    def test_allowed_reads_pass_through(self):
        for args in [("issue", "view", "1"), ("issue", "list"), ("pr", "view", "2"), ("pr", "list"),
                     ("pr", "diff", "2"), ("pr", "checks", "2"), ("pr", "status"), ("issue", "status"),
                     ("run", "view", "9"), ("run", "list"), ("repo", "view", "o/r"),
                     ("search", "issues", "x"), ("api", "repos/o/r/issues"), ("api", "-X", "GET", "repos/o/r"),
                     ("api", "--method=get", "repos/o/r")]:
            r = self.run_gh(*args)
            self.assertEqual(r.returncode, 0, (args, r.stderr))
            self.assertEqual(r.stdout.splitlines()[0], "REAL " + " ".join(args))

    def test_token_routed_by_owner(self):
        for args, tok in [(("api", "repos/example-org/example-platform/actions/runs/1"), "TC"),
                          (("pr", "view", "787", "-R", "example-org/example-service"), "TC"),
                          (("issue", "view", "1515", "--repo", "example-org/example-platform"), "TC"),
                          (("api", "orgs/example-org/repos"), "TC"),
                          (("api", "repos/example-owner/biffo-fleet/issues"), "KH"),
                          (("issue", "view", "1"), "KH"),
                          (("api", "repos/unknown-org/x"), "KH")]:
            r = self.run_gh(*args)
            self.assertEqual(r.stdout.splitlines()[1], "TOK " + tok, args)
        self.assertEqual(self.run_gh("issue", "close", "1", "-R", "example-org/x").returncode, 97)

    def test_mutations_refused_with_97(self):
        for args in [("issue", "create", "-t", "x"), ("pr", "create"), ("issue", "close", "1"),
                     ("pr", "merge", "1"), ("issue", "comment", "1"), ("repo", "clone", "o/r"),
                     ("api", "repos/o/r/issues", "-f", "title=x"), ("api", "x", "-F", "a=b"),
                     ("api", "x", "--input", "f.json"), ("api", "-X", "DELETE", "repos/o/r"),
                     ("api", "-XPOST", "x"), ("api", "--method", "PATCH", "x"), ("api", "graphql"), ()]:
            r = self.run_gh(*args)
            self.assertEqual(r.returncode, 97, args)
            self.assertIn("mutating gh call refused in agent session", r.stderr)
            self.assertNotIn("REAL", r.stdout)


class AgentEnvTest(unittest.TestCase):
    def test_harden_mints_readonly_token_per_owner(self):
        asked = []

        def mint(repo, permissions_for=None):
            asked.append(repo)
            return "ro-" + repo.split("/")[0]

        with patch.object(credentials.gh_app, "readonly_installation_token", mint), \
             patch.object(credentials, "set_node_auth_token"):
            env = credentials.harden_agent_env({"PATH": "/usr/bin", "GH_TOKEN": "full"}, "example-owner/r")
        self.assertEqual(env["GH_TOKEN"], "ro-example-owner")
        self.assertEqual(env["GH_TOKEN_EXAMPLE_ORG"], "ro-example-org")
        self.assertEqual(env["GH_TOKEN_EXAMPLE_OWNER"], "ro-example-owner")
        self.assertEqual({a.split("/")[0] for a in asked}, {"example-owner", "example-org"})
        self.assertNotIn("full", env.values())

    def test_failed_owner_mint_leaves_var_unset(self):
        def mint(repo, permissions_for=None):
            if repo.startswith("example-org"):
                raise credentials.gh_app.AppAuthError("boom")
            return "ro"

        with patch.object(credentials.gh_app, "readonly_installation_token", mint), \
             patch.object(credentials, "_file_missing_readonly_issue") as filed, \
             patch.object(credentials, "set_node_auth_token"):
            env = credentials.harden_agent_env({"PATH": "/usr/bin", "GH_TOKEN": "full"}, "example-owner/r")
        self.assertNotIn("GH_TOKEN_EXAMPLE_ORG", env)
        self.assertEqual(env["GH_TOKEN"], "ro")
        filed.assert_called_once()

    def test_configured_owner_login_without_an_installation_is_not_probed(self):
        """An organisation-owned App: the [owners] login is a person the App is not installed on."""
        cfg = config.from_dict({"owners": {"logins": ["some-person"]}, "repos": {"enabled": ["some-org/app"]}})
        asked = []

        def mint(repo, permissions_for=None):
            asked.append(repo)
            if credentials.owner_of(repo) != "some-org":
                raise credentials.gh_app.AppAuthError("no installation")
            return "ro"

        with patch.object(config, "get", return_value=cfg), \
             patch.object(credentials, "KNOWN_OWNERS", cfg.known_owners()), \
             patch.object(credentials.gh_app, "readonly_installation_token", mint), \
             patch.object(credentials, "_file_missing_readonly_issue") as filed, \
             patch.object(credentials, "set_node_auth_token"):
            env = credentials.harden_agent_env({"PATH": "/usr/bin"}, "some-org/app")
        self.assertEqual(asked, ["some-org/app"])
        filed.assert_not_called()
        self.assertEqual(env["GH_TOKEN_SOME_ORG"], "ro")
        self.assertNotIn("GH_TOKEN_SOME_PERSON", env)

    def test_other_owner_is_probed_with_its_enabled_repo(self):
        cfg = config.from_dict({"owners": {"logins": ["some-person"]},
                                "repos": {"enabled": ["some-org/app", "other-org/lib"]}})
        mint = MagicMock(return_value="ro")
        with patch.object(config, "get", return_value=cfg), \
             patch.object(credentials.gh_app, "readonly_installation_token", mint), \
             patch.object(credentials, "set_node_auth_token"):
            credentials.harden_agent_env({"PATH": "/usr/bin"}, "some-org/app")
        self.assertEqual([c.args[0] for c in mint.call_args_list], ["some-org/app", "other-org/lib"])
        # The other owner's token takes that owner's extra permissions, not those of the repo it was minted for.
        self.assertEqual([c.kwargs["permissions_for"] for c in mint.call_args_list], [None, "other-org"])

    def test_agent_env_has_wrapper_first_and_clears_credential_helper(self):
        with patch.object(credentials, "env_for", return_value={"PATH": "/usr/bin:/bin", "GH_TOKEN": "t"}), \
             patch.object(credentials, "readonly_gh_token_for", return_value="ro"), \
             patch.object(credentials, "cloudwatch_credentials_for", side_effect=RuntimeError):
            env = credentials.agent_env_for("o/r")
        self.assertEqual(env["PATH"].split(os.pathsep)[0], str(credentials.AGENT_GH_DIR))
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "credential.helper")
        self.assertEqual(env["GIT_CONFIG_VALUE_0"], "")

    def test_agent_git_fetches_with_the_readonly_token_and_never_pushes(self):
        """A real git: the helper hands the read-only token to a fetch, and a push (to the remote or to a literal
        github URL) is rewritten to a URL that cannot exist ("git fetch failed (no GitHub
        credentials)")."""
        import tempfile
        with patch.object(credentials, "readonly_gh_token_for", return_value="ro-token"), \
             patch.object(credentials, "set_node_auth_token"):
            env = credentials.harden_agent_env(dict(os.environ, GH_TOKEN="full"), "o/r")
        # The real git, not the harness shim that refuses every push: these pushes go to a local path.
        real_git = next(str(Path(d) / "git") for d in env["PATH"].split(os.pathsep)
                        if (Path(d) / "git").is_file()
                        and b"unmocked git push" not in (Path(d) / "git").read_bytes()[:4096])
        with tempfile.TemporaryDirectory() as d:
            def git(*args, stdin=None):
                return subprocess.run([real_git, *args], cwd=d, env=env, capture_output=True, text=True,
                                      input=stdin, timeout=30)
            git("init", "-q")
            git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x")
            git("remote", "add", "origin", "https://github.com/o/r.git")
            filled = git("credential", "fill", stdin="protocol=https\nhost=github.com\n\n").stdout
            self.assertIn("password=ro-token", filled)
            self.assertNotIn("full", filled)
            self.assertEqual(git("remote", "get-url", "origin").stdout.strip(), "https://github.com/o/r.git")
            self.assertTrue(git("remote", "get-url", "--push", "origin").stdout.startswith("file:///dev/null/"))
            for target in ("origin", "https://github.com/o/r.git", "git@github.com:o/r.git"):
                pushed = git("push", target, "HEAD:refs/heads/x")
                self.assertNotEqual(pushed.returncode, 0, target)
                self.assertIn("/dev/null/agent-sessions-never-push/", pushed.stderr, target)

    def test_verifier_gets_the_shared_browser_only_when_the_host_has_it(self):
        """A repo with no Playwright gives the verifier no browser."""
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            with patch.object(credentials, "BROWSER_DIR", Path(d)):
                self.assertNotIn("NODE_PATH", credentials.with_browser({}))
                (Path(d) / "node_modules" / "playwright").mkdir(parents=True)
                env = credentials.with_browser({"NODE_PATH": "/x"})
            self.assertEqual(env["NODE_PATH"].split(os.pathsep), [str(Path(d) / "node_modules"), "/x"])

    def test_verifier_dispatch_carries_the_browser_env(self):
        from consumer import verify
        captured = {}

        def fake_run(args, cwd=None, env=None, timeout=None):
            captured["env"] = env
            return subprocess.CompletedProcess(args, 1, "", "")

        with patch.object(verify, "agent_env_for", return_value={"PATH": "/usr/bin"}), \
             patch.object(verify, "with_browser", side_effect=lambda e: {**e, "NODE_PATH": "/b"}), \
             patch.object(verify, "run_bounded", fake_run), \
             patch.object(verify, "agent_output_path", return_value=Path("/nonexistent/out")):
            verify.run_verifier(Path("/tmp"), "brief", "o/r")
        self.assertEqual(captured["env"]["NODE_PATH"], "/b")

    def test_consumer_env_has_no_wrapper(self):
        with patch.object(credentials, "gh_token_for", return_value="t"):
            env = credentials.env_for("o/r")
        self.assertNotIn(str(credentials.AGENT_GH_DIR), env["PATH"])

    def test_agent_runners_use_wrapper_env(self):
        from consumer import build, epic, implement, rebase
        for mod, fn in [(build, build.run_fix), (epic, epic.run_planner_check),
                        (implement, implement.run_implement), (rebase, rebase.run_rebase)]:
            captured = {}

            def fake_run(args, cwd=None, env=None, timeout=None):
                captured["env"] = env
                return subprocess.CompletedProcess(args, 1, "", "")

            with patch.object(mod, "env_for", return_value={"PATH": "/usr/bin", "GH_TOKEN": "full"}), \
                 patch.object(credentials, "readonly_gh_token_for", return_value="ro"), \
                 patch.object(mod, "_run", fake_run), patch.object(mod, "agent_output_path", create=True,
                                                                    return_value=Path("/nonexistent/out")):
                fn(Path("/tmp"), "brief", "o/r")
            self.assertEqual(captured["env"]["PATH"].split(os.pathsep)[0], str(credentials.AGENT_GH_DIR), mod.__name__)
            self.assertEqual(captured["env"]["GH_TOKEN"], "ro", mod.__name__)
            self.assertNotIn("FLEET_REAL_GH", captured["env"])


if __name__ == "__main__":
    unittest.main()
