"""`biffo-fleet setup` against fakes: a full run, an interruption after each step, a second run, no browser."""
import contextlib
import dataclasses
import io
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from consumer import (
    app_spec,
    cli,
    config,
    doctor,
    init_app,
    onboard,
    service_install,
    setup,
)

REPO = Path(__file__).resolve().parent.parent
QUEUE = "https://sqs.eu-west-1.amazonaws.com/000000000000/events"
HOOK = "https://hook.example/webhook"


class World:
    """GitHub, the operator and the machine, as far as setup can see them."""

    def __init__(self, tmp: Path):
        self.units = tmp / "units"
        self.apps = []  # the manifests an App was created from
        self.installed = False
        self.installs_after = 2  # the operator installs the App after this many polls
        self.repos = [("acme/private", True), ("acme/public", False), ("acme/other", True)]
        self.labels: dict[str, set] = {}
        self.label_writes = []
        self.answers = {"your GitHub login": "acme", "Repos to enable": "1 2", "Enable the public": "yes",
                        "Install the systemd": "y", "Only pick up issues": ""}
        self.asked = []
        self.said = []
        self.systemd = True
        self.claude = True
        self.interrupt = None  # the name of the external step at which Ctrl-C arrives, once
        self.now = 0.0

    def hit(self, name):
        if self.interrupt == name:
            self.interrupt = None
            raise KeyboardInterrupt

    def ask(self, prompt):
        self.asked.append(prompt)
        key = next(k for k in self.answers if prompt.startswith(k))
        if key == "Install the systemd":
            self.hit("service-offer")
        return self.answers[key]

    def flow(self, args, env):
        def wait(manifest, url, state, port):
            self.hit("approval")
            self.apps.append(manifest)
            return "code1234"

        return init_app.Flow(
            wait_for_code=wait, bot_user_id=lambda slug: 777,
            convert=lambda code: {"id": 42, "slug": "acme-fleet", "pem": "PEM", "webhook_secret": "s3cret"})

    def installation_permissions(self):
        self.hit("install-wait")
        if not self.installed:
            self.installs_after -= 1
            self.installed = self.installs_after < 0
        return {"acme": dict(app_spec.PERMISSIONS)} if self.installed else {}

    def visible_repos(self):
        self.hit("list-repos")
        return list(self.repos)

    def create_label(self, repo, name, color, description):
        if len(self.label_writes) == 3:
            self.hit("mid-labels")
        if repo == "acme/public":
            self.hit("second-repo-labels")
        self.labels.setdefault(repo, set()).add(name)
        self.label_writes.append((repo, name))

    def delivery_log(self):
        self.hit("doctor")

    def probes(self):
        return doctor.Probes(
            which=lambda t: f"/usr/bin/{t}", version=lambda t: f"{t} 1.0", claude_logged_in=lambda: self.claude,
            installation_permissions=self.installation_permissions, http_status=lambda url: 200,
            sqs_attributes=lambda q: {}, delivery_log=self.delivery_log,
            declared_runtimes=lambda repo: {},
            repo_labels=lambda repo: self.labels.get(repo, set()), environ={})

    def env(self):
        def sleep(seconds):
            self.now += seconds

        return setup.Env(
            ask=self.ask, say=self.said.append, headless=lambda: False, flow=self.flow, probes=self.probes,
            visible_repos=self.visible_repos, existing_labels=lambda r: set(self.labels.get(r, set())),
            create_label=self.create_label, systemd_available=lambda: self.systemd, unit_dir=lambda: self.units,
            sleep=sleep, clock=lambda: self.now, user_exists=lambda login: login != "typo")


class _Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.cfg_path = self.tmp / "cfg" / "config.toml"
        env = mock.patch.dict(os.environ, {config.ENV_VAR: str(self.cfg_path)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("QUEUE_URL", None)
        self.world = World(self.tmp)

    def setup_run(self, *argv, world=None):
        world = world or self.world
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = setup.run(cli.build_parser().parse_args(["setup", *argv]), world.env())
        return rc, "\n".join(world.said) + out.getvalue(), err.getvalue()

    def snapshot(self):
        return {str(p.relative_to(self.tmp)): (p.read_text(), p.stat().st_mtime_ns)
                for p in sorted(self.tmp.rglob("*")) if p.is_file()}

    def assert_complete(self):
        cfg = config.load(self.cfg_path)
        self.assertEqual((cfg.app_id, cfg.event_source, cfg.owner_logins), ("42", "delivery-log", ("acme",)))
        self.assertEqual(cfg.enabled_repo_list(), frozenset({"acme/private", "acme/public"}))
        wanted = set(onboard.canonical_labels())
        self.assertEqual(self.world.labels, {"acme/private": wanted, "acme/public": wanted})
        self.assertEqual(len(self.world.label_writes), 2 * len(wanted))  # none created twice
        self.assertEqual(len(self.world.apps), 1)
        self.assertEqual(sorted(p.name for p in self.world.units.iterdir()),
                         sorted([service_install.UNIT_NAME, service_install.SLICE_NAME]))
        self.assertEqual(sorted(p.name for p in self.cfg_path.parent.iterdir()),
                         ["app.pem", "config.toml", "webhook-secret"])


class FullRunTest(_Case):
    def test_a_misspelled_owner_login_is_refused_and_nothing_saved(self):
        rc, out, err = self.setup_run("--owner", "typo")
        self.assertNotEqual(rc, 0)
        self.assertIn("'typo' is not a GitHub login", out + err)
        self.assertFalse(self.cfg_path.exists())
        self.assertEqual(self.world.apps, [])

    def test_full_run_with_the_default_source(self):
        rc, out, err = self.setup_run()
        self.assertEqual((rc, err), (0, ""), out)
        self.assert_complete()
        self.assertEqual(self.world.apps[0]["hook_attributes"], {"url": setup.PLACEHOLDER_WEBHOOK, "active": True})
        self.assertIn("https://github.com/apps/acme-fleet/installations/new", out)
        self.assertIn("WARNING: acme/public is PUBLIC", out)
        self.assertNotIn("WARNING: acme/private", out)
        self.assertIn("[OK  ] delivery-log", out)
        self.assertIn("[WARN] fleet-repo: [repos] fleet is empty, so no fleet fault issue is filed", out)
        self.assertIn("set [repos] fleet in config.toml", out)
        self.assertNotIn("sqs:", out)
        unit = (self.world.units / service_install.UNIT_NAME).read_text()
        for absent in ("QUEUE_URL", "AWS", "WEBHOOK_SECRET", "{{"):
            self.assertNotIn(absent, unit)
        self.assertIn("-m consumer.poll", unit)

    def test_second_run_changes_nothing(self):
        self.assertEqual(self.setup_run()[0], 0)
        before, writes = self.snapshot(), list(self.world.label_writes)
        self.world.asked.clear()
        rc, out, err = self.setup_run()
        self.assertEqual((rc, err), (0, ""), out)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.world.label_writes, writes)
        self.assertEqual(self.world.asked, [])
        self.assertEqual(len(self.world.apps), 1)

    def test_interrupted_after_each_step_then_resumed(self):
        # each names the external step Ctrl-C arrives in, so every earlier step has finished
        for point in ("approval", "install-wait", "list-repos", "mid-labels", "second-repo-labels", "doctor",
                      "service-offer"):
            with self.subTest(point):
                self.setUp()
                self.world.interrupt = point
                rc, out, err = self.setup_run()
                self.assertEqual(rc, 130, out)
                self.assertIn("resume", err)
                self.assertIsNone(self.world.interrupt, "the interruption never happened")
                rc, out, err = self.setup_run()
                self.assertEqual((rc, err), (0, ""), out)
                self.assert_complete()

    def test_interrupted_while_writing_the_app_files(self):
        real = init_app.write_secret_file

        def stop_after_key(path, data, force):
            real(path, data, force)
            raise KeyboardInterrupt

        with mock.patch.object(init_app, "write_secret_file", stop_after_key):
            self.assertEqual(self.setup_run()[0], 130)
        self.assertFalse(self.cfg_path.exists())
        rc, out, err = self.setup_run()
        self.assertEqual((rc, err), (0, ""), out)
        self.assertEqual((self.cfg_path.parent / "app.pem.orphaned").read_text(), "PEM")
        self.assertIn("delete it", out)
        self.assertEqual(config.load(self.cfg_path).app_id, "42")

    def test_the_leftover_message_links_to_where_the_app_is_listed(self):
        for argv, url in (((), "https://github.com/settings/apps"),
                          (("--org", "acme"), "https://github.com/organizations/acme/settings/apps")):
            with self.subTest(url):
                self.setUp()
                self.cfg_path.parent.mkdir(parents=True)
                (self.cfg_path.parent / "app.pem").write_text("PEM")
                rc, out, err = self.setup_run(*argv)
                self.assertEqual((rc, err), (0, ""), out)
                said = [line for line in self.world.said if "left by an unfinished run" in line]
                self.assertEqual(len(said), 1, out)
                self.assertTrue(said[0].endswith(f"delete it at {url}"), said[0])

    def test_a_failed_bot_user_id_lookup_keeps_the_key_and_resumes(self):
        def fails(slug):
            raise init_app.InitError("GET /users failed: timeout")

        real = self.world.flow

        def flow(args, env):
            built = real(args, env)
            built.bot_user_id = fails
            return built

        with mock.patch.object(self.world, "flow", flow):
            rc, _, err = self.setup_run()
        self.assertEqual(rc, 1)
        self.assertEqual((self.cfg_path.parent / "app.pem").read_text(), "PEM")
        self.assertIn("delete that App at https://github.com/settings/apps/acme-fleet", err)
        self.assertNotIn("the App was not created", err)
        rc, out, err = self.setup_run()
        self.assertEqual((rc, err), (0, ""), out)
        self.assertEqual((self.cfg_path.parent / "app.pem.orphaned").read_text(), "PEM")
        self.assertEqual(config.load(self.cfg_path).app_id, "42")

    def test_interrupted_between_the_two_unit_files(self):
        self.assertEqual(self.setup_run()[0], 0)
        (self.world.units / service_install.SLICE_NAME).unlink()
        unit = self.world.units / service_install.UNIT_NAME
        unit.write_text("# edited\n")
        rc, out, err = self.setup_run()
        self.assertEqual((rc, err), (0, ""), out)
        self.assertEqual(unit.read_text(), "# edited\n")
        self.assertTrue((self.world.units / service_install.SLICE_NAME).is_file())

    def test_a_poller_unit_of_another_name_gets_no_second_poller(self):
        self.world.units.mkdir(parents=True)
        (self.world.units / "my-poller.service").write_text("[Service]\nExecStart=/venv/bin/python -m consumer.poll\n")
        rc, out, err = self.setup_run()
        self.assertEqual((rc, err), (0, ""), out)
        self.assertIn("as my-poller.service; not adding another", out)
        self.assertEqual([p.name for p in self.world.units.iterdir()], ["my-poller.service"])

    def test_a_failed_doctor_stops_before_the_service_and_resumes(self):
        self.world.claude = False
        rc, _, err = self.setup_run()
        self.assertEqual(rc, 1)
        self.assertIn("doctor found problems", err)
        self.assertFalse(self.world.units.exists())
        self.world.claude = True
        self.assertEqual(self.setup_run()[0], 0)
        self.assert_complete()

    def test_app_never_installed_times_out_and_resumes(self):
        self.world.installs_after = 10 ** 6
        rc, _, err = self.setup_run("--wait", "30")
        self.assertEqual(rc, 1)
        self.assertIn("not installed", err)
        self.world.installed = True
        self.assertEqual(self.setup_run()[0], 0)
        self.assert_complete()


class ReposAndServiceTest(_Case):
    def test_empty_repo_answer_asks_again_and_end_of_input_stops(self):
        replies = iter(["", "1"])
        orig = self.world.ask

        def ask(prompt):
            if prompt.startswith("Repos to enable"):
                self.world.asked.append(prompt)
                return next(replies)
            return orig(prompt)
        self.world.ask = ask
        rc, _, err = self.setup_run()
        self.assertEqual(rc, 0, err)
        self.assertEqual(sum(p.startswith("Repos to enable") for p in self.world.asked), 2)

    def test_end_of_input_at_repo_prompt_stops(self):
        self.world.answers["Repos to enable"] = None
        rc, _, err = self.setup_run()
        self.assertEqual(rc, 1)
        self.assertIn("no repo chosen", err)

    def test_declined_public_repo_is_not_enabled_or_labelled(self):
        self.world.answers["Enable the public"] = "n"
        rc, _, err = self.setup_run()
        self.assertEqual(rc, 0, err)
        self.assertEqual(config.load(self.cfg_path).enabled_repo_list(), frozenset({"acme/private"}))
        self.assertNotIn("acme/public", self.world.labels)

    def test_without_input_a_public_repo_needs_allow_public(self):
        self.world.answers["Enable the public"] = None
        rc, _, err = self.setup_run("--repo", "acme/public")
        self.assertEqual(rc, 1)
        self.assertIn("no repo enabled", err)
        self.assertEqual(self.world.label_writes, [])
        rc, _, err = self.setup_run("--repo", "ACME/Public", "--allow-public")
        self.assertEqual(rc, 0, err)
        self.assertEqual(config.load(self.cfg_path).enabled_repo_list(), frozenset({"acme/public"}))

    def test_repo_flag_adds_to_a_finished_install_and_rejects_unseen_repos(self):
        self.assertEqual(self.setup_run()[0], 0)
        rc, _, err = self.setup_run("--repo", "acme/nope")
        self.assertEqual(rc, 1)
        self.assertIn("cannot see acme/nope", err)
        self.assertEqual(self.setup_run("--repo", "acme/other")[0], 0)
        self.assertIn("acme/other", config.load(self.cfg_path).enabled_repo_list())

    def test_service_is_offered_only_with_systemd(self):
        self.world.systemd = False
        rc, out, err = self.setup_run()
        self.assertEqual(rc, 0, err)
        self.assertFalse(any(p.startswith("Install the systemd") for p in self.world.asked))
        self.assertFalse(self.world.units.exists())
        self.assertIn("biffo-fleet run", out)
        rc, _, err = self.setup_run("--service")
        self.assertEqual(rc, 1)
        self.assertIn("not available", err)

    def test_declined_or_skipped_service(self):
        self.world.answers["Install the systemd"] = ""
        self.assertEqual(self.setup_run()[0], 0)
        self.assertEqual(self.setup_run("--no-service")[0], 0)
        self.assertFalse(self.world.units.exists())


class SqsTest(_Case):
    def test_sqs_run_and_second_run(self):
        rc, out, err = self.setup_run("--source", "sqs", "--webhook-url", HOOK, "--queue-url", QUEUE)
        self.assertEqual((rc, err), (0, ""), out)
        cfg = config.load(self.cfg_path)
        self.assertEqual((cfg.event_source, cfg.ingress_url), ("sqs", HOOK))
        self.assertEqual(self.world.apps[0]["hook_attributes"]["url"], HOOK)
        self.assertIn(f"Environment=QUEUE_URL={QUEUE}", (self.world.units / service_install.UNIT_NAME).read_text())
        before = self.snapshot()
        rc, out, err = self.setup_run()  # the queue URL comes from the installed unit
        self.assertEqual((rc, err), (0, ""), out)
        self.assertEqual(self.snapshot(), before)

    def test_a_drop_in_s_queue_url_overrides_the_unit_s(self):
        self.world.units.mkdir(parents=True)
        (self.world.units / service_install.UNIT_NAME).write_text("[Service]\nEnvironment=QUEUE_URL=old\n")
        drop_ins = self.world.units / f"{service_install.UNIT_NAME}.d"
        drop_ins.mkdir()
        (drop_ins / "queue.conf").write_text(f"[Service]\nEnvironment=QUEUE_URL={QUEUE}\n")
        env = dataclasses.replace(self.world.env(), ask=lambda prompt: self.fail(prompt))
        with mock.patch.dict(os.environ):
            os.environ.pop("QUEUE_URL", None)
            self.assertEqual(setup._queue_url(mock.Mock(queue_url=None), env), QUEUE)

    def test_missing_urls_stop_before_an_app_is_created(self):
        self.world.answers["the ingress webhook URL"] = None
        rc, _, err = self.setup_run("--source", "sqs")
        self.assertEqual(rc, 1)
        self.assertIn("--webhook-url", err)
        self.assertEqual(self.world.apps, [])

    def test_an_existing_config_keeps_its_source(self):
        self.assertEqual(self.setup_run()[0], 0)
        rc, _, err = self.setup_run("--source", "sqs")
        self.assertEqual(rc, 1)
        self.assertIn("delivery-log event source", err)

    def test_service_install_still_needs_a_queue_url_for_sqs(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = cli.main(["service", "install", "--dest", str(self.world.units)])
        self.assertEqual(rc, 2)
        self.assertIn("--queue-url", err.getvalue())


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class NoBrowserTest(_Case):
    """The real wait for the manifest code, on a machine where no browser can open."""

    def run_headless(self, read_paste, *argv):
        env = self.world.env()
        env.flow = None
        env.headless = lambda: True
        env.read_paste = read_paste
        real = setup._real_flow

        def flow(args, e):
            f = real(args, e)
            f.convert = lambda code: (self.codes.append(code) or {"id": 42, "slug": "acme-fleet", "pem": "PEM"})
            f.bot_user_id = lambda slug: 777
            return f

        self.codes = []
        env.flow = flow
        out, err = io.StringIO(), io.StringIO()
        opened = mock.Mock()
        with (contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
              mock.patch.object(init_app.webbrowser, "open", opened)):
            rc = setup.run(cli.build_parser().parse_args(["setup", "--port", str(_free_port()), *argv]), env)
        opened.assert_not_called()
        return rc, "\n".join(self.world.said), err.getvalue()

    def state(self):
        page = (self.cfg_path.parent / setup.PAGE_FILE).read_text()
        return page.split("?state=")[1].split('"')[0]

    def test_pasted_redirect_address(self):
        lines = [None, "http://127.0.0.1:1/callback?code=stale123456&state=old", "nonsense", ""]

        def paste(timeout):
            if lines:
                return lines.pop(0)
            return f"http://127.0.0.1:1/callback?code=abcdef123456&state={self.state()}\n"

        rc, out, err = self.run_headless(paste)
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.codes, ["abcdef123456"])
        self.assertIn("state mismatch", out)
        self.assertIn("ssh -L", out)
        self.assertIn("--bind 0.0.0.0", out)
        self.assertIn('name="manifest"', out)
        self.assertFalse((self.cfg_path.parent / setup.PAGE_FILE).exists())

    def test_pasted_bare_code_with_the_browser_flag(self):
        rc, _, err = self.run_headless(lambda timeout: "abcdef123456\n", "--no-browser")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.codes, ["abcdef123456"])

    def test_published_port_without_any_input(self):
        """No stdin at all (EOF): the redirect through the published or forwarded port completes the step."""
        threads = []

        def paste(timeout):
            state = self.state()
            port = int(next(w for w in "\n".join(self.world.said).split() if w.startswith("127.0.0.1:")
                            and w.split(":")[1].isdigit()).split(":")[1])

            def browser():
                urllib.request.urlopen(f"http://127.0.0.1:{port}/callback?code=viaport1234&state={state}",
                                       timeout=10).read()

            threads.append(threading.Thread(target=browser))
            threads[-1].start()
            raise EOFError

        rc, _, err = self.run_headless(paste, "--bind", "0.0.0.0")
        for t in threads:
            t.join(10)
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.codes, ["viaport1234"])

    def held_open(self, port):
        """A connection that sends no request, like a browser's pre-connection."""
        idle = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.addCleanup(idle.close)
        return idle

    def test_callback_is_served_while_a_connection_is_held_open(self):
        port, idle = _free_port(), []

        def announce(_):
            idle.append(self.held_open(port))
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/callback?code=viaport1234&state=st", timeout=5).read()
            except OSError:
                idle[0].close()  # or the server never shuts down and the test hangs instead of failing
                raise

        code = init_app.wait_for_code({}, "https://example.invalid/", "st", port, timeout=5, announce=announce,
                                      open_browser=False)
        self.assertEqual(code, "viaport1234")

    def test_pasted_code_finishes_while_a_connection_is_held_open(self):
        port, got = _free_port(), []

        def paste(timeout):
            time.sleep(0.5)  # let the server take the held connection first
            return "abcdef123456\n"

        wait = threading.Thread(daemon=True, target=lambda: got.append(init_app.wait_for_code(
            {}, "https://example.invalid/", "st", port, announce=lambda _: self.held_open(port),
            open_browser=False, read_paste=paste)))
        wait.start()
        wait.join(5)
        self.assertEqual(got, ["abcdef123456"])

    def test_a_silent_connection_is_dropped(self):
        port, received = _free_port(), []

        def announce(_):
            idle = self.held_open(port)
            try:
                received.append(idle.recv(1))  # b"" once the server closes it
            finally:
                idle.close()

        with mock.patch.object(init_app, "CONNECTION_SECONDS", 0.2), self.assertRaises(init_app.InitError):
            init_app.wait_for_code({}, "https://example.invalid/", "st", port, timeout=0, announce=announce,
                                   open_browser=False)
        self.assertEqual(received, [b""])

    def test_parse_pasted(self):
        self.assertEqual(init_app.parse_pasted(" http://127.0.0.1:8765/callback?code=abcdefgh&state=s ", "s"),
                         "abcdefgh")
        for bad in ("yes", "http://127.0.0.1/callback?code=abcdefgh&state=x", "two words here"):
            with self.assertRaises(init_app.InitError):
                init_app.parse_pasted(bad, "s")

    def test_headless_detection(self):
        with (mock.patch.object(setup, "in_container", lambda: False),
              mock.patch.dict(os.environ, {"SSH_CONNECTION": "x", "DISPLAY": ":0"})):
            self.assertTrue(setup.headless())
        with mock.patch.object(setup, "in_container", lambda: True):
            self.assertTrue(setup.headless())


class ImportOrderTest(unittest.TestCase):
    def test_setup_does_not_bind_the_app_before_the_config_exists(self):
        """consumer.gh_app reads the App id and key path at import: setup must not import it up front."""
        code = ("import sys; from consumer import cli, setup; cli.build_parser().parse_args(['setup']); "
                "sys.exit('consumer.gh_app' in sys.modules)")
        self.assertEqual(subprocess.run([sys.executable, "-c", code], cwd=REPO, check=False).returncode, 0)


if __name__ == "__main__":
    unittest.main()


class IntakeLabelTest(_Case):
    def asked_intake(self):
        return [p for p in self.world.asked if p.startswith("Only pick up issues")]

    def intake_writes(self, name):
        return sorted(repo for repo, label in self.world.label_writes if label == name)

    def test_asks_once_creates_the_label_and_a_second_run_changes_nothing(self):
        self.world.answers["Only pick up issues"] = "biffo"
        rc, out, err = self.setup_run()
        self.assertEqual((rc, err), (0, ""), out)
        self.assertEqual(self.asked_intake(), ["Only pick up issues with this label (blank = every new issue): "])
        self.assertEqual(config.load(self.cfg_path).intake_label, "biffo")
        self.assertEqual(self.intake_writes("biffo"), ["acme/private", "acme/public"])
        before, writes = self.snapshot(), list(self.world.label_writes)
        self.world.asked.clear()
        rc, out, err = self.setup_run()
        self.assertEqual((rc, err), (0, ""), out)
        self.assertEqual((self.world.asked, self.snapshot(), self.world.label_writes), ([], before, writes))

    def test_a_blank_answer_is_saved_and_creates_no_label(self):
        self.assertEqual(self.setup_run()[0], 0)
        self.assertIn('[intake]\nlabel = ""', self.cfg_path.read_text())
        self.assert_complete()  # only the fleet's own labels
        self.world.asked.clear()
        self.assertEqual(self.setup_run()[0], 0)
        self.assertEqual(self.asked_intake(), [])

    def test_the_flag_skips_the_question_and_can_change_the_answer(self):
        for label in ("team [a", "bots", ""):
            rc, out, err = self.setup_run("--intake-label", label)
            self.assertEqual((rc, err), (0, ""), out)
            cfg = config.load(self.cfg_path)
            self.assertEqual((cfg.intake_label, cfg.app_id), (label, "42"))
        self.assertEqual(self.asked_intake(), [])
        self.assertEqual(self.intake_writes("bots"), ["acme/private", "acme/public"])

    def test_an_existing_label_in_another_case_is_not_created(self):
        self.world.labels = {"acme/private": {"Biffo"}}
        self.assertEqual(self.setup_run("--intake-label", "biffo")[0], 0)
        self.assertEqual(self.intake_writes("biffo"), ["acme/public"])

    def test_a_refused_flag_creates_nothing_and_a_refused_answer_asks_again(self):
        rc, _, err = self.setup_run("--intake-label", "Ready")
        self.assertEqual(rc, 1)
        self.assertIn("fleet's own labels", err)
        self.assertEqual((self.world.apps, self.cfg_path.exists()), ([], False))
        replies = iter(["a,b", "ok"])
        orig = self.world.ask

        def ask(prompt):
            if prompt.startswith("Only pick up issues"):
                return next(replies)
            return orig(prompt)

        self.world.ask = ask
        rc, out, err = self.setup_run()
        self.assertEqual(rc, 0, err)
        self.assertIn("must not contain a comma", out)
        self.assertEqual(config.load(self.cfg_path).intake_label, "ok")

    def test_a_quoted_answer_is_refused_and_asked_again(self):
        replies = iter(['"fleet"', "fleet"])
        orig = self.world.ask

        def ask(prompt):
            if prompt.startswith("Only pick up issues"):
                return next(replies)
            return orig(prompt)

        self.world.ask = ask
        rc, out, err = self.setup_run()
        self.assertEqual(rc, 0, err)
        self.assertIn("must not contain a double quote", out)
        self.assertEqual(config.load(self.cfg_path).intake_label, "fleet")
        self.assertEqual(self.intake_writes('"fleet"'), [])

    def test_without_input_nothing_is_saved(self):
        self.world.answers["Only pick up issues"] = None
        rc, _, err = self.setup_run()
        self.assertEqual(rc, 0, err)
        self.assertNotIn("[intake]", self.cfg_path.read_text())

    def onboarded(self, label, have):
        """The labels `onboard` creates in a repo that already has the canonical ones and `have`."""
        path, made = self.tmp / "onboard.toml", []
        path.write_text(f'[intake]\nlabel = "{label}"\n')
        rc = onboard.onboard("acme/x", path, existing=lambda r: set(onboard.canonical_labels()) | have,
                             create=lambda repo, name, *a: made.append(name), say=lambda _: None,
                             sees=lambda r: True)
        self.assertEqual(rc, 0)
        return made

    def test_onboard_creates_the_label_only_when_set_and_missing(self):
        self.assertEqual(self.onboarded("biffo", set()), ["biffo"])
        self.assertEqual(self.onboarded("biffo", {"BIFFO"}), [])
        self.assertEqual(self.onboarded("", set()), [])

    def test_doctor_reports_a_missing_intake_label(self):
        canonical = set(onboard.canonical_labels())
        cfg = config.from_dict({"intake": {"label": "Biffo"}, "repos": {"enabled": ["acme/x"]}})
        missing = doctor.check_labels(doctor.Probes(repo_labels=lambda r: canonical), cfg, canonical)[0]
        self.assertEqual((missing.status, missing.detail, missing.fix),
                         (doctor.FAIL, "missing Biffo", "run `biffo-fleet onboard acme/x`"))
        present = doctor.check_labels(doctor.Probes(repo_labels=lambda r: canonical | {"biffo"}), cfg, canonical)[0]
        self.assertEqual(present.status, doctor.OK)


class FirstInstallTest(_Case):
    """Found in the timed 0.1.0 container install (#921)."""

    def test_the_app_is_named_after_the_account_not_the_taken_default(self):  # #1264
        rc, out, err = self.setup_run()
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.world.apps[0]["name"], "biffo-fleet-acme")

    def test_a_login_github_cannot_check_is_accepted(self):  # #1266: offline or rate-limited
        world = self.world
        env = world.env
        world.env = lambda: dataclasses.replace(env(), user_exists=lambda login: None)
        rc, out, err = self.setup_run()
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(config.load(self.cfg_path).owner_logins, ("acme",))
