import json
import json
import subprocess
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from consumer import gh_app
from consumer.extensions.biffo.live_credentials import LiveTestCredentialsNotConfigured, live_test_credentials_for, live_test_env_for
from consumer.credentials import harden_agent_env, agent_env_for, cloudwatch_credentials_for, cloudwatch_env_for, env_for, gh_token_for, owner_of


class OwnerOfTest(unittest.TestCase):
    def test_extracts_owner(self):
        self.assertEqual(owner_of("example-owner/biffo-fleet-v2"), "example-owner")
        self.assertEqual(owner_of("example-org/example-platform"), "example-org")


class GhTokenForTest(unittest.TestCase):
    def test_returns_org_installation_token(self):
        with patch("consumer.gh_app.installation_token", side_effect=lambda o: f"tok-{o}"):
            self.assertEqual(gh_token_for("example-owner/x"), "tok-example-owner")
            self.assertEqual(gh_token_for("example-org/y"), "tok-example-org")

    def test_minting_failure_fails_closed_and_never_reads_pat_files(self):
        with patch("consumer.gh_app.installation_token", side_effect=gh_app.AppAuthError("no key")), \
                patch("pathlib.Path.read_text", side_effect=AssertionError("PAT file read")):
            with self.assertRaises(RuntimeError) as ctx:
                gh_token_for("example-owner/x")
            with self.assertRaises(RuntimeError):
                env_for("example-owner/x")
        self.assertIn("no key", str(ctx.exception))

    def test_unknown_owner_raises(self):
        with self.assertRaises(RuntimeError):
            gh_token_for("some-unconfigured-owner/repo")


class EnvForTest(unittest.TestCase):
    def test_overrides_gh_token_and_sets_bot_identity(self):
        with patch.dict("os.environ", {"GITHUB_TOKEN": "ambient", "GIT_AUTHOR_NAME": "Example Owner"}), \
                patch("consumer.gh_app.installation_token", return_value="resolved-token"):
            env = env_for("owner/repo")
        self.assertEqual(env["GH_TOKEN"], "resolved-token")
        self.assertNotIn("GITHUB_TOKEN", env)
        self.assertIn("PATH", env)
        email = "1000002+biffo-fleet[bot]@users.noreply.github.com"
        self.assertEqual(env["GIT_AUTHOR_NAME"], "biffo-fleet[bot]")
        self.assertEqual(env["GIT_COMMITTER_NAME"], "biffo-fleet[bot]")
        self.assertEqual(env["GIT_AUTHOR_EMAIL"], email)
        self.assertEqual(env["GIT_COMMITTER_EMAIL"], email)

    def test_agent_env_sets_bot_identity(self):
        with patch("consumer.gh_app.readonly_installation_token", return_value="ro"), \
                patch("consumer.credentials.CLOUDWATCH_CREDENTIAL_FILES", {}):
            env = agent_env_for("owner/repo")
        self.assertEqual(env["GIT_AUTHOR_EMAIL"], "1000002+biffo-fleet[bot]@users.noreply.github.com")
        self.assertEqual(env["GIT_COMMITTER_NAME"], "biffo-fleet[bot]")


class CloudwatchCredentialsForTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmpdir, True)
        self.creds_path = self.tmpdir / "some-creds.json"

    def test_unknown_owner_raises(self):
        with self.assertRaises(RuntimeError) as ctx:
            cloudwatch_credentials_for("some-unconfigured-owner/repo")
        self.assertIn("some-unconfigured-owner", str(ctx.exception))

    def test_missing_file_raises(self):
        with patch("consumer.credentials.CLOUDWATCH_CREDENTIAL_FILES", {"owner": self.tmpdir / "does-not-exist"}):
            with self.assertRaises(RuntimeError) as ctx:
                cloudwatch_credentials_for("owner/repo")
            self.assertIn("does not exist", str(ctx.exception))

    def test_malformed_json_raises(self):
        self.creds_path.write_text("not json")
        with patch("consumer.credentials.CLOUDWATCH_CREDENTIAL_FILES", {"owner": self.creds_path}):
            with self.assertRaises(RuntimeError) as ctx:
                cloudwatch_credentials_for("owner/repo")
            self.assertIn("not valid JSON", str(ctx.exception))

    def test_missing_required_key_raises(self):
        self.creds_path.write_text(json.dumps({"aws_access_key_id": "x", "region": "eu-west-1"}))
        with patch("consumer.credentials.CLOUDWATCH_CREDENTIAL_FILES", {"owner": self.creds_path}):
            with self.assertRaises(RuntimeError) as ctx:
                cloudwatch_credentials_for("owner/repo")
            self.assertIn("aws_secret_access_key", str(ctx.exception))

    def test_real_file_is_read(self):
        self.creds_path.write_text(json.dumps({
            "aws_access_key_id": "AKIA...", "aws_secret_access_key": "secret", "region": "eu-west-1",
        }))
        with patch("consumer.credentials.CLOUDWATCH_CREDENTIAL_FILES", {"owner": self.creds_path}):
            creds = cloudwatch_credentials_for("owner/repo")
        self.assertEqual(creds["aws_access_key_id"], "AKIA...")
        self.assertEqual(creds["aws_secret_access_key"], "secret")
        self.assertEqual(creds["region"], "eu-west-1")


class CloudwatchEnvForTest(unittest.TestCase):
    def test_sets_the_three_aws_env_vars_and_keeps_rest_of_environment(self):
        tmpdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmpdir, True)
        creds_path = tmpdir / "creds.json"
        creds_path.write_text(json.dumps({
            "aws_access_key_id": "AKIA-RESOLVED", "aws_secret_access_key": "secret-resolved", "region": "eu-west-1",
        }))
        with patch("consumer.credentials.CLOUDWATCH_CREDENTIAL_FILES", {"owner": creds_path}):
            env = cloudwatch_env_for("owner/repo")
        self.assertEqual(env["AWS_ACCESS_KEY_ID"], "AKIA-RESOLVED")
        self.assertEqual(env["AWS_SECRET_ACCESS_KEY"], "secret-resolved")
        self.assertEqual(env["AWS_DEFAULT_REGION"], "eu-west-1")
        self.assertIn("PATH", env)  # inherited from the real process environment

    def test_clears_any_inherited_ambient_aws_session(self):
        # The actual risk this closes: this workstation's own ambient AWS_PROFILE/
        # AWS_SESSION_TOKEN (a much more privileged interactive session) must never leak
        # into an agent dispatched with this environment.
        tmpdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmpdir, True)
        creds_path = tmpdir / "creds.json"
        creds_path.write_text(json.dumps({
            "aws_access_key_id": "AKIA-RESOLVED", "aws_secret_access_key": "secret-resolved", "region": "eu-west-1",
        }))
        with patch.dict("os.environ", {"AWS_PROFILE": "default", "AWS_SESSION_TOKEN": "ambient-session-token"}):
            with patch("consumer.credentials.CLOUDWATCH_CREDENTIAL_FILES", {"owner": creds_path}):
                env = cloudwatch_env_for("owner/repo")
        self.assertNotIn("AWS_PROFILE", env)
        self.assertNotIn("AWS_SESSION_TOKEN", env)


class AgentEnvForTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmpdir, True)
        self.gh_token_path = self.tmpdir / "gh-token"
        self.gh_token_path.write_text("resolved-gh-token")
        self.ro_token_path = self.tmpdir / "gh-token-readonly"
        self.ro_token_path.write_text("readonly-gh-token")
        self.cw_creds_path = self.tmpdir / "cw-creds.json"
        self.cw_creds_path.write_text(json.dumps({
            "aws_access_key_id": "AKIA-RESOLVED", "aws_secret_access_key": "secret-resolved", "region": "eu-west-1",
        }))

    def test_includes_both_gh_token_and_cloudwatch_creds_when_both_configured(self):
        with patch("consumer.gh_app.readonly_installation_token", return_value="readonly-gh-token"):
            with patch("consumer.credentials.CLOUDWATCH_CREDENTIAL_FILES", {"owner": self.cw_creds_path}):
                env = agent_env_for("owner/repo")
        self.assertEqual(env["GH_TOKEN"], "readonly-gh-token")
        self.assertNotIn("NODE_AUTH_TOKEN", env)
        self.assertEqual(env["AWS_ACCESS_KEY_ID"], "AKIA-RESOLVED")
        self.assertEqual(env["AWS_DEFAULT_REGION"], "eu-west-1")

    def test_degrades_gracefully_when_no_cloudwatch_credential_is_configured(self):
        # An owner with no CloudWatch credential file must still get a normal,
        # GH_TOKEN-only environment -- never a hard failure for the whole dispatch.
        # Scrub any ambient AWS_* vars so the assertion doesn't depend on the host environment.
        clean_environ = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
        with patch.dict("os.environ", clean_environ, clear=True):
            with patch("consumer.gh_app.readonly_installation_token", return_value="readonly-gh-token"):
                with patch("consumer.credentials.CLOUDWATCH_CREDENTIAL_FILES", {}):
                    env = agent_env_for("owner/repo")
        self.assertEqual(env["GH_TOKEN"], "readonly-gh-token")
        self.assertNotIn("AWS_ACCESS_KEY_ID", env)

    def test_clears_any_inherited_ambient_aws_session(self):
        with patch.dict("os.environ", {"AWS_PROFILE": "default", "AWS_SESSION_TOKEN": "ambient-session-token"}):
            with patch("consumer.gh_app.readonly_installation_token", return_value="readonly-gh-token"):
                with patch("consumer.credentials.CLOUDWATCH_CREDENTIAL_FILES", {"owner": self.cw_creds_path}):
                    env = agent_env_for("owner/repo")
        self.assertNotIn("AWS_PROFILE", env)
        self.assertNotIn("AWS_SESSION_TOKEN", env)

    def test_agent_env_has_readonly_token_no_real_gh_and_consumer_env_has_full(self):
        with patch.dict("os.environ", {"FLEET_REAL_GH": "/usr/bin/gh", "GH_TOKEN": "ambient-full"}), \
                patch("consumer.gh_app.installation_token", return_value="resolved-gh-token"), \
                patch("consumer.gh_app.readonly_installation_token", return_value="readonly-gh-token"), \
                patch("consumer.credentials.CLOUDWATCH_CREDENTIAL_FILES", {}):
            agent = agent_env_for("owner/repo")
            consumer = env_for("owner/repo")
        self.assertEqual(agent["GH_TOKEN"], "readonly-gh-token")
        self.assertNotIn("FLEET_REAL_GH", agent)
        self.assertEqual(consumer["GH_TOKEN"], "resolved-gh-token")

    def test_missing_readonly_file_means_no_token_and_files_one_issue(self):
        missing = self.tmpdir / "nope"
        calls = []

        def fake_run(args, **kw):
            calls.append(args)
            out = "" if args[:2] == ["gh", "api"] else "https://github.com/example-owner/biffo-fleet/issues/9"
            return subprocess.CompletedProcess(args, 0, out, "")

        with patch.dict("os.environ", {"GH_TOKEN": "ambient-full"}), \
                patch("consumer.gh_app.installation_token", return_value="resolved-gh-token"), \
                patch("consumer.gh_app.readonly_installation_token", side_effect=gh_app.AppAuthError("mint failed")), \
                patch("consumer.credentials.CLOUDWATCH_CREDENTIAL_FILES", {}), \
                patch("consumer.capability_gap.subprocess.run", fake_run), \
                patch("consumer.capability_gap.env_for", return_value={}):
            env = agent_env_for("owner/repo")
        self.assertNotIn("GH_TOKEN", env)
        self.assertNotIn("NODE_AUTH_TOKEN", env)
        creates = [c for c in calls if c[:3] == ["gh", "issue", "create"]]
        self.assertEqual(len(creates), 1)
        self.assertIn("could not be minted", creates[0][creates[0].index("--title") + 1])

    def test_missing_readonly_issue_is_deduplicated(self):
        missing = self.tmpdir / "nope"
        title = "FLEET FAULT (Standard): read-only GitHub App token could not be minted"
        calls = []

        def fake_run(args, **kw):
            calls.append(args)
            row = {"number": 5, "title": title, "body": "", "user": {"login": "biffo-fleet[bot]", "type": "Bot"}}
            out = json.dumps(row) + "\n" if args[:2] == ["gh", "api"] else ""
            return subprocess.CompletedProcess(args, 0, out, "")

        with patch("consumer.gh_app.installation_token", return_value="resolved-gh-token"), \
                patch("consumer.gh_app.readonly_installation_token", side_effect=gh_app.AppAuthError("mint failed")), \
                patch("consumer.credentials.CLOUDWATCH_CREDENTIAL_FILES", {}), \
                patch("consumer.capability_gap.subprocess.run", fake_run), \
                patch("consumer.capability_gap.env_for", return_value={}):
            agent_env_for("owner/repo")
        self.assertFalse([c for c in calls if c[:3] == ["gh", "issue", "create"]])


class LiveTestCredentialsTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmpdir, True)
        self.path = self.tmpdir / "live.json"
        self.gh = self.tmpdir / "gh"
        self.gh.write_text("gh-tok")

    def _patch_file(self):
        return patch("consumer.extensions.biffo.live_credentials.LIVE_TEST_CREDENTIAL_FILES", {"owner": self.path})

    def test_configured_file(self):
        self.path.write_text(json.dumps({"PERSONA_ALICE_PASSWORD": "pw1"}))
        with self._patch_file():
            self.assertEqual(live_test_credentials_for("owner/repo"), {"PERSONA_ALICE_PASSWORD": "pw1"})

    def test_unconfigured_raises_specific_error(self):
        with patch("consumer.extensions.biffo.live_credentials.LIVE_TEST_CREDENTIAL_FILES", {}), patch("consumer.extensions.biffo.live_credentials.LIVE_TEST_SSM_PREFIXES", {}):
            with self.assertRaises(LiveTestCredentialsNotConfigured):
                live_test_credentials_for("owner/repo")

    def test_missing_file_raises(self):
        with self._patch_file():
            with self.assertRaises(RuntimeError) as ctx:
                live_test_credentials_for("owner/repo")
        self.assertIn("does not exist", str(ctx.exception))
        self.assertNotIsInstance(ctx.exception, LiveTestCredentialsNotConfigured)

    def test_malformed_cases_raise(self):
        for body in ["not json", "[]", "{}", json.dumps({"bad-name": "x"}), json.dumps({"A": ""}),
                     json.dumps({"A": 1}), json.dumps({"AWS_SECRET_ACCESS_KEY": "x"}), json.dumps({"GH_TOKEN": "x"})]:
            self.path.write_text(body)
            with self._patch_file():
                with self.assertRaises(RuntimeError, msg=body):
                    live_test_credentials_for("owner/repo")

    def _ssm(self, stdout, rc=0):
        class P:
            returncode = rc
            stderr = "boom"
        P.stdout = stdout
        return patch("consumer.extensions.biffo.live_credentials.subprocess.run", return_value=P)

    def test_ssm_source(self):
        out = json.dumps({"Parameters": [{"Name": "/exampleco/live/persona-bob", "Value": "pw"}]})
        with patch("consumer.extensions.biffo.live_credentials.LIVE_TEST_SSM_PREFIXES", {"owner": "/exampleco/live/"}), self._ssm(out):
            self.assertEqual(live_test_credentials_for("owner/repo"), {"PERSONA_BOB": "pw"})

    def test_ssm_failure_and_malformed_raise(self):
        with patch("consumer.extensions.biffo.live_credentials.LIVE_TEST_SSM_PREFIXES", {"owner": "/p/"}):
            with self._ssm("", rc=1):
                with self.assertRaises(RuntimeError):
                    live_test_credentials_for("owner/repo")
            with self._ssm("garbage"):
                with self.assertRaises(RuntimeError):
                    live_test_credentials_for("owner/repo")
            with self._ssm(json.dumps({"Parameters": []})):
                with self.assertRaises(RuntimeError):
                    live_test_credentials_for("owner/repo")

    def test_agent_env_opt_in_only(self):
        self.path.write_text(json.dumps({"PERSONA_ALICE_PASSWORD": "pw1"}))
        with patch("consumer.gh_app.installation_token", return_value="resolved-gh-token"), self._patch_file(), \
                patch("consumer.credentials.CLOUDWATCH_CREDENTIAL_FILES", {}):
            self.assertNotIn("PERSONA_ALICE_PASSWORD", agent_env_for("owner/repo"))
            self.assertEqual(agent_env_for("owner/repo", include_live_test=True)["PERSONA_ALICE_PASSWORD"], "pw1")
            self.assertEqual(live_test_env_for("owner/repo")["PERSONA_ALICE_PASSWORD"], "pw1")

    def test_non_agent_envs_never_leak(self):
        cw = self.tmpdir / "cw.json"
        cw.write_text(json.dumps({"aws_access_key_id": "a", "aws_secret_access_key": "b", "region": "r"}))
        self.path.write_text(json.dumps({"PERSONA_ALICE_PASSWORD": "pw1"}))
        with patch("consumer.gh_app.installation_token", return_value="resolved-gh-token"), self._patch_file(), \
                patch("consumer.credentials.CLOUDWATCH_CREDENTIAL_FILES", {"owner": cw}):
            self.assertNotIn("PERSONA_ALICE_PASSWORD", env_for("owner/repo"))
            self.assertNotIn("PERSONA_ALICE_PASSWORD", cloudwatch_env_for("owner/repo"))

    def test_agent_env_unconfigured_degrades(self):
        with patch("consumer.gh_app.installation_token", return_value="resolved-gh-token"), \
                patch("consumer.gh_app.readonly_installation_token", return_value="readonly-gh-token"), \
                patch("consumer.extensions.biffo.live_credentials.LIVE_TEST_CREDENTIAL_FILES", {}), \
                patch("consumer.extensions.biffo.live_credentials.LIVE_TEST_SSM_PREFIXES", {}), \
                patch("consumer.credentials.CLOUDWATCH_CREDENTIAL_FILES", {}):
            env = agent_env_for("owner/repo", include_live_test=True)
        self.assertEqual(env["GH_TOKEN"], "readonly-gh-token")

    def test_agent_env_malformed_raises_when_opted_in(self):
        self.path.write_text("not json")
        with patch("consumer.gh_app.installation_token", return_value="resolved-gh-token"), self._patch_file():
            agent_env_for("owner/repo")  # not opted in: unaffected
            with self.assertRaises(RuntimeError):
                agent_env_for("owner/repo", include_live_test=True)


if __name__ == "__main__":
    unittest.main()


class PackagesTokenTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.file = self.tmp / "pkg-token"
        self.repo = "example-org/example-service"

    def _patches(self, present):
        if present:
            self.file.write_text("classic-pat\n")
        return (patch("consumer.credentials.PACKAGES_TOKEN_FILES", {"example-org": self.file}),
                patch("consumer.gh_app.installation_token", return_value="inst-token"),
                patch("consumer.gh_app.readonly_installation_token", return_value="ro-inst-token"))

    def test_all_three_use_packages_token_only(self):
        from consumer import dispatch
        a, b, c = self._patches(True)
        wd = self.tmp / "wd"
        (wd / ".git").mkdir(parents=True)
        (wd / "package.json").write_text('{"dependencies": {"@example-org/map": "1"}}')
        with a, b, c, patch.dict("os.environ", {"NODE_AUTH_TOKEN": "ambient"}):
            self.assertEqual(env_for(self.repo)["NODE_AUTH_TOKEN"], "classic-pat")
            self.assertEqual(env_for(self.repo)["GH_TOKEN"], "inst-token")
            h = harden_agent_env({}, self.repo)
            self.assertEqual(h["NODE_AUTH_TOKEN"], "classic-pat")
            self.assertEqual(h["GH_TOKEN"], "ro-inst-token")
            r = dispatch.configure_private_registry(wd, self.repo, {"NODE_AUTH_TOKEN": "inst-token"})
            self.assertEqual(r["NODE_AUTH_TOKEN"], "classic-pat")

    def test_absent_file_leaves_node_auth_token_unset(self):
        from consumer import dispatch
        a, b, c = self._patches(False)
        wd = self.tmp / "wd"
        (wd / ".git").mkdir(parents=True)
        (wd / "package.json").write_text('{"dependencies": {"@example-org/map": "1"}}')
        with a, b, c, patch.dict("os.environ", {"NODE_AUTH_TOKEN": "ambient"}):
            self.assertNotIn("NODE_AUTH_TOKEN", env_for(self.repo))
            self.assertNotIn("NODE_AUTH_TOKEN", harden_agent_env({"NODE_AUTH_TOKEN": "x"}, self.repo))
            r = dispatch.configure_private_registry(wd, self.repo, {"NODE_AUTH_TOKEN": "inst-token"})
            self.assertNotIn("NODE_AUTH_TOKEN", r)
