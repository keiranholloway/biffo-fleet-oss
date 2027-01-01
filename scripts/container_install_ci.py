#!/usr/bin/env python3
"""The documented container install, followed in the built image with GitHub and Claude replaced by fakes:

    python3 scripts/container_install_ci.py IMAGE          (CI job `container`, from the repository root)

The `docker run` commands are read from the "Install" section of docs/operating/container.md and run as
written, on a fresh volume under another name, with the fakes of scripts/container_fakes/ mounted in:
sign Claude in, `setup` to a passing `doctor` (playing the operator, who approves the App through the
published port), `setup` again in a second container (nothing in the volume may change), then the poller,
which is stopped with `docker stop`. It needs no AWS credentials, App key or Claude login.

consumer/test_container.py runs the same route without Docker (a `Docker` whose containers are processes).
"""
from __future__ import annotations

import json
import os
import re
import select
import shlex
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
GUIDE = REPO / "docs" / "operating" / "container.md"
IMAGE_NAME, VOLUME_NAME = "biffo-fleet", "biffo-fleet-data"  # as the guide names them
PORT = 8765
TIMEOUT = 120
FLAGS = {"-i", "-t", "-it", "-d", "--rm"}
VALUED = {"-v", "-p", "-e", "--name", "--network", "--entrypoint", "--restart", "--stop-timeout", "--memory",
          "--memory-swap", "--cap-drop", "--security-opt", "--user"}
# Everything in the volume: mode, content and modification time of each file, and every directory.
SNAPSHOT = """
import hashlib, json, os
found = {}
for root, dirs, files in os.walk(os.environ["HOME"]):
    for name in dirs + files:
        path = os.path.join(root, name)
        st = os.lstat(path)
        entry = [st.st_mode]
        if os.path.islink(path):
            entry.append(os.readlink(path))
        elif os.path.isfile(path):
            with open(path, "rb") as fh:
                entry += [hashlib.sha256(fh.read()).hexdigest(), st.st_mtime_ns]
        found[os.path.relpath(path, os.environ["HOME"])] = entry
print(json.dumps(found))
"""


class Failed(RuntimeError):
    pass


def check(ok: bool, what: str, detail: str = "") -> None:
    if not ok:
        raise Failed(f"{what}\n{detail}")
    print(f"ok   {what}", flush=True)


@dataclass
class Run:
    """One documented `docker run` command."""

    options: list  # (option, value or None), in order
    image: str
    args: list

    def value(self, option: str) -> str | None:
        return next((v for o, v in self.options if o == option), None)

    def has(self, option: str) -> bool:
        return any(o == option for o, _ in self.options)


def docker_lines(text: str) -> list[list[str]]:
    """Every `docker ...` line inside a ```sh fence, as argv."""
    out, fenced = [], False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            fenced = not fenced and stripped in ("```sh", "```bash")
        elif fenced and stripped.startswith("docker "):
            out.append(shlex.split(stripped))
    return out


def parse_run(argv: list[str]) -> Run:
    """`docker run [OPTIONS] IMAGE [ARGS]`; an option not listed above is an error, never guessed at."""
    options, rest = [], argv[2:]
    while rest and rest[0].startswith("-"):
        option = rest.pop(0)
        if option in FLAGS:
            options.append((option, None))
        elif option in VALUED and rest:
            options.append((option, rest.pop(0)))
        else:
            raise Failed(f"unknown docker run option {option!r} in: {shlex.join(argv)}")
    if not rest:
        raise Failed(f"no image in: {shlex.join(argv)}")
    return Run(options, rest[0], rest[1:])


def fleet_commands(text: str) -> list[list[str]]:
    """The `biffo-fleet` argv of every documented command that runs it in a container: `docker run` of the
    image with its own entrypoint (no arguments means the image's `run`), and `docker exec ... biffo-fleet`."""
    out = []
    for argv in docker_lines(text):
        if argv[1] == "run":
            run = parse_run(argv)
            if run.image == IMAGE_NAME and not run.has("--entrypoint"):
                out.append(run.args or ["run"])
        elif argv[1] == "exec" and "biffo-fleet" in argv[3:]:
            out.append(argv[argv.index("biffo-fleet", 3) + 1:])
    return out


def install_steps(text: str) -> tuple[Run, Run, Run]:
    """The guide's Claude sign-in, `setup` and poller commands, which it must give in that order."""
    section = re.search(r"^## Install\n(.*?)(?=^## )", text, re.M | re.S)
    check(bool(section), "the guide has an Install section")
    lines = docker_lines(section.group(1))
    check(["docker", "volume", "create", VOLUME_NAME] in lines, "the guide creates the volume")
    runs = [parse_run(a) for a in lines if a[1] == "run"]
    shapes = [(r.value("--entrypoint"), r.args[:1], r.has("-d")) for r in runs]
    wanted = [("claude", ["auth"], False), (None, ["setup"], False), (None, [], True)]
    check(shapes == wanted, "the guide signs Claude in, runs setup and starts the poller", repr(shapes))
    for run in runs:
        check(run.image == IMAGE_NAME and run.value("-v") == f"{VOLUME_NAME}:/data",
              f"`{run.args[0] if run.args else 'run'}` uses the image and the volume at /data", repr(run))
    return tuple(runs)


class Process:
    """A running command whose output is read as it comes."""

    def __init__(self, argv: list[str], env: dict | None = None, cwd: str | None = None, answers: bool = False):
        self.popen = subprocess.Popen(argv, env=env, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                      stdin=subprocess.PIPE if answers else subprocess.DEVNULL)
        self.output = ""

    def _read(self, timeout: float) -> bool:
        """False at the end of the output."""
        if not select.select([self.popen.stdout], [], [], timeout)[0]:
            return True
        chunk = os.read(self.popen.stdout.fileno(), 65536)
        self.output += chunk.decode(errors="replace")
        return bool(chunk)

    def wait_for(self, text: str, timeout: float = TIMEOUT) -> None:
        deadline = time.monotonic() + timeout
        while text not in self.output:
            if time.monotonic() > deadline or not self._read(1):
                raise Failed(f"no {text!r} in the output:\n{self.output}")

    def say(self, line: str) -> None:
        self.popen.stdin.write(f"{line}\n".encode())
        self.popen.stdin.flush()

    def finish(self, timeout: float = TIMEOUT) -> int:
        deadline = time.monotonic() + timeout
        while self._read(1):
            if time.monotonic() > deadline:
                raise Failed(f"still running after {timeout:.0f}s:\n{self.output}")
        return self.popen.wait(timeout=max(1.0, deadline - time.monotonic()))

    def close(self) -> None:
        if self.popen.poll() is None:
            self.popen.kill()
        self.popen.wait()
        for stream in (self.popen.stdin, self.popen.stdout):
            if stream:
                stream.close()


class Docker:
    """The documented commands run by Docker, on this run's own image tag, volume and container names."""

    def __init__(self, image: str):
        self.image = image
        prefix = f"biffo-fleet-install-{os.getpid()}"
        self.volume, self.setup_name, self.poller_name = f"{prefix}-data", f"{prefix}-setup", f"{prefix}-poller"
        self.processes: list[Process] = []

    def _docker(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=TIMEOUT, check=False)

    def _checked(self, *args: str) -> str:
        r = self._docker(*args)
        if r.returncode != 0:
            raise Failed(f"docker {shlex.join(args)} exited {r.returncode}:\n{r.stdout}{r.stderr}")
        return r.stdout

    def command(self, run: Run, name: str | None = None, fake_gh: bool = False, offline: bool = False) -> list[str]:
        """`run` as documented, with only the names, the host port and the terminal changed, and the fakes added."""
        argv = ["docker", "run"]
        for option, value in run.options:
            if option in ("-t", "-it"):  # CI has no terminal
                argv += ["-i"] if option == "-it" else []
                continue
            if option == "--name":
                continue
            if option == "-v":
                value = value.replace(VOLUME_NAME, self.volume)
            if option == "-p":
                value = f"127.0.0.1::{PORT}"  # any free host port: runners are shared
            argv += [option] if value is None else [option, value]
        fakes = REPO / "scripts" / "container_fakes"
        argv += ["-v", f"{REPO}:/src:ro", "-v", f"{fakes}/claude:/usr/local/bin/claude:ro",
                 "-e", "PYTHONPATH=/src/scripts/container_fakes", "-e", "PYTHONDONTWRITEBYTECODE=1"]
        if fake_gh:
            argv += ["-v", f"{fakes}/gh:/usr/local/bin/gh:ro"]
        if offline:
            argv += ["--network", "none"]
        if name:
            argv += ["--name", name]
        return [*argv, self.image, *run.args]

    def create_volume(self) -> None:
        self._checked("volume", "create", self.volume)

    def sign_in(self, run: Run) -> Process:
        return self._started(Process(self.command(run, offline=True)))

    def setup(self, run: Run) -> Process:
        self._docker("rm", "-f", self.setup_name)
        return self._started(Process(self.command(run, name=self.setup_name, fake_gh=True), answers=True))

    def host_port(self) -> int:
        return int(self._checked("port", self.setup_name, f"{PORT}/tcp").split()[0].rsplit(":", 1)[1])

    def start_poller(self, run: Run) -> Process:
        r = subprocess.run(self.command(run, name=self.poller_name, fake_gh=True, offline=True),
                           capture_output=True, text=True, timeout=TIMEOUT, check=False)
        check(r.returncode == 0, "the poller container starts", r.stdout + r.stderr)
        return self._started(Process(["docker", "logs", "-f", self.poller_name]))

    def stop_poller(self, logs: Process) -> int:
        """`docker stop`; the poller's exit code."""
        self._checked("stop", "-t", "60", self.poller_name)
        logs.finish()
        restarts, code = self._checked("inspect", "-f", "{{.RestartCount}} {{.State.ExitCode}}",
                                       self.poller_name).split()
        check(restarts == "0", "the poller was never restarted", logs.output)
        return int(code)

    def snapshot(self) -> dict:
        return json.loads(self._checked("run", "--rm", "--network", "none", "-v", f"{self.volume}:/data",
                                        "--entrypoint", "python3", self.image, "-c", SNAPSHOT))

    def _started(self, process: Process) -> Process:
        self.processes.append(process)
        return process

    def cleanup(self) -> None:
        self._docker("rm", "-f", self.setup_name, self.poller_name)
        for process in self.processes:
            process.close()
        self._docker("volume", "rm", "-f", self.volume)


def approve_app(port: int) -> None:
    """The operator's browser and GitHub: open the published address, approve, follow the redirect back."""
    address = f"http://127.0.0.1:{port}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(f"{address}/", timeout=30) as resp:
        page = resp.read().decode()
    state = re.search(r'action="https://github\.com/[^"]*[?&]state=([A-Za-z0-9_-]+)"', page)
    check(bool(state), "the published port serves the page that creates the App", page)
    with opener.open(f"{address}/callback?code=fakecode1234&state={state.group(1)}", timeout=30) as resp:
        check(resp.status == 200, "GitHub's redirect reaches setup through the published port")


def follow(host, guide: str) -> None:
    sign_in, setup, poller = install_steps(guide)
    host.create_volume()
    fresh = host.snapshot()
    check(not any(len(entry) > 1 for entry in fresh.values()), "the volume is fresh: it holds no file", repr(fresh))

    login = host.sign_in(sign_in)
    check(login.finish() == 0, "Claude is signed in", login.output)

    first = host.setup(setup)
    first.wait_for("your GitHub login")
    first.say("acme")
    first.wait_for("open http://127.0.0.1:")
    approve_app(host.host_port())
    first.wait_for("Only pick up issues with this label")
    first.say("")
    first.wait_for("Repos to enable")
    first.say("1")
    code = first.finish()
    check(code == 0 and "setup complete" in first.output, "setup completes", first.output)
    check("fake-github: active" in first.output and "fake-github: refused" not in first.output,
          "GitHub was the fake, and was asked for nothing it does not know", first.output)
    check("event source: delivery-log (no AWS" in first.output, "setup uses the no-AWS source", first.output)
    results = re.findall(r"^\[(\w+) *\] ([\w:/.-]+):", first.output, re.M)
    names = {name for _, name in results}
    check({"claude-login", "config", "app-permissions", "delivery-log", "labels:acme/widgets"} <= names
          # setup leaves [repos] fleet empty, which doctor warns about
          and all(status == "OK" or (status, name) == ("WARN", "fleet-repo") for status, name in results),
          "setup ends with doctor passing", first.output)
    check("runtime:acme/widgets: .python-version declares 3, installed 3." in first.output,
          "doctor read the runtime the repo declares on its base branch", first.output)

    before = host.snapshot()
    second = host.setup(setup)  # a new container on the same volume
    second.popen.stdin.close()  # nothing answers: a question would end it with an error
    code = second.finish()
    check(code == 0 and "setup complete" in second.output, "setup runs again in a second container", second.output)
    after = host.snapshot()
    changed = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
    check(not changed, "the second setup changes nothing in the volume or on GitHub", f"changed: {changed}")

    logs = host.start_poller(poller)
    logs.wait_for("fake-github: the delivery log was read")
    code = host.stop_poller(logs)
    check(code == 0 and "signal 15 received" in logs.output and "in-flight work finished" in logs.output,
          "the poller ran in the foreground and stopped cleanly on SIGTERM", f"exit {code}\n{logs.output}")
    check("fake-github: refused" not in logs.output, "the poller asked the fake GitHub for nothing it does not know",
          logs.output)


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: container_install_ci.py IMAGE", file=sys.stderr)
        return 2
    host = Docker(argv[0])
    try:
        follow(host, GUIDE.read_text())
    except Failed as e:
        print(f"FAIL {e}", file=sys.stderr)
        return 1
    finally:
        host.cleanup()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
