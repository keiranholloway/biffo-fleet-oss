"""Declared runtimes against what the agents run, and doctor's warnings for them, against fake probes."""

import json
import os
import subprocess
import tempfile
import typing
import unittest
from pathlib import Path
from unittest import mock

from consumer import (
    app_spec,
    checks,
    config,
    doctor,
    release_cut,
    runtimes,
    service_install,
)

INSTALLED = {"node": "v20.19.2", "python3": "Python 3.13.5"}


def one(file, text, installed=INSTALLED.get):
    return runtimes.compare(file, text, installed)


def engines(wanted):
    return f'{{"engines": {{"node": "{wanted}"}}}}'


class CompareTest(unittest.TestCase):
    def test_nvmrc_and_python_version(self):
        for file, text, status in (
            (".nvmrc", "24\n", runtimes.MISMATCH),
            (".nvmrc", "v20.1.0\n", runtimes.MATCH),
            (".nvmrc", "20.x # ci\n", runtimes.MATCH),
            (".python-version", "3.12\n", runtimes.MISMATCH),
            (".python-version", "3.13.1\n", runtimes.MATCH),
            (".python-version", "3\n", runtimes.MATCH),
            (".python-version", "cpython-3.13\n", runtimes.MATCH),
            (".python-version", "2.7\n", runtimes.MISMATCH),
            (".python-version", "3.12\n3.13\n", runtimes.MATCH),
        ):
            with self.subTest(file=file, text=text):
                self.assertEqual(one(file, text).status, status)

    def test_engines_ranges_are_judged_by_the_installed_major(self):
        inside = (
            ">=20",
            ">= 18.0.0",
            "^20.11.0",
            "~20.1",
            "20",
            "20.x",
            "*",
            "",
            "18 || >=20",
            "18 - 22",
            ">=18 <21",
            "<=20",
            ">20.1",
            "^18.18.0 || ^20.9.0",
        )
        outside = (
            ">=22",
            "^24.0.0",
            "24",
            "<20",
            ">20",
            "18 || 22",
            "14 - 18",
            ">=21 <23",
            "<=19.9",
            ">=20 <20",
            "^18.18.0 || >=21.0.0-0",
        )
        for wanted in inside:
            with self.subTest(wanted=wanted):
                self.assertEqual(one("package.json", engines(wanted)).status, runtimes.MATCH)
        for wanted in outside:
            with self.subTest(wanted=wanted):
                self.assertEqual(one("package.json", engines(wanted)).status, runtimes.MISMATCH)

    def test_what_cannot_be_read_or_parsed_is_never_a_match(self):
        for file, text in (
            (".nvmrc", None),
            (".nvmrc", ""),
            (".nvmrc", "lts/*"),
            (".python-version", "pypy3.10"),
            ("package.json", "{not json"),
            ("package.json", "[]"),
            ("package.json", engines("latest")),
            ("package.json", '{"engines": {"node": 20}}'),
        ):
            with self.subTest(file=file, text=text):
                self.assertEqual(one(file, text).status, runtimes.UNCHECKED)

        def broken(tool):
            raise OSError("boom")

        self.assertEqual(one(".nvmrc", "20", broken).status, runtimes.UNCHECKED)
        self.assertEqual(one(".nvmrc", "20", lambda tool: "who knows").status, runtimes.UNCHECKED)

    def test_nothing_declared(self):
        for text in ("{}", '{"engines": {"npm": ">=10"}}'):
            self.assertIsNone(one("package.json", text))
        self.assertEqual(runtimes.compare_repo({}, INSTALLED.get), [])


class DoctorRuntimeTest(unittest.TestCase):
    def results(self, files, installed=INSTALLED.get):
        cfg = config.Config(enabled_repos=("acme/one",))

        def declared(repo):
            if isinstance(files, Exception):
                raise files
            return files

        return doctor.check_runtimes(doctor.Probes(declared_runtimes=declared, agent_runtime=installed), cfg)

    def assertWarns(self, result, *wanted):
        self.assertEqual((result.name, result.status), ("runtime:acme/one", doctor.WARN))
        self.assertTrue(result.fix)
        for text in ("acme/one", *wanted):
            self.assertIn(text, result.detail)

    def test_warnings_name_the_repo_file_and_both_versions(self):
        for file, text, declared, have in (
            (".nvmrc", "24\n", "24", "20.19.2"),
            (".python-version", "3.12\n", "3.12", "3.13.5"),
            ("package.json", engines("^24.0.0"), "^24.0.0", "20.19.2"),
        ):
            with self.subTest(file=file):
                [got] = self.results({file: text})
                self.assertWarns(got, file, declared, have)

    def test_a_runtime_that_is_not_installed_is_a_warning(self):
        [got] = self.results({".nvmrc": "24"}, lambda tool: None)
        self.assertWarns(got, ".nvmrc", "24", "not installed")

    def test_no_warning_for_a_match_a_satisfied_range_or_nothing_declared(self):
        for files in ({".nvmrc": "20"}, {"package.json": engines(">=20")}, {}, {"package.json": "{}"}):
            with self.subTest(files=files):
                self.assertEqual([r.status for r in self.results(files)], [doctor.OK])

    def test_could_not_be_checked(self):
        [got] = self.results({".nvmrc": None})
        self.assertWarns(got, ".nvmrc", "could not be checked")
        [got] = self.results(RuntimeError("the base branch could not be read"))
        self.assertWarns(got, "could not be checked")

    def test_run_checks_includes_them_and_they_do_not_fail_doctor(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            path.write_text('[repos]\nenabled = ["acme/one"]\n')
            probes = doctor.Probes(
                which=lambda t: f"/usr/bin/{t}",
                version=lambda t: f"{t} 1.0",
                claude_logged_in=lambda: True,
                installation_permissions=lambda: {"acme": dict(app_spec.PERMISSIONS)},
                http_status=lambda url: 200,
                sqs_attributes=lambda q: {},
                repo_labels=lambda repo: set(),
                environ={},
                declared_runtimes=lambda repo: {".nvmrc": "24"},
                agent_runtime=INSTALLED.get,
            )
            got = {r.name: r for r in doctor.run_checks(probes, path)}
        self.assertEqual(got["runtime:acme/one"].status, doctor.WARN)


def agents(uv="Python 3.13.14"):
    """A probe where `python3` is 3.14 and uv chooses `uv`: a version, None for no match, or an error."""

    def installed(tool, request=""):
        if tool != "uv":
            return "Python 3.14.4"
        if isinstance(uv, Exception):
            raise uv
        return uv

    return installed


class UvTest(unittest.TestCase):
    FILES: typing.ClassVar = {".python-version": "3.13\n", runtimes.UV_LOCK: ""}

    def test_a_uv_repo_is_compared_with_the_python_uv_chooses(self):
        [got] = runtimes.compare_repo(self.FILES, agents())
        self.assertEqual((got.status, got.installed), (runtimes.MATCH, "3.13.14"))

    def test_a_mismatch_is_found_when_uv_has_none_and_without_uv(self):
        [got] = runtimes.compare_repo(self.FILES, agents(None))
        self.assertEqual(got.status, runtimes.MISMATCH)
        self.assertEqual(got.words(), ".python-version declares python 3.13, but uv has no matching Python installed")
        [got] = runtimes.compare_repo({".python-version": "3.13\n"}, agents())
        self.assertEqual((got.status, got.installed), (runtimes.MISMATCH, "3.14.4"))

    def test_uv_that_cannot_answer_is_could_not_be_checked(self):
        [got] = runtimes.compare_repo(self.FILES, agents(RuntimeError("`uv` is not installed")))
        self.assertEqual(got.status, runtimes.UNCHECKED)
        [got] = runtimes.compare_repo({**self.FILES, runtimes.UV_LOCK: None}, agents())
        self.assertEqual(got.status, runtimes.UNCHECKED)

    def test_doctor_gives_the_same_answer(self):
        cfg = config.Config(enabled_repos=("acme/one",))
        for uv, status in (("Python 3.13.14", doctor.OK), (None, doctor.WARN), (OSError("boom"), doctor.WARN)):
            with self.subTest(uv=uv):
                probes = doctor.Probes(declared_runtimes=lambda repo: self.FILES, agent_runtime=agents(uv))
                self.assertEqual([r.status for r in doctor.check_runtimes(probes, cfg)], [status])

    def test_a_uv_lock_at_the_root_or_below_marks_the_repo(self):
        for paths, truncated, wanted in (
            (["uv.lock"], False, {runtimes.UV_LOCK: ""}),
            (["services/api/uv.lock"], False, {runtimes.UV_LOCK: ""}),
            (["node_modules/x/uv.lock", "a.py"], False, {}),
            (["a.py"], True, {runtimes.UV_LOCK: None}),
            (None, False, {runtimes.UV_LOCK: None}),
        ):
            with self.subTest(paths=paths, truncated=truncated):
                tree = {"tree": [{"path": p} for p in paths or []], "truncated": truncated}
                listed = subprocess.CompletedProcess([], 1 if paths is None else 0, json.dumps(tree), "")
                with (
                    mock.patch.object(release_cut, "integration_branch", return_value="dev"),
                    mock.patch.object(
                        checks,
                        "_read_file",
                        side_effect=lambda r, n, ref: ("ok", "3.13") if n == ".python-version" else ("absent", None),
                    ),
                    mock.patch.object(checks, "_gh", return_value=listed),
                ):
                    got = runtimes.read_declarations("acme/one")
                self.assertEqual(got, {".python-version": "3.13", **wanted})

    def test_a_checkout_s_uv_lock_is_found_below_the_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(runtimes.checkout_uses_uv(Path(tmp)))
            (Path(tmp) / "api").mkdir()
            (Path(tmp) / "api" / "uv.lock").write_text("")
            self.assertTrue(runtimes.checkout_uses_uv(Path(tmp)))

    def test_uv_is_asked_without_downloading(self):
        with tempfile.TemporaryDirectory() as tmp:
            python = Path(tmp) / "py"
            python.write_text("#!/bin/sh\necho Python 3.13.14\n")
            uv = Path(tmp) / "uv"
            for script in (python, uv):
                script.touch()
                script.chmod(0o755)

            def answers(body):
                uv.write_text(f"#!/bin/sh\n{body}\n")
                return runtimes.installed_version("uv", "3.13")

            with mock.patch.object(runtimes, "agent_path", lambda: tmp), mock.patch.dict(os.environ):
                os.environ.pop("UV_PYTHON", None)
                wanted = "python find --no-project --system --no-python-downloads 3.13"
                self.assertEqual(answers(f'[ "$*" = "{wanted}" ] && echo {python}'), "Python 3.13.14")
                self.assertIsNone(answers("echo 'error: No interpreter found for Python 3.13' >&2; exit 2"))
                with self.assertRaises(RuntimeError):
                    answers("echo 'error: broken' >&2; exit 2")
                uv.unlink()
                with self.assertRaises(RuntimeError):
                    runtimes.installed_version("uv", "3.13")


class ProbeTest(unittest.TestCase):
    def test_reads_the_base_branch_and_marks_an_unreadable_file(self):
        answers = {".nvmrc": ("ok", "24\n"), ".python-version": ("absent", None), "package.json": ("error", None)}
        with (
            mock.patch.object(release_cut, "integration_branch", return_value="dev"),
            mock.patch.object(checks, "_read_file", side_effect=lambda r, name, ref: answers[name]) as read,
        ):
            self.assertEqual(runtimes.read_declarations("acme/one"), {".nvmrc": "24\n", "package.json": None})
        self.assertEqual({c.args[2] for c in read.call_args_list}, {"dev"})
        with mock.patch.object(release_cut, "integration_branch", return_value=None), self.assertRaises(RuntimeError):
            runtimes.read_declarations("acme/one")

    def test_the_installed_unit_s_path_is_the_one_searched(self):
        with tempfile.TemporaryDirectory() as tmp:
            node = Path(tmp) / "node"
            node.write_text("#!/bin/sh\necho v24.1.0\n")
            node.chmod(0o755)
            (Path(tmp) / service_install.UNIT_NAME).write_text(f"[Service]\nEnvironment=PATH={tmp}\n")
            with mock.patch.object(service_install, "default_unit_dir", return_value=Path(tmp)):
                self.assertEqual(runtimes.installed_version("node"), "v24.1.0")
                self.assertIsNone(runtimes.installed_version("python3"))
                node.write_text("#!/bin/sh\nexit 1\n")
                with self.assertRaises((RuntimeError, subprocess.SubprocessError)):
                    runtimes.installed_version("node")

    def test_a_poller_unit_of_another_name_is_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            units = Path(tmp)

            def write(name, path, exec_start='/bin/sh -c \'exec python -c "from consumer.poll import main"\''):
                (units / name).write_text(f"[Service]\nEnvironment=PATH={path}\nExecStart={exec_start}\n")

            with mock.patch.object(service_install, "default_unit_dir", return_value=units):
                path, why = runtimes.agent_path_source()
                self.assertIsNone(path)
                self.assertIn("no unit", why)
                write("other.service", "/elsewhere", "/usr/bin/true")
                self.assertIsNone(runtimes.agent_path())
                write("biffo-fleet-v2-poller.service", "%h/bin")
                self.assertEqual(runtimes.agent_path(), f"{Path.home()}/bin")
                write("second.service", "/second", "/venv/bin/biffo-fleet run")
                path, why = runtimes.agent_path_source()
                self.assertIsNone(path)
                self.assertIn("biffo-fleet-v2-poller.service, second.service", why)
                (units / "default.target.wants").mkdir()
                (units / "default.target.wants" / "second.service").symlink_to(units / "second.service")
                self.assertEqual(runtimes.agent_path(), "/second")
                (units / "default.target.wants" / "second.service").unlink()
                write(service_install.UNIT_NAME, "/standard")
                self.assertEqual(runtimes.agent_path(), "/standard")

    def test_a_drop_in_s_path_overrides_the_unit_s(self):
        with tempfile.TemporaryDirectory() as tmp:
            units = Path(tmp)
            unit = units / service_install.UNIT_NAME
            unit.write_text("[Service]\nEnvironment=PATH=/a\n")

            def drop_in(directory, name, body):
                (units / directory).mkdir(exist_ok=True)
                (units / directory / name).write_text(f"[Service]\n{body}\n")
                return str(units / directory / name)

            with mock.patch.object(service_install, "default_unit_dir", return_value=units):
                drop_in("service.d", "p.conf", "Environment=PATH=/every-service")
                own = drop_in(f"{unit.name}.d", "p.conf", 'Environment=A=1 "PATH=/effective"')
                drop_in(f"{unit.name}.d", "ignored.txt", "Environment=PATH=/not-a-conf")
                self.assertEqual(runtimes.agent_path_source(), ("/effective", own))
                later = drop_in("biffo-.service.d", "z.conf", "Environment=PATH=/later-name")
                self.assertEqual(runtimes.agent_path_source(), ("/later-name", later))
                drop_in(f"{unit.name}.d", "zz.conf", "Environment=")
                path, why = runtimes.agent_path_source()
                self.assertIsNone(path)
                self.assertIn("sets no PATH", why)
                (units / f"{unit.name}.d" / "zz.conf").write_bytes(b"\xff\xfe")
                path, why = runtimes.agent_path_source()
                self.assertIsNone(path)
                self.assertIn("could not be read", why)
                self.assertIn("zz.conf", why)

    def test_a_drop_in_s_exec_start_decides_which_unit_is_the_poller(self):
        with tempfile.TemporaryDirectory() as tmp:
            units = Path(tmp)
            (units / "x.service").write_text("[Service]\nExecStart=/usr/bin/true\n")
            (units / "x.service.d").mkdir()
            drop_in = units / "x.service.d" / "p.conf"
            drop_in.write_text("[Service]\nExecStart=\nExecStart=/venv/bin/biffo-fleet run\n")
            self.assertEqual(service_install.poller_units(units), [units / "x.service"])
            (units / "x.service").write_text("[Service]\nExecStart=/venv/bin/biffo-fleet run\n")
            drop_in.write_text("[Service]\nExecStart=\nExecStart=/usr/bin/true\n")
            self.assertEqual(service_install.poller_units(units), [])

    def test_unit_lines_are_read_as_systemd_reads_them(self):
        cases = {
            "a comment ending in a backslash": ("[Service]\n# note \\\nEnvironment=PATH=/b", "/b"),
            "a comment inside a continuation": ("[Service]\nEnvironment=A=1 \\\n# c\n ; d \\\nPATH=/b", "/b"),
            "another section": ("[Unit]\nEnvironment=PATH=/b", "/a"),
            "before any section": ("Environment=PATH=/b", "/a"),
            "back under [Service]": ("[Unit]\nDescription=x\n  [Service]  \nEnvironment = PATH=/b", "/b"),
            "an escaped backslash": ("[Service]\nDescription=x \\\\\nEnvironment=PATH=/b", "/b"),
            "a continuation at the end of the file": ("[Service]\nEnvironment=PATH=/b \\", "/b"),
        }
        for case, (body, expected) in cases.items():
            with self.subTest(case), tempfile.TemporaryDirectory() as tmp:
                unit = Path(tmp) / "x.service"
                unit.write_text("[Service]\nEnvironment=PATH=/a\n")
                (Path(tmp) / "x.service.d").mkdir()
                (Path(tmp) / "x.service.d" / "p.conf").write_text(body + "\n")
                self.assertEqual(service_install.unit_environment(unit)["PATH"][0], expected)

    def test_the_poller_s_exec_start_is_read_as_systemd_reads_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            unit = Path(tmp) / "x.service"
            run = "ExecStart=/venv/bin/biffo-fleet run"
            for body, found in (
                (f"[Unit]\n{run}", []),
                (f"[Service]\n# note \\\n{run}", [unit]),
                ("[Service]\nExecStart=/venv/bin/biffo-fleet \\\n# c\nrun", [unit]),
                (f"[Service]\n{run}\n[Unit]\nExecStart=", [unit]),
                (f"[Service]\n{run}\nExecStart =", []),
            ):
                with self.subTest(body):
                    unit.write_text(body + "\n")
                    self.assertEqual(service_install.poller_units(Path(tmp)), found)

    def test_a_tool_runs_with_the_path_it_was_found_on(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name, body in (("node", 'exec real-node "$@"'), ("real-node", "echo v24.1.0")):
                (Path(tmp) / name).write_text(f"#!/bin/sh\n{body}\n")
                (Path(tmp) / name).chmod(0o755)
            with mock.patch.object(runtimes, "agent_path", lambda: tmp):
                self.assertEqual(runtimes.installed_version("node"), "v24.1.0")

    def test_the_installed_templates_are_recognised_as_pollers(self):
        common = {"workdir": "/w", "config_path": "/c", "max_concurrency": 1, "python": "/p"}
        for text in (
            service_install.render_unit(**common, region="r", queue_url="q", secret_file="/s"),
            service_install.render_delivery_log_unit(**common),
        ):
            with tempfile.TemporaryDirectory() as tmp:
                (Path(tmp) / "renamed.service").write_text(text)
                self.assertEqual([u.name for u in service_install.poller_units(Path(tmp))], ["renamed.service"])


if __name__ == "__main__":
    unittest.main()
