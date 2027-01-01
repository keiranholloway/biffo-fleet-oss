"""The operator config (consumer/config.py): the example loads, every moved estate value is read from it, and
no non-test module outside the `biffo` extension carries an owner or org login, an App or installation ID or
an AWS account ID."""
import ast
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from consumer import config, gh_app

REPO = Path(__file__).resolve().parent.parent
EXAMPLE = REPO / "config.example.toml"

DISTINCT = """
[app]
id = "424242"
slug = "zz-fleet"
bot_user_id = 777
key_path = "/zz/app.pem"
[owners]
logins = ["zz-owner", "zz-second"]
legacy_fleet_logins = ["zz-old-bot"]
[installations]
zz-owner = 9001
zz-org = 9002
[repos]
fleet = "zz-owner/zz-fleet"
template = "zz-owner/zz-template"
enabled = ["zz-owner/one", "zz-org/two"]
[aws]
edge_lambda_name = "zz-forwarder"
edge_log_group = "/zz/log-group"
[agents]
heavy_hook_repos = ["zz-org/heavy"]
[agents.timeouts]
"zz-org/heavy" = 777
[credentials.cloudwatch_readonly]
zz-owner = "/zz/cw.json"
[credentials.live_test]
zz-org = "/zz/live.json"
[credentials.live_test_ssm_prefixes]
zz-org = "/zz/ssm/"
[credentials.packages_token]
zz-org = "/zz/pkg"
[branches]
base = "zz-base"
[paths]
state_dir = "/zz/state"
cache_dir = "/zz/cache"
work_dir = "/zz/work"
browser_dir = "/zz/browser"
heartbeat_path = "/zz/heartbeat"
"""

PROBE = r"""
import json
from consumer import (capability_gap, checks, credentials, dev_dispatch, dispatch, edge_deploy, gh_app, implement,
                      lease, owner_comments, release_cut, repos, self_deploy, tmp_hygiene, waiting)
from consumer.extensions.biffo import core_wait, live_credentials, template_routing
from consumer import deploy_watch, filing_failure
print(json.dumps({
    "app_id": gh_app.APP_ID, "slug": gh_app.APP_SLUG, "bot": gh_app.BOT_LOGIN, "bot_user_id": gh_app.BOT_USER_ID,
    "email": gh_app.BOT_EMAIL, "key": str(gh_app.KEY_PATH), "owner": gh_app.OWNER_LOGIN,
    "owner_logins": list(owner_comments.OWNER_LOGINS), "legacy": list(owner_comments.LEGACY_FLEET_LOGINS),
    "installations": gh_app.INSTALLATIONS,
    "fleet": [capability_gap.FLEET_REPO, edge_deploy.FLEET_REPO, self_deploy.FLEET_REPO, tmp_hygiene.HEADROOM_ISSUE_REPO],
    "template": template_routing.TEMPLATE_REPO, "template_name": core_wait.TEMPLATE_REPO_NAME,
    "function": edge_deploy.FUNCTION_NAME, "log_group": checks.EDGE_LOG_GROUP,
    "enabled": sorted(repos.load_enabled_repos()),
    "timeouts": dispatch.AGENT_TIMEOUT_OVERRIDES, "heavy": sorted(implement.HEAVY_HOOK_REPOS),
    "cw": {k: str(v) for k, v in credentials.CLOUDWATCH_CREDENTIAL_FILES.items()},
    "live": {k: str(v) for k, v in live_credentials.LIVE_TEST_CREDENTIAL_FILES.items()},
    "ssm": live_credentials.LIVE_TEST_SSM_PREFIXES,
    "pkg": {k: str(v) for k, v in credentials.PACKAGES_TOKEN_FILES.items()},
    "base": [dev_dispatch.DEV_REF, template_routing.TEMPLATE_BRANCH, sorted(deploy_watch.TRACKED_BRANCHES)],
    "state": [str(lease.state_dir()), str(filing_failure.state_dir())],
    "cache": str(tmp_hygiene.CACHE_ROOT), "work": str(tmp_hygiene.WORK_ROOT), "browser": str(credentials.BROWSER_DIR),
    "known_owners": sorted(credentials.KNOWN_OWNERS),
}))
"""


class ExampleConfigTest(unittest.TestCase):
    def test_the_example_loads_with_neutral_values(self):
        cfg = config.load(EXAMPLE)
        self.assertEqual(cfg.app_slug, "my-fleet")
        self.assertEqual(cfg.bot_login, "my-fleet[bot]")
        self.assertEqual(cfg.owner_logins, ("example-owner",))
        self.assertEqual(cfg.fleet_repo, "example-owner/biffo-fleet")
        self.assertEqual(cfg.enabled_repo_list(), frozenset({"example-owner/example-repo"}))
        self.assertEqual(cfg.base_branch, "dev")
        self.assertEqual(cfg.edge_log_group_name, "/aws/lambda/my-fleet-webhook-forwarder")
        self.assertEqual(cfg.installations, {})  # discovered, not configured

    def test_the_dashboard_bucket_is_optional(self):
        self.assertEqual(config.load(EXAMPLE).dashboard_bucket, "")  # documented there, commented out
        self.assertEqual(config.from_dict({"aws": {"dashboard_bucket": "b"}}).dashboard_bucket, "b")
        with self.assertRaises(config.ConfigError):
            config.from_dict({"aws": {"dashboard_bucket": 1}})

    def test_template_repo_alone_enables_the_biffo_extension(self):
        cfg = config.from_dict({"repos": {"template": "example-owner/biffo-template"}})
        self.assertEqual(cfg.extensions, ("biffo",))
        self.assertEqual(config.from_dict({}).extensions, ())
        explicit = config.from_dict({"repos": {"template": "o/t"}, "extensions": {"enabled": []}})
        self.assertEqual(explicit.extensions, ())

    def test_missing_file_is_all_defaults_and_malformed_is_an_error(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(config.load(Path(d) / "absent.toml"), config.Config())
            bad = Path(d) / "bad.toml"
            bad.write_text("[app\n")
            with self.assertRaises(config.ConfigError):
                config.load(bad)
            bad.write_text('[agents.timeouts]\n"o/r" = "slow"\n')
            with self.assertRaises(config.ConfigError):
                config.load(bad)

    def test_default_path_and_env_override(self):
        with patch.dict(os.environ, {config.ENV_VAR: ""}):
            self.assertEqual(config.config_path(), Path.home() / ".config" / "biffo-fleet" / "config.toml")
        with patch.dict(os.environ, {config.ENV_VAR: "/x/y.toml"}):
            self.assertEqual(config.config_path(), Path("/x/y.toml"))

    def test_enabled_file_is_read_fresh(self):
        with tempfile.TemporaryDirectory() as d:
            lst = Path(d) / "repos.txt"
            lst.write_text("a/b  # note\n\n# c/d\n")
            cfg = config.from_dict({"repos": {"enabled_file": str(lst)}})
            self.assertEqual(cfg.enabled_repo_list(), frozenset({"a/b"}))
            lst.write_text("a/b\ne/f\n")
            self.assertEqual(cfg.enabled_repo_list(), frozenset({"a/b", "e/f"}))


    def test_owner_shaped_config_with_explicit_v2_paths_resolves_unchanged(self):
        """The live fleet pins [paths] to the biffo-fleet-v2 directories; the renamed defaults must not
        move any of them."""
        home = Path.home()
        doc = (
            "[paths]\n"
            'state_dir = "~/.biffo-fleet-state"\n'
            'cache_dir = "~/.cache/biffo-fleet-v2"\n'
            'browser_dir = "~/.local/share/biffo-fleet-v2/browser"\n'
            'heartbeat_path = "~/.biffo-fleet-heartbeat"\n'
        )
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "config.toml"
            f.write_text(doc)
            cfg = config.load(f)
        self.assertEqual(cfg.state_dir, home / ".biffo-fleet-state")
        self.assertEqual(cfg.cache_dir, home / ".cache" / "biffo-fleet-v2")
        self.assertEqual(cfg.work_root, home / ".cache" / "biffo-fleet-v2" / "work")
        self.assertEqual(cfg.browser_dir, home / ".local" / "share" / "biffo-fleet-v2" / "browser")
        self.assertEqual(cfg.heartbeat_path, home / ".biffo-fleet-heartbeat")


class EveryMovedValueTest(unittest.TestCase):
    def test_each_value_is_read_from_the_config(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "c.toml"
            cfg.write_text(DISTINCT)
            env = dict(os.environ, **{config.ENV_VAR: str(cfg)})
            env.pop("FLEET_STATE_DIR", None)
            r = subprocess.run([sys.executable, "-c", PROBE], cwd=REPO, env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        got = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual(got["app_id"], "424242")
        self.assertEqual((got["slug"], got["bot"], got["bot_user_id"]), ("zz-fleet", "zz-fleet[bot]", 777))
        self.assertEqual(got["email"], "777+zz-fleet[bot]@users.noreply.github.com")
        self.assertEqual((got["key"], got["owner"]), ("/zz/app.pem", "zz-owner"))
        self.assertEqual(got["owner_logins"], ["zz-owner", "zz-second"])
        self.assertEqual(got["legacy"], ["zz-old-bot"])
        self.assertEqual(got["installations"], {"zz-owner": 9001, "zz-org": 9002})
        self.assertEqual(got["fleet"], ["zz-owner/zz-fleet"] * 4)
        self.assertEqual((got["template"], got["template_name"]), ("zz-owner/zz-template", "zz-template"))
        self.assertEqual((got["function"], got["log_group"]), ("zz-forwarder", "/zz/log-group"))
        self.assertEqual(got["enabled"], ["zz-org/two", "zz-owner/one"])
        self.assertEqual(got["timeouts"], {"zz-org/heavy": 777})
        self.assertEqual(got["heavy"], ["zz-org/heavy"])
        self.assertEqual(got["cw"], {"zz-owner": "/zz/cw.json"})
        self.assertEqual(got["live"], {"zz-org": "/zz/live.json"})
        self.assertEqual(got["ssm"], {"zz-org": "/zz/ssm/"})
        self.assertEqual(got["pkg"], {"zz-org": "/zz/pkg"})
        self.assertEqual(got["base"], ["zz-base", "zz-base", ["main", "staging", "zz-base"]])
        self.assertEqual(got["state"], ["/zz/state", "/zz/state/failed-filings"])
        self.assertEqual((got["cache"], got["work"], got["browser"]), ("/zz/cache", "/zz/work", "/zz/browser"))
        self.assertEqual(got["known_owners"], ["zz-org", "zz-owner", "zz-second"])


class DiscoveryTest(unittest.TestCase):
    def setUp(self):
        gh_app.reset_cache()
        self.addCleanup(gh_app.reset_cache)
        self.calls = []
        exp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600))

        def fake_api(path, token, method="GET", body=None):
            self.calls.append((path, method))
            if path.startswith("/app/installations?"):
                return [{"id": 11, "account": {"login": "disc-a"}}, {"id": 22, "account": {"login": "disc-b"}}]
            return {"token": "t", "expires_at": exp}

        for p in (patch.object(gh_app, "_api", fake_api), patch.object(gh_app, "mint_jwt", return_value="jwt"),
                  patch.object(gh_app, "INSTALLATIONS", {})):
            p.start()
            self.addCleanup(p.stop)

    def test_installations_come_from_the_app_api_and_are_cached(self):
        gh_app.installation_token("disc-a")
        gh_app.installation_token("disc-b")
        gh_app.installation_token("disc-a")
        listing = [c for c in self.calls if c[0].startswith("/app/installations?")]
        self.assertEqual(len(listing), 1)
        self.assertIn(("/app/installations/11/access_tokens", "POST"), self.calls)
        self.assertIn(("/app/installations/22/access_tokens", "POST"), self.calls)

    def test_an_owner_without_an_installation_fails_closed(self):
        with self.assertRaises(gh_app.AppAuthError):
            gh_app.installation_token("nobody")

    def test_permission_check_covers_every_discovered_installation(self):
        with patch.object(gh_app, "_api", side_effect=lambda path, *a, **k: (
                [{"id": 11, "account": {"login": "disc-a"}}] if path.startswith("/app/installations?")
                else {"permissions": {"workflows": "write", "checks": "read", "administration": "read", "security_events": "read",
                                      "actions": "write"}})) as api:
            gh_app.reset_cache()
            gh_app.check_installation_permissions()
        self.assertIn("/app/installations/11", [c.args[0] for c in api.call_args_list])


# Values that identify one estate. Test modules and fixtures are exempt; so are the `biffo` extension modules
# (milestone "Extension interface") and webhook/forward.py's bot-login default, which runs in the Lambda.
def _denylist_regex() -> re.Pattern:
    """Private identifiers come from the external deny-list ($BIFFO_FLEET_DENYLIST), never from a tracked file."""
    path = os.environ.get("BIFFO_FLEET_DENYLIST")
    terms = []
    if path and Path(path).is_file():
        for raw in Path(path).read_text().splitlines():
            raw = raw.strip()
            if raw and not raw.startswith("#"):
                terms.append(re.escape(raw))
    return re.compile("|".join(terms) if terms else r"(?!x)x")


FORBIDDEN = _denylist_regex()
ACCOUNT_ID = re.compile(r"(?<![\w.-])\d{12}(?![\w.-])")
BIFFO_EXTENSION_PREFIX = "consumer/extensions/biffo/"


def _string_literals(path: Path):
    """Every string constant that is code (not a docstring); comments and docstrings are prose."""
    tree = ast.parse(path.read_text())
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                docstrings.add(id(first.value))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            yield node.lineno, node.value


class NoEstateLiteralsTest(unittest.TestCase):
    def test_no_module_hard_codes_an_estate_value(self):
        found = []
        for path in sorted(REPO.rglob("*.py")):
            rel = path.relative_to(REPO).as_posix()
            if (rel.startswith((".", "docs/")) or "/test_" in f"/{rel}" or "/fixtures/" in rel
                    or rel.startswith(BIFFO_EXTENSION_PREFIX) or rel == "consumer/_testing.py"):
                continue
            for line, text in _string_literals(path):
                if FORBIDDEN.search(text) or ACCOUNT_ID.search(text):
                    found.append(f"{rel}:{line}: {text[:70]!r}")
        self.assertEqual(found, [], "estate-specific literal in a non-test module; read it from consumer.config")

    def test_no_non_code_file_carries_an_account_or_installation_id(self):
        """Docs, shell scripts and skills are not Python literals; scan every tracked non-.py text file."""
        ids = FORBIDDEN
        tracked = subprocess.run(["git", "ls-files"], cwd=REPO, capture_output=True, text=True, check=True).stdout
        found = []
        for rel in tracked.splitlines():
            if rel.endswith(".py") or "/fixtures/" in rel or not (REPO / rel).is_file():
                continue
            try:
                text = (REPO / rel).read_text()
            except UnicodeDecodeError:
                continue
            for n, line in enumerate(text.splitlines(), 1):
                if ids.search(line) or ACCOUNT_ID.search(line):
                    found.append(f"{rel}:{n}: {line.strip()[:70]!r}")
        self.assertEqual(found, [], "estate identifier in a non-code file; use a placeholder")

    def test_no_markdown_or_skill_file_hard_codes_an_account_id(self):
        # Prose may name owner logins and repos (ADRs, plans and fixtures READMEs are historical record), but an AWS
        # account ID or installation/App ID in a doc or skill is a copy-paste hazard: use a placeholder instead.
        ids = re.compile(FORBIDDEN.pattern + "|" + ACCOUNT_ID.pattern)
        found = []
        for path in sorted([*REPO.rglob("*.md"), *(REPO / ".claude").rglob("*")]):
            rel = path.relative_to(REPO).as_posix()
            if not path.is_file() or rel.startswith(("docs/", ".git/")) or "/fixtures/" in rel or path.suffix == ".py":
                continue
            try:
                text = path.read_text()
            except UnicodeDecodeError:
                continue
            for n, line in enumerate(text.splitlines(), 1):
                if ids.search(line):
                    found.append(f"{rel}:{n}: {line.strip()[:70]!r}")
        self.assertEqual(found, [], "estate ID in a doc or skill file; use a placeholder such as <account-id>")

    def test_the_example_config_is_neutral(self):
        text = EXAMPLE.read_text()
        self.assertIsNone(FORBIDDEN.search(text))
        self.assertIsNone(ACCOUNT_ID.search(text))


class HeadroomKeysTest(unittest.TestCase):
    def test_default_and_accepted_values(self):
        base = config.from_dict({})
        self.assertEqual((base.headroom_percent, base.headroom_min_free_gb), (85, 0))
        cfg = config.from_dict({"agents": {"headroom_percent": 92.5, "headroom_min_free_gb": 10}})
        self.assertEqual((cfg.headroom_percent, cfg.headroom_min_free_gb), (92.5, 10))

    def test_refused_values(self):
        for key, value in (("headroom_percent", 0), ("headroom_percent", 101), ("headroom_percent", float("nan")),
                           ("headroom_percent", "90"), ("headroom_percent", True), ("headroom_min_free_gb", -1),
                           ("headroom_min_free_gb", float("inf")), ("headroom_min_free_gb", "10")):
            with self.subTest(key=key, value=value), self.assertRaises(config.ConfigError):
                config.from_dict({"agents": {key: value}})


class IntakeLabelTest(unittest.TestCase):
    def load(self, value):
        return config.from_dict({"intake": {"label": value}}).intake_label

    def test_default_and_accepted_values(self):
        self.assertEqual(config.from_dict({}).intake_label, "")
        for value, got in (("", ""), ("biffo-fleet", "biffo-fleet"), (" spaced ", "spaced"), ("x" * 50, "x" * 50)):
            self.assertEqual(self.load(value), got)

    def test_the_reserved_names_are_the_fleets_own_labels(self):
        from consumer.issue_state import RECOGNISED_STATE_LABELS
        from consumer.labels import CANONICAL_MARKER_LABELS

        self.assertEqual(config.RESERVED_NAMES, RECOGNISED_STATE_LABELS | CANONICAL_MARKER_LABELS)

    def test_refused_values(self):
        own = ("ready", "Needs-Human", "EPIC", "closed-by-fleet", "deploy-failure", "waiting", "fleet-in-progress",
               "Fleet-V2-In-Progress")
        for value in (*own, "a,b", "x" * 51, 3):
            with self.subTest(value=value), self.assertRaises(config.ConfigError):
                self.load(value)

    def test_a_name_gh_cannot_carry_in_its_csv_label_flag_is_refused(self):
        for value in ('Team "A"', '"fleet"', 'fle"et', "a\nb", "a\rb", "a\r\nb"):
            with self.subTest(value=value), self.assertRaisesRegex(config.ConfigError, "double quote or line break"):
                self.load(value)


if __name__ == "__main__":
    unittest.main()
