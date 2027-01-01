"""biffo-fleet init / doctor / onboard / service install, against fakes."""
import argparse
import http.client
import io
import json
import os
import re
import stat
import tempfile
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from consumer import app_spec, bounds, cli, config, doctor, init_app, onboard, service_install

REPO = Path(__file__).resolve().parent.parent
GOLDEN = Path(__file__).resolve().parent / "fixtures" / "setup"


class _TmpCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.cfg_path = self.tmp / "cfg" / "config.toml"
        patcher = mock.patch.dict(os.environ, {config.ENV_VAR: str(self.cfg_path)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_quiet(self, fn, *a, **k):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = fn(*a, **k)
        return rc, out.getvalue(), err.getvalue()


class ManifestTest(unittest.TestCase):
    def test_manifest_matches_declared_lists(self):
        m = app_spec.manifest("n", "https://h.example", "http://127.0.0.1:1/callback", "https://hook.example/w")
        self.assertEqual(m["default_permissions"], app_spec.PERMISSIONS)
        self.assertEqual(m["default_events"], list(app_spec.EVENTS))
        self.assertEqual(m["hook_attributes"], {"url": "https://hook.example/w", "active": True})
        json.dumps(m)

    def test_events_cover_every_routed_handler(self):
        handled = {h.split("/", 1)[0] for h in bounds.load_manifest()["event_handlers"]}
        self.assertEqual(handled, set(app_spec.EVENTS))

    def test_onboard_skill_hook_subscribes_to_every_event(self):
        skill = REPO / ".claude/skills/onboard_repo/SKILL.md"
        subscribed = re.findall(r"-f 'events\[\]=(\w+)'", skill.read_text())
        self.assertEqual(sorted(subscribed), sorted(app_spec.EVENTS))

    def test_gh_app_requirements_are_declared(self):
        from consumer import gh_app

        self.assertEqual(app_spec.missing_permissions(gh_app.REQUIRED_PERMISSIONS), [
            f"{k}:{v}" for k, v in app_spec.PERMISSIONS.items() if k not in gh_app.REQUIRED_PERMISSIONS
            or gh_app.REQUIRED_PERMISSIONS[k] != v])
        for name, level in gh_app.REQUIRED_PERMISSIONS.items():
            self.assertEqual(app_spec.PERMISSIONS[name], level)


class InitTest(_TmpCase):
    def args(self, **kw):
        base = dict(owner=["acme"], org=None, name="acme-fleet", homepage="https://github.com",
                    webhook_url="https://hook.example/w", port=9, force=False)
        return argparse.Namespace(**{**base, **kw})

    def flow(self, seen):
        def wait(manifest, post_url, state, port):
            seen["manifest"], seen["post_url"] = manifest, post_url
            return "code123"

        def convert(code):
            seen["code"] = code
            return {"id": 42, "slug": "acme-fleet", "pem": "PEM-DATA", "webhook_secret": "s3cret"}

        return init_app.Flow(wait_for_code=wait, convert=convert, bot_user_id=lambda slug: 777)

    def test_init_writes_key_secret_and_config(self):
        seen = {}
        rc, out, err = self.run_quiet(init_app.run, self.args(), self.flow(seen))
        self.assertEqual(rc, 0, err)
        self.assertEqual(seen["manifest"]["default_permissions"], app_spec.PERMISSIONS)
        self.assertEqual(seen["code"], "code123")
        key = self.cfg_path.parent / "app.pem"
        self.assertEqual(key.read_text(), "PEM-DATA")
        self.assertEqual(stat.S_IMODE(key.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((self.cfg_path.parent / "webhook-secret").stat().st_mode), 0o600)
        cfg = config.load(self.cfg_path)
        self.assertEqual((cfg.app_id, cfg.app_slug, cfg.bot_user_id), ("42", "acme-fleet", 777))
        self.assertEqual(cfg.key_path, key)
        self.assertEqual(cfg.owner_logins, ("acme",))

    def test_a_failed_bot_user_id_lookup_keeps_the_key_and_names_the_app(self):
        for org, url in ((None, "https://github.com/settings/apps/acme-fleet"),
                         ("acme", "https://github.com/organizations/acme/settings/apps/acme-fleet")):
            with self.subTest(org=org):
                self.setUp()
                flow = self.flow({})
                flow.bot_user_id = self.lookup_fails
                rc, _, err = self.run_quiet(init_app.run, self.args(org=org), flow)
                self.assertEqual(rc, 1)
                key = self.cfg_path.parent / "app.pem"
                self.assertEqual(key.read_text(), "PEM-DATA")
                self.assertEqual(stat.S_IMODE(key.stat().st_mode), 0o600)
                self.assertEqual((self.cfg_path.parent / "webhook-secret").read_text(), "s3cret")
                self.assertFalse(self.cfg_path.exists())
                for wanted in ("GET /users failed: timeout", "acme-fleet (id 42) WAS created", str(key),
                               f"delete that App at {url} "):
                    self.assertIn(wanted, err)

    def test_a_failed_lookup_with_force_says_the_old_config_is_stale(self):
        self.assertEqual(self.run_quiet(init_app.run, self.args(), self.flow({}))[0], 0)
        old = self.cfg_path.read_text()
        flow = self.flow({})
        flow.bot_user_id = self.lookup_fails
        rc, _, err = self.run_quiet(init_app.run, self.args(force=True), flow)
        self.assertEqual(rc, 1)
        self.assertEqual(self.cfg_path.read_text(), old)
        self.assertIn("still names the previous App", err)

    def test_a_truncated_lookup_response_names_the_app(self):
        flow = self.flow({})
        flow.bot_user_id = init_app.bot_user_id  # the real lookup, through the real _http_json
        resp = mock.MagicMock()
        resp.__enter__.return_value.read.side_effect = http.client.IncompleteRead(b'{"id":', 10)
        with mock.patch.object(init_app.urllib.request, "urlopen", return_value=resp):
            rc, _, err = self.run_quiet(init_app.run, self.args(), flow)
        self.assertEqual(rc, 1)
        self.assertEqual((self.cfg_path.parent / "app.pem").read_text(), "PEM-DATA")
        self.assertFalse(self.cfg_path.exists())
        for wanted in ("IncompleteRead", "acme-fleet (id 42) WAS created",
                       "delete that App at https://github.com/settings/apps/acme-fleet "):
            self.assertIn(wanted, err)

    def lookup_fails(self, slug):
        raise init_app.InitError("GET /users failed: timeout")

    def test_a_truncated_or_malformed_response_is_an_init_error(self):
        truncated = mock.MagicMock()
        truncated.return_value.__enter__.return_value.read.side_effect = http.client.IncompleteRead(b"{")
        malformed = mock.MagicMock(side_effect=http.client.BadStatusLine("junk"))
        for name, urlopen in (("IncompleteRead", truncated), ("BadStatusLine", malformed)):
            for step in ("convert", "bot_user_id"):
                with self.subTest(name, step=step):
                    self.setUp()
                    flow = self.flow({})
                    setattr(flow, step, getattr(init_app.Flow(), step))
                    with mock.patch.object(init_app.urllib.request, "urlopen", urlopen):
                        rc, _, err = self.run_quiet(init_app.run, self.args(), flow)
                    self.assertEqual(rc, 1)
                    self.assertIn("init: " + ("POST " if step == "convert" else "GET "), err)
                    self.assertIn(" failed: ", err)
                    self.assertEqual("acme-fleet (id 42) WAS created" in err, step == "bot_user_id")
                    self.assertFalse(self.cfg_path.exists())

    def test_a_leftover_key_or_secret_stops_init_before_an_app_is_created(self):
        for name in ("app.pem", "webhook-secret"):
            with self.subTest(name):
                self.setUp()
                self.cfg_path.parent.mkdir(parents=True)
                left = self.cfg_path.parent / name
                left.write_text("OLD")
                seen = {}
                rc, _, err = self.run_quiet(init_app.run, self.args(), self.flow(seen))
                self.assertEqual(rc, 1)
                self.assertIn("--force", err)
                self.assertEqual(seen, {})
                self.assertEqual(left.read_text(), "OLD")
                rc, _, err = self.run_quiet(init_app.run, self.args(force=True), self.flow(seen))
                self.assertEqual(rc, 0, err)

    def test_refuses_to_replace_existing_config(self):
        self.cfg_path.parent.mkdir(parents=True)
        self.cfg_path.write_text("")
        rc, _, err = self.run_quiet(init_app.run, self.args(), self.flow({}))
        self.assertEqual(rc, 1)
        self.assertIn("--force", err)

    def test_start_page_posts_the_manifest(self):
        m = app_spec.manifest("n", "https://h.example", "http://127.0.0.1:1/callback")
        page = init_app.start_page(m, init_app.manifest_url("acme", "st"))
        self.assertIn("https://github.com/organizations/acme/settings/apps/new?state=st", page)
        self.assertIn('name="manifest"', page)


class DoctorTest(_TmpCase):
    def good_probes(self, **kw):
        base = dict(
            which=lambda t: f"/usr/bin/{t}", version=lambda t: f"{t} 1.0", claude_logged_in=lambda: True,
            installation_permissions=lambda: {"acme": dict(app_spec.PERMISSIONS)},
            http_status=lambda url: 200, sqs_attributes=lambda q: {},
            repo_labels=lambda repo: set(onboard.canonical_labels()), declared_runtimes=lambda repo: {},
            agent_path=lambda: ("/usr/bin", "poller.service"),
            environ={"QUEUE_URL": "https://sqs.eu-west-1.amazonaws.com/1/q"})
        return doctor.Probes(**{**base, **kw})

    def write_config(self, extra=""):
        key = self.tmp / "app.pem"
        key.write_text("k")
        key.chmod(0o600)
        self.cfg_path.parent.mkdir(parents=True, exist_ok=True)
        self.cfg_path.write_text(
            f'[app]\nid = "1"\nkey_path = "{key}"\n[owners]\nlogins = ["acme"]\n'
            f'[repos]\nenabled = ["acme/one"]\n[aws]\ningress_url = "https://hook.example/w"\n{extra}')

    def by_name(self, results):
        return {r.name: r for r in results}

    def test_a_poller_unit_that_is_not_found_is_said_and_does_not_fail_doctor(self):
        self.write_config()
        # no unit at all is a normal install under another supervisor; a unit without a PATH is a fault to fix
        for why, status in (("no unit in /u runs the poller", doctor.OK), ("/u/p.service sets no PATH", doctor.WARN)):
            got = self.by_name(doctor.run_checks(self.good_probes(
                agent_path=lambda why=why: (None, why)), self.cfg_path))["agent-path"]
            self.assertEqual(got.status, status, why)
            self.assertIn(why, got.detail)
            self.assertEqual(bool(got.fix), status == doctor.WARN)

    def test_everything_ok(self):
        self.write_config()
        self.cfg_path.write_text(self.cfg_path.read_text().replace("[repos]\n", '[repos]\nfleet = "acme/fleet"\n'))
        results = doctor.run_checks(self.good_probes(), self.cfg_path)
        self.assertEqual([r for r in results if r.status != doctor.OK], [])
        self.assertIn("tool:openssl", self.by_name(results))
        self.assertIn("acme/fleet", self.by_name(results)["fleet-repo"].detail)

    def test_an_empty_fleet_repo_is_a_warning_saying_where_faults_go(self):
        self.write_config()
        got = self.by_name(doctor.run_checks(self.good_probes(), self.cfg_path))["fleet-repo"]
        self.assertEqual(got.status, doctor.WARN)
        for wanted in ("[repos] fleet is empty", "needs-human", "only written to the fleet's log"):
            self.assertIn(wanted, got.detail)
        self.assertIn("set [repos] fleet in config.toml", got.fix)

    def test_a_warning_about_the_fleet_repo_does_not_fail_doctor(self):
        self.write_config()
        results = doctor.run_checks(self.good_probes(), self.cfg_path)
        with mock.patch.object(doctor, "run_checks", return_value=results), \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(doctor.main(), 0)
        self.assertIn("[WARN] fleet-repo:", out.getvalue())

    def test_each_missing_prerequisite_is_reported_with_its_fix(self):
        results = doctor.run_checks(self.good_probes(
            which=lambda t: None if t in ("claude", "gh", "git", "openssl") else "x",
            claude_logged_in=lambda: False,
            installation_permissions=lambda: {"acme": {"issues": "read"}},
            http_status=mock.Mock(side_effect=OSError("down")),
            sqs_attributes=mock.Mock(side_effect=RuntimeError("denied")),
            repo_labels=lambda repo: {"ready"},
            environ={"QUEUE_URL": "q"}), self.tmp / "absent.toml")
        got = self.by_name(results)
        for name in ("tool:claude", "tool:gh", "tool:git", "tool:openssl", "claude-login", "config",
                     "app-permissions", "sqs"):
            self.assertEqual(got[name].status, doctor.FAIL, name)
            self.assertTrue(got[name].fix, name)
        self.assertIn("contents:write", got["app-permissions"].detail)
        self.assertEqual(got["ingress"].status, doctor.WARN)  # no config, so no URL

    def test_labels_unreachable_ingress_and_bad_config(self):
        self.write_config()
        results = self.by_name(doctor.run_checks(self.good_probes(
            http_status=mock.Mock(side_effect=OSError("down")), repo_labels=lambda repo: {"ready"}), self.cfg_path))
        self.assertEqual(results["ingress"].status, doctor.FAIL)
        self.assertEqual(results["labels:acme/one"].status, doctor.FAIL)
        self.assertIn("onboard acme/one", results["labels:acme/one"].fix)
        self.cfg_path.write_text("[app\n")
        res, cfg = doctor.check_config(self.cfg_path)
        self.assertEqual((res.status, cfg), (doctor.FAIL, None))

    def test_loose_key_permissions_fail(self):
        self.write_config()
        (self.tmp / "app.pem").chmod(0o644)
        res, _ = doctor.check_config(self.cfg_path)
        self.assertEqual(res.status, doctor.FAIL)
        self.assertIn("readable by others", res.detail)

    def test_exit_status(self):
        with mock.patch.object(doctor, "run_checks", return_value=[doctor.Result("x", doctor.FAIL, "d", "f")]):
            rc, out, _ = self.run_quiet(doctor.main)
        self.assertEqual(rc, 1)
        self.assertIn("fix: f", out)


class OnboardTest(_TmpCase):
    def test_creates_every_bounds_label(self):
        created = []
        rc, _, err = self.run_quiet(
            onboard.onboard, "acme/one", self.cfg_path, existing=lambda r: set(),
            create=lambda r, n, c, d: created.append((r, n)), sees=lambda r: True)
        self.assertEqual(rc, 0, err)
        self.assertEqual({n for _, n in created}, set(bounds.load_manifest()["labels"]))
        self.assertEqual(config.load(self.cfg_path).enabled_repo_list(),
                         frozenset({"acme/one"}) | config.parse_repo_file(config.BUNDLED_ENABLED_REPOS))

    def test_only_missing_labels_and_idempotent_enable(self):
        created = []
        have = {"ready", "waiting"}
        kw = dict(existing=lambda r: have, create=lambda r, n, c, d: created.append(n), sees=lambda r: True)
        self.run_quiet(onboard.onboard, "acme/one", self.cfg_path, **kw)
        self.assertNotIn("ready", created)
        before = self.cfg_path.read_text()
        self.run_quiet(onboard.onboard, "acme/one", self.cfg_path, **kw)
        self.assertEqual(self.cfg_path.read_text(), before)

    def test_repo_outside_the_installation_is_refused(self):
        wrote = []
        rc, _, err = self.run_quiet(
            onboard.onboard, "acme/one", self.cfg_path, existing=lambda r: set(),
            create=lambda *a: wrote.append(a), sees=lambda r: False)
        self.assertEqual(rc, 1)
        self.assertIn("add it to the App's installation", err)
        self.assertEqual(wrote, [])
        self.assertFalse(self.cfg_path.exists())

    def test_app_sees_reads_every_page_and_ignores_case(self):
        pages = [[{"full_name": f"acme/r{i}"} for i in range(100)], [{"full_name": "Acme/One"}]]
        with mock.patch("consumer.gh_app.installation_token", return_value="t"), \
                mock.patch("consumer.gh_app._api", side_effect=[{"repositories": p} for p in pages * 2]):
            self.assertTrue(onboard.app_sees("acme/one"))
            self.assertFalse(onboard.app_sees("acme/two"))

    def test_edits_inline_list_and_enabled_file(self):
        self.cfg_path.parent.mkdir(parents=True)
        self.cfg_path.write_text('[app]\nid = "1"\n\n[repos]\n# mine\nenabled = [\n  "acme/a", # first\n]\nfleet = "acme/f"\n')
        self.assertEqual(onboard.enable_repo("acme/b", self.cfg_path), "enabled")
        cfg = config.load(self.cfg_path)
        self.assertEqual(cfg.enabled_repos, ("acme/a", "acme/b"))
        self.assertEqual(cfg.fleet_repo, "acme/f")
        listing = self.tmp / "repos.txt"
        listing.write_text("acme/a\n")
        self.cfg_path.write_text(f'[repos]\nenabled_file = "{listing}"\n')
        onboard.enable_repo("acme/c", self.cfg_path)
        self.assertEqual(listing.read_text(), "acme/a\nacme/c\n")

    def test_bad_repo_name(self):
        rc, _, _ = self.run_quiet(onboard.onboard, "not-a-repo", self.cfg_path)
        self.assertEqual(rc, 2)


class ServiceInstallTest(_TmpCase):
    def args(self, **kw):
        base = dict(queue_url="https://sqs.eu-west-1.amazonaws.com/000000000000/events", region=None,
                    max_concurrency=8, memory_max="18G", workdir="/opt/biffo-fleet/deploy",
                    python="/opt/biffo-fleet/venv/bin/python", secret_file="/home/op/.config/biffo-fleet/webhook-secret",
                    dest=str(self.tmp / "units"), force=False)
        return argparse.Namespace(**{**base, **kw})

    def test_unit_and_slice_match_golden_files(self):
        rc, _, err = self.run_quiet(service_install.install, self.args())
        self.assertEqual(rc, 0, err)
        units = self.tmp / "units"
        expected_unit = (GOLDEN / "poller.unit.golden").read_text().replace("{{config}}", str(self.cfg_path))
        self.assertEqual((units / "biffo-fleet-poller.service").read_text(), expected_unit)
        self.assertEqual((units / "fleet-agents.slice").read_text(), (GOLDEN / "agents.slice.golden").read_text())

    def test_refuses_overwrite_and_unsafe_values(self):
        self.run_quiet(service_install.install, self.args())
        rc, _, err = self.run_quiet(service_install.install, self.args())
        self.assertEqual(rc, 1)
        self.assertIn("--force", err)
        rc, _, _ = self.run_quiet(service_install.install, self.args(queue_url="https://sqs.eu-west-1.amazonaws.com/1/q\nExecStart=x", force=True))
        self.assertEqual(rc, 2)

    def test_cli_parses_the_new_commands(self):
        p = cli.build_parser()
        self.assertEqual(p.parse_args(["doctor"]).command, "doctor")
        self.assertEqual(p.parse_args(["onboard", "a/b"]).repo, "a/b")
        self.assertEqual(p.parse_args(["service", "install", "--queue-url", "u"]).service_command, "install")
        self.assertEqual(p.parse_args(["init"]).port, 8765)

    def test_packaged_templates_exist(self):
        for name in ("biffo-fleet-poller.service.tmpl", "fleet-agents.slice.tmpl"):
            self.assertTrue((service_install.TEMPLATES / name).is_file())
        self.assertEqual(tomllib.loads("[a]\nb=1")["a"]["b"], 1)


if __name__ == "__main__":
    unittest.main()
