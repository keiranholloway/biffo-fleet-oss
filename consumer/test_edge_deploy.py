import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from consumer import edge_deploy


class EdgeDeployTest(unittest.TestCase):
    def setUp(self):
        # Never shell out to gh / read the real env in unit tests.
        p = patch("consumer.edge_deploy.derive_bot_logins", return_value="")
        self.derive = p.start()
        self.addCleanup(p.stop)
        e = patch.dict("os.environ", {}, clear=False)
        e.start()
        self.addCleanup(e.stop)
        import os
        os.environ.pop("FLEET_BOT_LOGINS", None)

    def client(self, sha, env=None):
        c = MagicMock()
        c.get_function_configuration.return_value = {"CodeSha256": sha, "Environment": {"Variables": env or {"QUEUE_URL": "q"}}}
        return c

    def test_zip_deterministic(self):
        a, b = edge_deploy.build_zip(), edge_deploy.build_zip()
        self.assertEqual(a, b)
        self.assertEqual(edge_deploy.zip_sha256(a), edge_deploy.zip_sha256(b))

    def test_zip_deterministic_across_mtime(self):
        with tempfile.TemporaryDirectory() as d:
            for n in edge_deploy.ZIP_FILES:
                Path(d, n).write_text("x = 1\n")
            first = edge_deploy.build_zip(Path(d))
            for n in edge_deploy.ZIP_FILES:
                Path(d, n).touch()
            self.assertEqual(first, edge_deploy.build_zip(Path(d)))

    def test_equal_sha_no_update(self):
        c = self.client(edge_deploy.zip_sha256(edge_deploy.build_zip()))
        with patch("consumer.edge_deploy.log") as log, patch.dict("os.environ", clear=False) as env:
            env.pop("FLEET_BOT_LOGINS", None)
            self.assertEqual(edge_deploy.reconcile(c, bot_logins=None), "up-to-date")
        c.update_function_code.assert_not_called()
        log.assert_called_with("edge: up to date")

    def test_different_sha_updates(self):
        c = self.client("old")
        with patch("consumer.edge_deploy.log") as log:
            self.assertEqual(edge_deploy.reconcile(c, bot_logins="fleet-bot"), "deployed")
        c.update_function_code.assert_called_once()
        env = c.update_function_configuration.call_args.kwargs["Environment"]["Variables"]
        self.assertEqual(env, {"QUEUE_URL": "q", "FLEET_BOT_LOGINS": "fleet-bot"})
        self.assertTrue(log.call_args[0][0].startswith("edge: deployed "))

    def test_lambda_config_gets_derived_fleet_login_without_manual_config(self):
        self.derive.return_value = "example-fleet-bot"
        c = self.client("old")
        edge_deploy.reconcile(c)
        env = c.update_function_configuration.call_args.kwargs["Environment"]["Variables"]
        self.assertEqual(env["FLEET_BOT_LOGINS"], "example-fleet-bot")

    def test_env_var_overrides_derivation(self):
        import os
        os.environ["FLEET_BOT_LOGINS"] = "manual"
        self.derive.return_value = "derived"
        c = self.client("old")
        edge_deploy.reconcile(c)
        env = c.update_function_configuration.call_args.kwargs["Environment"]["Variables"]
        self.assertEqual(env["FLEET_BOT_LOGINS"], "manual")

    def test_env_in_sync_no_config_update(self):
        c = self.client(edge_deploy.zip_sha256(edge_deploy.build_zip()), {"FLEET_BOT_LOGINS": "fleet-bot"})
        edge_deploy.reconcile(c, bot_logins="fleet-bot")
        c.update_function_configuration.assert_not_called()

    def test_client_error_warns_files_issue_no_raise(self):
        c = MagicMock()
        c.get_function_configuration.side_effect = RuntimeError("denied")
        with patch("consumer.edge_deploy.log") as log, patch("consumer.edge_deploy._file_issue_once") as fi:
            self.assertEqual(edge_deploy.reconcile(c), "error")
        fi.assert_called_once()
        self.assertIn("WARNING", log.call_args[0][0])

    def test_issue_deduplicated(self):
        run = MagicMock()
        rows = [{"title": edge_deploy.ISSUE_TITLE, "author": {"login": "app/biffo-fleet"}}]
        run.return_value = MagicMock(returncode=0, stdout=json.dumps(rows))
        with patch("consumer.edge_deploy.subprocess.run", run), patch("consumer.edge_deploy.env_for", return_value={}):
            edge_deploy._file_issue_once("boom")
        self.assertEqual(run.call_count, 1)


class DeriveBotLoginsTest(unittest.TestCase):
    def test_includes_app_bot_and_legacy_logins(self):
        logins = edge_deploy.derive_bot_logins().split(",")
        self.assertIn("biffo-fleet[bot]", logins)
        self.assertIn("example-fleet-bot", logins)
        self.assertIn("example-legacy-bot", logins)



if __name__ == "__main__":
    unittest.main()
