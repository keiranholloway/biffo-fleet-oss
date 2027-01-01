"""The installation guide's quickstart, followed command by command through the real CLI against fakes.

docs/operating/install.md is the specification: every `biffo-fleet ...` line in its shell blocks must
parse with the real parser and then run, with only the network and machine probes replaced. The guide
leads with `setup` (default source, then SQS); the manual route follows (init -> doctor -> onboard ->
service install). README.md leads with `setup` too. docs/operating/troubleshooting.md must name every
doctor check.
The CI job `quickstart` runs this module in a fresh container (scripts/quickstart_ci.sh).
"""
import io
import os
import re
import shlex
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from consumer import app_spec, cli, config, doctor, init_app, onboard, setup

REPO = Path(__file__).resolve().parent.parent
INSTALL = REPO / "docs" / "operating" / "install.md"
README = REPO / "README.md"
TROUBLE = REPO / "docs" / "operating" / "troubleshooting.md"


def doc_commands(path: Path) -> list[list[str]]:
    """Every `biffo-fleet ...` line inside a ```sh fence, as argv without the program name."""
    out, fenced = [], False
    for line in path.read_text().splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            fenced = not fenced and stripped in ("```sh", "```bash")
            continue
        if fenced and stripped.startswith("biffo-fleet "):
            out.append(shlex.split(stripped)[1:])
    return out


class QuickstartTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.cfg_path = self.tmp / "cfg" / "config.toml"
        p = mock.patch.dict(os.environ, {config.ENV_VAR: str(self.cfg_path)})
        p.start()
        self.addCleanup(p.stop)

    def cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_every_documented_command_parses(self):
        cmds = doc_commands(INSTALL)
        self.assertEqual([c[0] for c in cmds[:6]], ["setup", "setup", "init", "doctor", "onboard", "service"])
        self.assertEqual(cmds[0], ["setup"])
        self.assertIn("sqs", cmds[1])
        self.assertEqual(doc_commands(README)[0], ["setup"])
        for argv in cmds:
            cli.build_parser().parse_args(argv)  # exits (SystemExit) on an unknown command or flag

    def test_documented_setup_commands_run_end_to_end_against_fakes(self):
        for number, argv in enumerate(c for c in doc_commands(INSTALL) if c[0] == "setup"):
            cfg_path = self.tmp / f"setup{number}" / "config.toml"
            units = self.tmp / f"setup{number}" / "units"
            created = []
            flow = init_app.Flow(
                wait_for_code=lambda manifest, url, state, port: "code",
                convert=lambda code: {"id": 42, "slug": "acme-fleet", "pem": "PEM", "webhook_secret": "s"},
                bot_user_id=lambda slug: 777)
            probes = doctor.Probes(
                declared_runtimes=lambda repo: {},
                which=lambda t: f"/usr/bin/{t}", version=lambda t: f"{t} 1.0", claude_logged_in=lambda: True,
                installation_permissions=lambda: {"acme": dict(app_spec.PERMISSIONS)},
                http_status=lambda url: 200, sqs_attributes=lambda q: {}, delivery_log=lambda: None,
                repo_labels=lambda repo: set(onboard.canonical_labels()), environ={})
            answers = {"your GitHub login": "acme", "Repos to enable": "1", "Install the systemd": "y",
                       "Only pick up issues": ""}
            env = setup.Env(
                ask=lambda prompt: next(v for k, v in answers.items() if prompt.startswith(k)),
                flow=lambda args, env: flow, probes=lambda: probes,
                visible_repos=lambda: [("acme/widgets", True)], user_exists=lambda login: True,
                existing_labels=lambda repo: set(),
                create_label=lambda repo, name, color, text: created.append(name),
                systemd_available=lambda: True, unit_dir=lambda: units)
            with (mock.patch.dict(os.environ, {config.ENV_VAR: str(cfg_path)}),
                  mock.patch.object(setup, "Env", lambda: env)):
                rc, out, err = self.cli(argv)
            self.assertEqual((rc, err), (0, ""), out)
            self.assertNotIn("[FAIL]", out)
            self.assertEqual(set(created), set(onboard.canonical_labels()))
            self.assertEqual(config.load(cfg_path).enabled_repo_list(), frozenset({"acme/widgets"}))
            self.assertEqual(config.load(cfg_path).event_source, "sqs" if "sqs" in argv else "delivery-log")
            self.assertTrue((units / "biffo-fleet-poller.service").is_file())

    def test_manual_route_runs_end_to_end_against_fakes(self):
        created = []
        flow = init_app.Flow(
            wait_for_code=lambda manifest, url, state, port: "code",
            convert=lambda code: {"id": 42, "slug": "acme-fleet", "pem": "PEM", "webhook_secret": "s"},
            bot_user_id=lambda slug: 777)
        probes = doctor.Probes(
            declared_runtimes=lambda repo: {},
            which=lambda t: f"/usr/bin/{t}", version=lambda t: f"{t} 1.0", claude_logged_in=lambda: True,
            installation_permissions=lambda: {"acme": dict(app_spec.PERMISSIONS)},
            http_status=lambda url: 200, sqs_attributes=lambda q: {},
            repo_labels=lambda repo: set(onboard.canonical_labels()),
            environ={"QUEUE_URL": "https://sqs.eu-west-1.amazonaws.com/123456789012/my-fleet-events"})
        units = self.tmp / "units"
        steps = {c[0]: c for c in doc_commands(INSTALL) if c[0] != "setup"}
        for name in ("init", "doctor", "onboard", "service"):
            self.assertIn(name, steps, f"the manual route has no `biffo-fleet {name}` step")

        def api(path, token, method="GET", body=None):
            if path.startswith("/installation/repositories?"):
                return {"repositories": [{"full_name": steps["onboard"][1]}]}
            created.append(body["name"])

        with (mock.patch.object(init_app, "Flow", lambda: flow),
              mock.patch.object(doctor, "Probes", lambda: probes),
              mock.patch("consumer.gh_app.installation_token", lambda owner: "t"),
              mock.patch("consumer.gh_app._api_list", lambda path, token: []),
              mock.patch("consumer.gh_app._api", api)):
            rc, _, err = self.cli(steps["init"])
            self.assertEqual(rc, 0, err)
            self.assertTrue(self.cfg_path.is_file())
            rc, out, err = self.cli(steps["onboard"])
            self.assertEqual(rc, 0, err)
            self.assertEqual(set(created), set(onboard.canonical_labels()))
            rc, out, err = self.cli(steps["doctor"])
            self.assertEqual((rc, err), (0, ""), out)
            self.assertIn("all checks passed", out)
            rc, out, err = self.cli(steps["service"] + ["--dest", str(units)])
            self.assertEqual(rc, 0, err)
        self.assertTrue((units / "biffo-fleet-poller.service").is_file())
        self.assertTrue((units / "fleet-agents.slice").is_file())
        self.assertIn(steps["onboard"][1], config.load(self.cfg_path).enabled_repo_list())

    def test_troubleshooting_names_every_doctor_check(self):
        text = TROUBLE.read_text()
        src = (REPO / "consumer" / "doctor.py").read_text()
        names = set(re.findall(r'Result\(f?"([a-z-]+(?::[a-z{}.]+)?)"', src))
        self.assertTrue(names)
        for name in names:
            key = name.split(":")[0]
            self.assertIn(f"`{key}", text, f"troubleshooting.md does not mention doctor check {name}")
        self.assertIn("tool:openssl", text)


if __name__ == "__main__":
    unittest.main()
