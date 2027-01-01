"""The container image (Dockerfile, docs/operating/container.md), as far as it can be checked without Docker:
the pins and the non-root user, self-deploy being off in the image's file layout, the foreground poller stopping
on SIGTERM, and the documented commands. CI's `container` job builds the image and checks the same inside it.
"""
import importlib.util
import io
import json
import os
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from consumer import cli

REPO = Path(__file__).resolve().parent.parent
DOCKERFILE = (REPO / "Dockerfile").read_text()
DOCS = (REPO / "docs" / "operating" / "container.md").read_text()
INSTALL_DIR = "/opt/biffo-fleet/"


def copied() -> list[tuple[str, str]]:
    """(source, path under the install directory) for everything the Dockerfile copies from the build context."""
    out = []
    for line in re.findall(r"^COPY (?!--from)(.+)$", DOCKERFILE, re.M):
        *sources, dest = line.split()
        for source in sources:
            relative = dest.removeprefix(INSTALL_DIR)
            out.append((source, relative + Path(source).name if dest.endswith("/") else relative))
    return out


def image_tree(root: Path) -> Path:
    """The image's install directory, built from the Dockerfile's COPY lines."""
    tree = root / "biffo-fleet"
    for source, relative in copied():
        target = tree / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if (REPO / source).is_dir():
            shutil.copytree(REPO / source, target, ignore=shutil.ignore_patterns("__pycache__"))
        else:
            shutil.copy2(REPO / source, target)
    return tree


def install_ci():
    """scripts/container_install_ci.py as a module."""
    spec = importlib.util.spec_from_file_location("container_install_ci", REPO / "scripts" / "container_install_ci.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # its dataclass looks itself up there
    spec.loader.exec_module(module)
    return module


CI = install_ci()


class ProcessHost:
    """CI.Docker without Docker: each container is a process on this machine, the volume a directory that is
    its HOME, and the image its install directory laid out as the Dockerfile copies it."""

    def __init__(self, root: Path):
        self.tree = image_tree(root)
        self.volume = root / "data"
        # No systemd in the image. `gh` is the fake in every step here: the harness's own shim refuses all calls.
        tools = root / "tools"
        tools.mkdir()
        (tools / "systemctl").write_text("#!/bin/sh\nexit 1\n")
        (tools / "systemctl").chmod(0o755)
        fakes = REPO / "scripts" / "container_fakes"
        dropped = ("AWS_", "FLEET_", "BIFFO_", "ANTHROPIC_")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(dropped)}
        self.env.update(
            HOME=str(self.volume), PATH=os.pathsep.join([str(fakes), str(tools), os.environ["PATH"]]),
            PYTHONPATH=os.pathsep.join([str(fakes), str(self.tree)]), PYTHONDONTWRITEBYTECODE="1",
            PYTHONUNBUFFERED="1", TMPDIR=str(root), SSH_CONNECTION="headless, as in a container")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.processes = []

    def _start(self, argv, **kwargs):
        process = CI.Process(argv, env=self.env, cwd=str(self.volume), **kwargs)
        self.processes.append(process)
        return process

    def _fleet(self, args, **kwargs):
        entry = "import sys; from consumer.cli import main; sys.exit(main())"  # what `biffo-fleet` runs
        return self._start([sys.executable, "-c", entry, *args], **kwargs)

    def create_volume(self):
        self.volume.mkdir()

    def sign_in(self, run):
        return self._start([run.value("--entrypoint"), *run.args])

    def setup(self, run):
        args = ["127.0.0.1" if a == "0.0.0.0" else a for a in run.args]
        return self._fleet([*args, "--port", str(self.port)], answers=True)

    def host_port(self):
        return self.port

    def start_poller(self, run):
        return self._fleet(run.args or ["run"])

    def stop_poller(self, logs):
        logs.popen.send_signal(signal.SIGTERM)
        return logs.finish()

    def snapshot(self):
        env = {**self.env, "PYTHONPATH": ""}  # as CI.Docker takes it: a container without the fakes
        r = subprocess.run([sys.executable, "-c", CI.SNAPSHOT], env=env, capture_output=True, text=True,
                           timeout=60, check=True)
        return json.loads(r.stdout)

    def cleanup(self):
        for process in self.processes:
            process.close()


class ContainerInstallTest(unittest.TestCase):
    def test_every_documented_container_command_parses_with_the_real_cli(self):
        commands = CI.fleet_commands(DOCS)
        self.assertEqual({c[0] for c in commands}, {"setup", "run", "doctor", "onboard"})
        install = (REPO / "docs" / "operating" / "install.md").read_text()
        for argv in commands + CI.fleet_commands(install):
            with self.subTest(argv=argv), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
                try:
                    cli.build_parser().parse_args(argv)
                except SystemExit:
                    self.fail(f"`biffo-fleet {' '.join(argv)}` no longer parses: {err.getvalue()}")

    def test_a_documented_command_that_no_longer_parses_is_caught(self):
        broken = DOCS.replace("setup --bind 0.0.0.0", "setup --listen 0.0.0.0")
        argv = next(c for c in CI.fleet_commands(broken) if c[0] == "setup")
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.build_parser().parse_args(argv)

    def test_the_documented_install_runs_through_setup_to_a_stopped_poller_against_fakes(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        host = ProcessHost(Path(tmp.name))
        self.addCleanup(host.cleanup)
        with redirect_stdout(io.StringIO()) as out:
            CI.follow(host, DOCS)
        for step in ("Claude is signed in", "setup ends with doctor passing", "changes nothing", "stopped cleanly"):
            self.assertIn(step, out.getvalue())

    def test_docker_runs_the_documented_commands_with_only_names_port_and_terminal_changed(self):
        with redirect_stdout(io.StringIO()):
            _, setup, poller = CI.install_steps(DOCS)
        host = CI.Docker("image:tag")
        argv = host.command(setup, name="n")
        self.assertEqual(argv[:7], ["docker", "run", "-i", "--rm", "-p", "127.0.0.1::8765", "-v"])
        self.assertEqual(argv[7], f"{host.volume}:/data")
        self.assertEqual(argv[-4:], ["image:tag", "setup", "--bind", "0.0.0.0"])
        argv = host.command(poller, name="n", fake_gh=True, offline=True)
        self.assertIn("--memory", argv)
        self.assertEqual(argv[-1], "image:tag")
        self.assertNotIn("biffo-fleet", argv)
        for name in ("claude", "gh"):
            self.assertTrue(os.access(REPO / "scripts" / "container_fakes" / name, os.X_OK), name)

    def test_ci_runs_it_on_the_built_image(self):
        workflow = (REPO / ".github" / "workflows" / "ci.yml").read_text()
        self.assertIn('python3 scripts/container_install_ci.py "$IMAGE"', workflow)
        self.assertIn('scripts/container_derived_ci.sh "$IMAGE"', workflow)

    def derived_ci(self, node_version="v24.23.0", uid="10001"):
        """The script with a fake `docker`: what it built, and how it ended."""
        with tempfile.TemporaryDirectory() as tmp:
            docker = Path(tmp) / "docker"
            docker.write_text(
                "#!/bin/sh\n"
                'if [ "$1" = build ]; then cat > "$BUILT/$4"; fi\n'
                f'case "$*" in *"--entrypoint node "*) echo {node_version};; *"--entrypoint id "*) echo {uid};; esac\n'
            )
            docker.chmod(0o755)
            env = {**os.environ, "PATH": os.pathsep.join([tmp, os.environ["PATH"]]), "BUILT": tmp}
            done = subprocess.run([str(REPO / "scripts" / "container_derived_ci.sh"), "image"], cwd=REPO, env=env,
                                  capture_output=True, text=True, timeout=60, check=False)
            built = {f.name: f.read_text() for f in Path(tmp).glob("image-*")}
            return built, done

    def test_ci_builds_the_documented_derived_images_as_written(self):
        built, done = self.derived_ci()
        self.assertEqual(done.returncode, 0, done.stderr)
        for name, guide, heading in (
            ("image-derived", "organisation.md", "## Extra tools"),
            ("image-derived-node", "container.md", "### A system library and another Node major"),
        ):
            text = (REPO / "docs" / "operating" / guide).read_text().split(f"\n{heading}\n")[1]
            documented = re.search(r"```dockerfile\n(.*?)```", text, re.DOTALL).group(1)
            self.assertEqual(built[name], documented.replace("FROM biffo-fleet\n", "FROM image\n"))

    def test_ci_fails_on_another_node_major_or_user(self):
        for wrong in ({"node_version": "v20.19.2"}, {"uid": "0"}):
            with self.subTest(wrong):
                self.assertNotEqual(self.derived_ci(**wrong)[1].returncode, 0)


class DockerfileTest(unittest.TestCase):
    def test_base_images_are_pinned_by_version_and_digest(self):
        bases = re.findall(r"^FROM (\S+)", DOCKERFILE, re.M)
        self.assertEqual(len(bases), 2)
        for base in bases:
            self.assertRegex(base, r"^[a-z]+:\d+\.\d+\.\d+-[a-z-]+@sha256:[0-9a-f]{64}$")

    def test_bundled_tools_are_pinned(self):
        args = dict(re.findall(r"^ARG (\w+)=(\S+)$", DOCKERFILE, re.M))
        for name in ("CLAUDE_CODE_VERSION", "GH_VERSION", "GIT_VERSION", "OPENSSL_VERSION", "TINI_VERSION"):
            self.assertRegex(args[name], r"\d+\.\d+", name)
        self.assertRegex(args["DEBIAN_SNAPSHOT"], r"^\d{8}T\d{6}Z$")
        for name in ("GH_SHA256_AMD64", "GH_SHA256_ARM64"):
            self.assertRegex(args[name], r"^[0-9a-f]{64}$", name)
        for package in ("git", "openssl", "tini"):
            self.assertIn(f'"{package}=${{{package.upper()}_VERSION}}"', DOCKERFILE)
        self.assertIn("@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}", DOCKERFILE)

    def test_the_snapshot_sources_stay_usable_after_the_snapshot_expires(self):
        # The image's own sed, run on the two stanzas of the base image's debian.sources.
        sed = re.search(r"^    sed -i \\\n(.*?)/etc/apt/sources.list.d/debian.sources; \\$", DOCKERFILE, re.M | re.S)
        scripts = [e.replace("\\$", "$").replace("${DEBIAN_SNAPSHOT}", "20000101T000000Z")
                   for e in re.findall(r'-e "(.+)" \\$', sed.group(1), re.M)]
        sources = "".join(f"Types: deb\nURIs: http://deb.debian.org/{name}\nSuites: trixie\n\n"
                          for name in ("debian", "debian-security"))
        r = subprocess.run(["sed", *(a for s in scripts for a in ("-e", s))], input=sources, capture_output=True,
                           text=True, timeout=60, check=True)
        stanzas = r.stdout.strip().split("\n\n")
        self.assertEqual(len(stanzas), 2)
        for stanza in stanzas:
            self.assertIn("URIs: http://snapshot.debian.org/archive/", stanza)
            self.assertIn("\nCheck-Valid-Until: no\n", stanza)
        # The image's own `apt-get update` relies on the same setting, so building it exercises it.
        self.assertNotIn("Acquire::Check-Valid-Until", DOCKERFILE)

    def test_runs_as_non_root_with_one_volume_and_the_poller_in_the_foreground(self):
        self.assertRegex(re.findall(r"^USER (\S+)$", DOCKERFILE, re.M)[-1], r"^[1-9]\d*:[1-9]\d*$")
        self.assertEqual(re.findall(r"^VOLUME (.+)$", DOCKERFILE, re.M), ["/data"])
        self.assertIn("ENV HOME=/data", DOCKERFILE)
        self.assertIn('ENTRYPOINT ["/usr/bin/tini", "--", "biffo-fleet"]', DOCKERFILE)
        self.assertIn('CMD ["run"]', DOCKERFILE)

    def test_every_file_the_package_manifest_includes_is_copied(self):
        # `pip install` in the image fails on a force-include whose source the Dockerfile left behind.
        manifest = tomllib.loads((REPO / "pyproject.toml").read_text())
        with tempfile.TemporaryDirectory() as tmp:
            tree = image_tree(Path(tmp))
            for source in manifest["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]:
                self.assertTrue((tree / source).exists(), source)

    def test_the_build_context_admits_only_what_is_copied(self):
        ignore = (REPO / ".dockerignore").read_text().splitlines()
        self.assertIn("*", ignore)
        admitted = {line[1:] for line in ignore if line.startswith("!")}
        self.assertEqual(admitted, {source for source, _ in copied()})
        self.assertNotIn("enabled-repos.txt", admitted)  # the operator's allow-list is never baked in


class ImageLayoutTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tree = image_tree(Path(tmp.name))
        # The child's temp files go under this test's own directory, so even a killed child leaves none behind.
        self.env = {**os.environ, "PYTHONPATH": str(self.tree), "PYTHONDONTWRITEBYTECODE": "1", "TMPDIR": tmp.name}

    def test_self_deploy_is_off_in_the_container(self):
        code = (
            "import sys; sys.path.insert(0, sys.argv[1])\n"
            "from pathlib import Path\n"
            "import container_check\n"
            "container_check.self_deploy_is_off()\n"
            "from consumer import self_deploy\n"
            "assert self_deploy.DEPLOY_DIR == Path(sys.argv[2]).resolve(), self_deploy.DEPLOY_DIR\n"
        )
        r = subprocess.run([sys.executable, "-c", code, str(REPO / "scripts"), str(self.tree)], cwd=self.tree,
                           env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("self-deploy: off", r.stdout)
        self.assertIn("pull or build a new image", r.stdout)

    def test_the_quickstart_test_passes_with_what_the_container_job_adds(self):
        script = (REPO / "scripts" / "container_ci.sh").read_text()
        for flag, source, dest in re.findall(r'^cp (-r )?"\$SRC/(\S+)" "\$WORK/tree/(\S+)"$', script, re.M):
            (shutil.copytree if flag else shutil.copy2)(REPO / source, self.tree / dest)
        r = subprocess.run([sys.executable, "-m", "consumer._testing", "consumer.test_quickstart"], cwd=self.tree,
                           env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_foreground_poller_stops_cleanly_on_sigterm(self):
        proc = subprocess.Popen([sys.executable, str(REPO / "scripts" / "container_fake_poller.py")], cwd=self.tree,
                                env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        seen, deadline = b"", time.monotonic() + 60
        while b"fake-poller: reading" not in seen:
            self.assertLess(time.monotonic(), deadline, seen.decode())
            if select.select([proc.stdout], [], [], 1)[0]:
                chunk = os.read(proc.stdout.fileno(), 4096)
                self.assertTrue(chunk, "the poller exited before reading: " + seen.decode())
                seen += chunk
        proc.send_signal(signal.SIGTERM)
        out = seen.decode() + proc.communicate(timeout=60)[0].decode()
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("signal 15 received", out)
        self.assertIn("in-flight work finished", out)


class DocsTest(unittest.TestCase):
    def test_the_guide_covers_running_persistence_upgrade_and_uninstall(self):
        for heading in ("## Install", "## Persistence", "## Upgrading", "## Uninstalling", "## Memory limit"):
            self.assertIn(heading, DOCS)
        for command in ("docker volume create biffo-fleet-data", "docker run -d --name biffo-fleet",
                        "--memory 20g", "--stop-timeout 1260", "docker stop biffo-fleet", "docker rm biffo-fleet",
                        "docker volume rm biffo-fleet-data", "docker image rm biffo-fleet"):
            self.assertIn(command, DOCS)

    def test_no_documented_command_needs_the_docker_socket_or_privileged_mode(self):
        commands = "\n".join(re.findall(r"```sh\n(.*?)```", DOCS, re.S))
        self.assertNotIn("--privileged", commands)
        self.assertNotIn("docker.sock", commands)

    def test_the_security_page_says_agents_share_the_container_with_the_app_key(self):
        text = (REPO / "docs" / "security" / "index.md").read_text()
        self.assertIn("## The container image", text)
        self.assertIn("share the container with the App's private key", " ".join(text.split()))


if __name__ == "__main__":
    unittest.main()
