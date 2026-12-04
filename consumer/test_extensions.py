"""The extension interface (consumer/extensions): with the `biffo` extension disabled no Biffo-specific code path
is reachable, and with it enabled the hooks answer for it."""
import ast
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from consumer import config, extensions

REPO = Path(__file__).resolve().parent.parent
BIFFO_DIR = REPO / "consumer" / "extensions" / "biffo"
BIFFO_MODULES = ("core_upgrade", "template_routing", "pg_test_dsn", "core_wait", "live_credentials")

DISABLED_PROBE = r"""
import importlib, json, pathlib, sys, tempfile
from consumer import extensions
for m in ("build", "rebase", "implement", "triage", "waiting", "poll", "verify", "closure", "credentials",
          "environment_brief", "dispatch", "self_deploy", "epic"):
    importlib.import_module("consumer." + m)
from consumer import credentials, environment_brief, waiting
out = {"active": [type(e).__name__ for e in extensions.active()]}
out["kind"] = extensions.classify_issue("o/r", "core staleness: r is behind biffo-template", "")
out["wait_before"] = extensions.wait_before_implement(out["kind"], "o/r", 1)
r = extensions.route_owned_paths(pathlib.Path(tempfile.mkdtemp()), "o/r", 1, "t")
out["routing"] = [r.routed, r.error, r.template_issue, list(r.user_paths)]
out["refused"] = extensions.route_refused_pr(pathlib.Path("."), "o/r", 1, "t", "builder", "template-owned: x", "h")
out["bounce"] = extensions.triage_bounce("o/r", 1, "routed-from: o/x#1", "ask", "text")
env = {"A": "1"}
out["push_env"] = extensions.push_env(pathlib.Path(tempfile.mkdtemp()), env)[0] is env
out["wait_reason"] = extensions.wait_reason("o/r", ("o/biffo-template", 1), {})
out["unmet"] = extensions.filter_unmet(None, [("o/biffo-template", 1)])
out["note"] = extensions.wait_note(None, {}, [("o/biffo-template", 1)])
out["post_merge"] = extensions.post_merge_met("o/r", ("o/biffo-template", 1), {}, ["abc"])
out["env"] = extensions.agent_env("o/r", True)
out["brief"] = extensions.agent_brief_additions("verifier", "o/r")
out["classes"] = sorted(environment_brief.credential_classes("o/r"))
out["biffo_modules"] = sorted(m for m in sys.modules if m.startswith("consumer.extensions.biffo"))
print(json.dumps(out))
"""


def _probe(config_text: str, probe: str) -> dict:
    with tempfile.TemporaryDirectory() as d:
        cfg = Path(d) / "c.toml"
        cfg.write_text(config_text)
        env = dict(os.environ, BIFFO_FLEET_CONFIG=str(cfg))
        r = subprocess.run([sys.executable, "-c", probe], cwd=REPO, env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-2000:]
    return json.loads(r.stdout.strip().splitlines()[-1])


class DisabledTest(unittest.TestCase):
    def test_with_the_extension_disabled_no_biffo_code_path_is_reachable(self):
        out = _probe('[repos]\ntemplate = "o/biffo-template"\n[extensions]\nenabled = []\n', DISABLED_PROBE)
        self.assertEqual(out["active"], [])
        self.assertIsNone(out["kind"])  # a staleness title is an ordinary issue
        self.assertIsNone(out["wait_before"])
        self.assertEqual(out["routing"], [False, "", None, []])
        for key in ("refused", "bounce", "wait_reason", "post_merge"):
            self.assertIsNone(out[key], key)
        self.assertTrue(out["push_env"])
        self.assertEqual(out["unmet"], [["o/biffo-template", 1]])
        self.assertEqual((out["note"], out["env"], out["brief"]), ("", {}, ""))
        self.assertNotIn("Live-test credentials", out["classes"])
        # Every hook above ran with every core module imported, and no Biffo module was ever loaded.
        self.assertEqual(out["biffo_modules"], [])

    def test_the_default_config_enables_nothing_and_a_listed_name_is_validated(self):
        self.assertEqual(config.Config().extensions, ())
        self.assertEqual(config.from_dict({"extensions": {"enabled": ["biffo"]}}).extensions, ("biffo",))
        with self.assertRaises(config.ConfigError):
            config.from_dict({"extensions": {"enabled": "biffo"}})
        with patch.object(config, "get", return_value=config.Config(extensions=("nope",))):
            with self.assertRaises(config.ConfigError):
                extensions.active()


class CoreIsFreeOfBiffoImportsTest(unittest.TestCase):
    def test_no_core_module_imports_an_extension_module(self):
        found = []
        for path in sorted((REPO / "consumer").glob("*.py")):
            if path.name.startswith("test_"):
                continue
            for node in ast.walk(ast.parse(path.read_text())):
                names = []
                if isinstance(node, ast.ImportFrom):
                    names = [node.module or ""] + [f"{node.module}.{a.name}" for a in node.names]
                elif isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                if any(n.startswith("consumer.extensions.biffo") or n.rsplit(".", 1)[-1] in BIFFO_MODULES
                       and n.startswith("consumer.") for n in names):
                    found.append(f"{path.name}:{node.lineno}")
        self.assertEqual(found, [])

    def test_the_biffo_files_live_in_the_extension(self):
        for name in ("core_upgrade.py", "template_routing.py", "pg_test_dsn.py", "core_wait.py",
                     "live_credentials.py", "bin/live-signin.sh", "bin/live-write.sh",
                     "skills/biffo-feature-plan/SKILL.md"):
            self.assertTrue((BIFFO_DIR / name).exists(), name)
        for gone in ("consumer/core_upgrade.py", "consumer/template_routing.py", "consumer/pg_test_dsn.py",
                     "bin/live-signin.sh", "bin/live-write.sh"):
            self.assertFalse((REPO / gone).exists(), gone)


class EnabledTest(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(config, "get", return_value=config.Config(extensions=("biffo",)))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_biffo_extension_classifies_and_adds_to_the_environment_brief(self):
        self.assertEqual([e.name for e in extensions.active()], ["biffo"])
        self.assertEqual(extensions.classify_issue("o/biffo-platform", "core staleness: biffo-platform is behind biffo-template"),
                         extensions.KIND_CORE_UPGRADE)
        self.assertIsNone(extensions.classify_issue("o/biffo-platform", "an ordinary issue"))
        self.assertIn("Live-test credentials", extensions.environment_brief_lines("o/r"))


if __name__ == "__main__":
    unittest.main()
