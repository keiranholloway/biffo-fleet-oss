import base64
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from consumer import app_spec, config, doctor, gh_app


def _unb64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _iso(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


class _KeyCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.key = Path(cls.tmp.name) / "app.pem"
        subprocess.run(["openssl", "genrsa", "-out", str(cls.key), "2048"], check=True, capture_output=True)
        os.chmod(cls.key, 0o600)
        cls.pub = Path(cls.tmp.name) / "pub.pem"
        subprocess.run(["openssl", "rsa", "-in", str(cls.key), "-pubout", "-out", str(cls.pub)],
                       check=True, capture_output=True)

    def setUp(self):
        gh_app.reset_cache()
        self.addCleanup(gh_app.reset_cache)


class JwtTest(_KeyCase):
    def test_claims_and_signature_verify(self):
        jwt = gh_app.mint_jwt("123", self.key, now=1_000_000)
        h, p, sig = jwt.split(".")
        self.assertEqual(json.loads(_unb64(h)), {"alg": "RS256", "typ": "JWT"})
        self.assertEqual(json.loads(_unb64(p)), {"iat": 999_940, "exp": 1_000_600, "iss": "123"})
        sigfile = Path(self.tmp.name) / "sig"
        sigfile.write_bytes(_unb64(sig))
        r = subprocess.run(["openssl", "dgst", "-sha256", "-verify", str(self.pub), "-signature", str(sigfile)],
                           input=f"{h}.{p}".encode(), capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_missing_key_fails_closed(self):
        with self.assertRaises(gh_app.AppAuthError):
            gh_app.mint_jwt("1", Path(self.tmp.name) / "nope.pem")

    def test_group_readable_key_refused(self):
        loose = Path(self.tmp.name) / "loose.pem"
        loose.write_text(self.key.read_text())
        os.chmod(loose, 0o644)
        with self.assertRaises(gh_app.AppAuthError):
            gh_app.mint_jwt("1", loose)

    def test_constants_not_env_driven(self):
        with patch.dict(os.environ, {"FLEET_GH_APP_ID": "9", "FLEET_GH_APP_KEY": "/x"}):
            self.assertEqual(gh_app.APP_ID, config.get().app_id)
            self.assertEqual(gh_app.INSTALLATIONS, config.get().installations)


class TokenTest(unittest.TestCase):
    def setUp(self):
        gh_app.reset_cache()
        self.addCleanup(gh_app.reset_cache)
        self.calls = []
        self.expiry = time.time() + 3600

        def fake_api(path, token, method="GET", body=None):
            self.calls.append((path, method, body))
            return {"token": f"tok{len(self.calls)}", "expires_at": _iso(self.expiry)}

        p = patch.object(gh_app, "_api", fake_api)
        p.start(); self.addCleanup(p.stop)
        q = patch.object(gh_app, "mint_jwt", return_value="jwt")
        q.start(); self.addCleanup(q.stop)

    def test_cached_per_org_until_near_expiry(self):
        a = gh_app.installation_token("example-owner")
        self.assertEqual(gh_app.installation_token("example-owner"), a)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][0], "/app/installations/1000003/access_tokens")
        self.assertIsNone(self.calls[0][2])
        gh_app.installation_token("example-org")
        self.assertEqual(self.calls[1][0], "/app/installations/1000004/access_tokens")

    def test_expiring_token_is_reminted(self):
        self.expiry = time.time() + 100  # inside the margin
        gh_app.installation_token("example-owner")
        gh_app.installation_token("example-owner")
        self.assertEqual(len(self.calls), 2)

    def test_a_token_that_would_expire_during_a_push_is_reminted(self):
        # A cached token with under 15 minutes left was handed to a rebaser
        # push whose pre-push gate ran over 9 minutes; the push then failed with HTTP 401.
        self.expiry = time.time() + 600
        gh_app.installation_token("example-org")
        gh_app.installation_token("example-org")
        self.assertEqual(len(self.calls), 2)

    def test_the_margin_outlives_the_longest_push(self):
        from consumer import implement
        self.assertGreater(gh_app.EXPIRY_MARGIN, implement.HEAVY_HOOK_PUSH_TIMEOUT_SECONDS)

    def test_readonly_request_body_is_org_wide_read_only(self):
        gh_app.readonly_installation_token("example-org/example-platform")
        path, method, body = self.calls[0]
        self.assertEqual((path, method), ("/app/installations/1000004/access_tokens", "POST"))
        self.assertNotIn("repositories", body)
        self.assertEqual(body, {"permissions": {
            "contents": "read", "issues": "read", "pull_requests": "read", "actions": "read", "metadata": "read",
            "checks": "read", "statuses": "read"}})

    def test_opted_in_extras_are_added_at_read_level_for_the_repo_and_its_owner(self):
        extras = {"Example-Org": ("deployments",), "example-org/example-platform": ("vulnerability_alerts",)}
        with patch.object(gh_app, "READONLY_EXTRA_PERMISSIONS", extras):
            gh_app.readonly_installation_token("example-org/example-platform")
            gh_app.readonly_installation_token("example-org/other")
        first, second = (c[2]["permissions"] for c in self.calls)
        self.assertEqual(first, {**gh_app.READONLY_PERMISSIONS,
                                 "deployments": "read", "vulnerability_alerts": "read"})
        self.assertEqual(second, {**gh_app.READONLY_PERMISSIONS, "deployments": "read"})

    def test_owner_only_and_public_read_tokens_take_no_repo_extras_and_are_cached_apart(self):
        extras = {"example-org/a": ("vulnerability_alerts",)}
        with patch.object(gh_app, "READONLY_EXTRA_PERMISSIONS", extras):
            plain = gh_app.readonly_installation_token("example-org/a", permissions_for="example-org")
            full = gh_app.readonly_installation_token("example-org/a")
        self.assertNotEqual(plain, full)
        self.assertNotIn("vulnerability_alerts", self.calls[0][2]["permissions"])
        with patch.object(gh_app, "READONLY_EXTRA_PERMISSIONS", {"example-org": ("pages",)}), \
                patch.object(gh_app, "installations", return_value={"example-org": 1}):
            gh_app.public_read_token()
        self.assertEqual(self.calls[-1][2]["permissions"], gh_app.READONLY_PERMISSIONS)

    def test_readonly_cached_per_repo_and_separate_from_full(self):
        gh_app.readonly_installation_token("example-owner/a")
        gh_app.readonly_installation_token("example-owner/a")
        gh_app.readonly_installation_token("example-owner/b")
        gh_app.installation_token("example-owner")
        self.assertEqual(len(self.calls), 3)

    def test_unknown_owner_fails_closed(self):
        with self.assertRaises(gh_app.AppAuthError):
            gh_app.installation_token("someone-else")

    def test_malformed_response_fails_closed(self):
        with patch.object(gh_app, "_api", return_value={"nope": 1}):
            with self.assertRaises(gh_app.AppAuthError):
                gh_app.installation_token("example-owner")


class PermissionCheckTest(unittest.TestCase):
    def test_missing_workflows_write_refuses(self):
        with patch.object(gh_app, "mint_jwt", return_value="j"), \
                patch.object(gh_app, "_api", return_value={"permissions": {"contents": "write", "workflows": "read"}}):
            with self.assertRaises(gh_app.AppAuthError) as ctx:
                gh_app.check_installation_permissions()
        self.assertIn("workflows:write", str(ctx.exception))

    def test_present_passes(self):
        granted = {"workflows": "write", "checks": "read", "administration": "read", "actions": "write",
                   "security_events": "read"}
        with patch.object(gh_app, "mint_jwt", return_value="j"), \
                patch.object(gh_app, "_api", return_value={"permissions": granted}):
            gh_app.check_installation_permissions()

    def test_missing_checks_read_refuses(self):
        # Without checks:read every red PR read as "pending" for about 15 hours.
        with patch.object(gh_app, "mint_jwt", return_value="j"), \
                patch.object(gh_app, "_api", return_value={"permissions": {"workflows": "write", "administration": "read"}}):
            with self.assertRaises(gh_app.AppAuthError) as ctx:
                gh_app.check_installation_permissions()
        self.assertIn("checks:read", str(ctx.exception))

    def test_missing_administration_read_refuses(self):
        with patch.object(gh_app, "mint_jwt", return_value="j"), \
                patch.object(gh_app, "_api", return_value={"permissions": {"workflows": "write", "checks": "read"}}):
            with self.assertRaises(gh_app.AppAuthError) as ctx:
                gh_app.check_installation_permissions()
        self.assertIn("administration:read", str(ctx.exception))

    def test_write_satisfies_a_read_requirement(self):
        self.assertEqual(gh_app.missing_permissions({"workflows": "write", "checks": "write", "administration": "write",
                                                     "actions": "write", "security_events": "write"}), [])

    def test_missing_code_scanning_read_does_not_refuse_but_doctor_reports_it(self):
        granted = {k: v for k, v in app_spec.PERMISSIONS.items() if k != "security_events"}
        with patch.object(gh_app, "mint_jwt", return_value="j"), \
                patch.object(gh_app, "_api", return_value={"permissions": granted}):
            gh_app.check_installation_permissions()
        self.assertEqual(gh_app.missing_permissions(granted), [])
        result = doctor.check_app_permissions(SimpleNamespace(installation_permissions=lambda: {"acme": granted}))
        self.assertEqual(result.status, doctor.FAIL)
        self.assertIn("security_events:read", result.detail)


class ExtraPermissionsConfigTest(unittest.TestCase):
    def _cfg(self, table):
        return config.from_dict({"agents": {"readonly_extra_permissions": table}})

    def test_default_is_empty_and_valid_entries_load(self):
        self.assertEqual(config.from_dict({}).readonly_extra_permissions, {})
        cfg = self._cfg({"acme/app": ["vulnerability_alerts"]})
        self.assertEqual(cfg.readonly_extra_permissions, {"acme/app": ("vulnerability_alerts",)})

    def test_unsupported_names_levels_keys_and_types_are_refused(self):
        for table in ({"acme": ["secrets"]}, {"acme": ["contents:write"]}, {"acme": "pages"},
                      {"a/b/c": ["pages"]}, {"acme/": ["pages"]}):
            with self.subTest(table=table), self.assertRaises(config.ConfigError):
                self._cfg(table)

    def test_doctor_lists_extras_and_flags_ungranted_ones(self):
        cfg = self._cfg({"Acme/app": ["vulnerability_alerts"]})

        def check(installs):
            return doctor.check_readonly_extra_permissions(
                SimpleNamespace(installation_permissions=lambda: installs), cfg)

        ok = check({"acme": {"vulnerability_alerts": "read"}})
        self.assertEqual(ok.status, doctor.OK)
        self.assertIn("Acme/app: vulnerability_alerts", ok.detail)
        for installs in ({"acme": {"issues": "read"}}, {"other": {}}):
            bad = check(installs)
            self.assertEqual(bad.status, doctor.FAIL)
            self.assertIn("Configuration error", bad.detail)
        self.assertIsNone(doctor.check_readonly_extra_permissions(None, config.from_dict({})))


class MintFailureTest(_KeyCase):
    def test_missing_key_means_no_token_and_no_pat_fallback(self):
        from consumer import credentials
        with patch.object(gh_app, "KEY_PATH", Path(self.tmp.name) / "absent.pem"), \
                patch("pathlib.Path.read_text", side_effect=AssertionError("PAT read")):
            with self.assertRaises(RuntimeError):
                credentials.env_for("example-owner/x")


if __name__ == "__main__":
    unittest.main()
