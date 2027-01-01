"""A repo's smoke command (`[smoke.commands]`): a fresh checkout of its base branch, its dependencies installed, and
the command run in the environment agents get, so a toolchain the agents cannot use is found before they are.

`run()` returns None when the command passed, else a one-line cause. It prints and files nothing of its own, so any
caller can word the result. A pass drops the repo's "could not run tests" reports (consumer/could_not_run.py).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

from consumer import could_not_run, runtimes, tmp_hygiene

_LOADER_ERROR = re.compile(r"([\w.+-]+\.so(?:\.\d+)*): cannot open shared object file")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# What a package manager or Node prints after the failure itself, so that the line picked is the failure.
_NPM = r"npm (?:ERR!|error)"
# npm's usage text (with the command's one-line description above it) and advice: the rest of npm's lines there.
_NPM_ADVICE = re.compile(
    rf"^(?:{_NPM} .+\n(?:{_NPM} *\n)+(?={_NPM} Usage:))?"
    rf"{_NPM} (?:Usage:|To correct this|To see a list of scripts|Fix the upstream dependency conflict"
    rf"|For a full report see|404 Note that you can also|enoent This is related to).*(?:\n{_NPM}.*)*",
    re.MULTILINE,
)
# The properties Node prints after a stack: `at ... {` to the closing brace.
_NODE_PROPERTIES = re.compile(rf"^(?:{_NPM})?\s+at .*\{{\n(?:.*\n)*?(?:{_NPM} )?\}}$", re.MULTILINE)
# What Node prints after "Cannot find module", ahead of the stack: the files that asked for it.
_NODE_REQUIRE_STACK = re.compile(rf"^(?:{_NPM} )?Require stack:(?:\n(?:{_NPM} )?- .*)*", re.MULTILINE)
_NPM_PREFIX = re.compile(rf"{_NPM}(?: |$)")
_NPM_FIELDS = re.compile(  # only on npm's own lines: its log pointer and its report of the script that failed
    r"404$|A complete log| */\S+\.(?:log|txt)$|Lifecycle script |code \d+$|path /|workspace \S+@|location /|signal SIG"
    r"|command (?:failed|sh )|Error: command failed| *(?:in workspace|at location): "
)
_NOISE = re.compile(
    r"[\W_]*$"  # separators
    r"|\s*at .*(?::\d+|<anonymous>|\(native)\)?(?: \{)?$|Node\.js v\d"  # a Node stack and version
    r"|\s*(?:ELIFECYCLE |ERR_PNPM_RECURSIVE_RUN_FIRST_FAIL |WARN )|Exit status \d+$|/.*:$"  # pnpm
    r"|info Visit https://yarnpkg\.com/|error Command failed with exit code"  # yarn
)
_LINE_MAX = 200
_CLONE_TIMEOUT = 300


def _checkout(repo: str, workdir: Path) -> None:
    """Clones `repo`'s base branch into `workdir`. The write token is used for this clone only."""
    from consumer import dispatch, release_cut  # lazy: they read the config at import
    from consumer.credentials import env_for

    branch = release_cut.integration_branch(repo)
    if not isinstance(branch, str) or not branch:
        raise RuntimeError("the base branch could not be read")
    clone = dispatch.run_bounded(
        ["gh", "repo", "clone", repo, str(workdir), "--", "--branch", branch], env=env_for(repo), timeout=_CLONE_TIMEOUT
    )
    if clone.returncode != 0:
        raise RuntimeError(f"clone of {branch} failed: {_last_line(clone.stderr)}")


def _agent_env(repo: str) -> dict:
    """agent_env_for(), with the PATH the installed poller unit gives agents when it sets one."""
    from consumer import credentials

    env = credentials.agent_env_for(repo)
    path = runtimes.agent_path()
    if path:
        env["PATH"] = os.pathsep.join([str(credentials.AGENT_GH_DIR), path])
    return env


def _is_noise(line: str) -> bool:
    npm = _NPM_PREFIX.match(line)
    if not npm:
        return bool(_NOISE.match(line))
    said = line[npm.end() :]
    return bool(_NOISE.match(said) or _NPM_FIELDS.match(said))


def _last_line(output: str) -> str:
    """The last line of `output` that says what failed."""
    text = _ANSI.sub("", output or "").replace("\r\n", "\n")
    failure = _NODE_REQUIRE_STACK.sub("", _NODE_PROPERTIES.sub("", _NPM_ADVICE.sub("", text)))
    lines = [line.strip() for line in reversed(failure.splitlines())]
    found = next((line for line in lines if not _is_noise(line)), None)
    if found is None:  # nothing but trailer: its last line, short of the log pointer, says more than nothing
        said = (line.strip() for line in reversed(text.splitlines()) if "A complete log" not in line)
        found = next((line for line in said if re.search(r"\w", line)), "no output")
    return found[:_LINE_MAX]


def _mismatches(workdir: Path, uv: bool) -> list[str]:
    """What the checkout declares that the agents do not run, in words."""
    files: dict[str, str | None] = {}
    for name in runtimes.FILES:
        path = workdir / name
        if path.is_symlink() or path.exists():
            try:
                inside = path.resolve().is_relative_to(workdir.resolve())  # never follow a link out of the checkout
                files[name] = path.read_text() if inside else None
            except (OSError, UnicodeError):
                files[name] = None
    if uv:
        files[runtimes.UV_LOCK] = ""
    found = runtimes.compare_repo(files, runtimes.installed_version)
    return [f.words() for f in found if f.status in (runtimes.MISMATCH, runtimes.NOT_INSTALLED)]


def _cause(what: str, output: str, workdir: Path, uv: bool, otherwise: str = "") -> str:
    """`what` failed, then why: the missing library and the runtime mismatch, else `otherwise`."""
    why = [f"missing shared library {lib}" for lib in dict.fromkeys(_LOADER_ERROR.findall(output))]
    why += _mismatches(workdir, uv)
    detail = "; ".join(why) or otherwise
    return f"{what}: {detail}" if detail else what


def _smoke(repo: str, command: str, timeout: int, workdir: Path) -> str | None:
    from consumer import dispatch

    env = _agent_env(repo)
    uv = runtimes.checkout_uses_uv(workdir)  # before anything runs: `uv run` writes a uv.lock of its own
    install = dispatch.detect_install_command(workdir)
    if install and not shutil.which(install[0], path=env.get("PATH")):
        # Checked here: install_dependencies() would file the fault and defer, as for an item.
        return f"missing package manager: `{install[0]}` is not installed"
    output: list[str] = []
    status = dispatch.install_dependencies(workdir, env, repo_full_name=repo, output=output)
    if install and not status.endswith(" succeeded"):
        said = "".join(output)
        why = _last_line(said) if said else ""
        return _cause(f"dependency install: {status.split(' -- ')[0]}", said, workdir, uv, why)
    try:
        with tmp_hygiene.agent_tmp_env(env) as command_env:
            # To a file, read leniently: output that is not UTF-8 must not turn a result into an error.
            log = Path(command_env["TMPDIR"]) / "smoke.log"
            result = dispatch.run_bounded(
                ["sh", "-c", 'exec >"$0" 2>&1\n' + command, str(log)], cwd=workdir, env=command_env, timeout=timeout
            )
            said = log.read_text(errors="replace") if result.returncode != 0 else ""
    except subprocess.TimeoutExpired:
        return f"smoke command timed out after {timeout}s"
    if result.returncode == 0:
        return None
    return _cause(f"smoke command failed (exit {result.returncode})", said, workdir, uv, _last_line(said))


def run(repo: str, command: str, timeout: int) -> str | None:
    """Runs `command` against a fresh checkout of `repo`, which is always removed. None when it passed."""
    workdir = tmp_hygiene.make_fleet_dir("verifier-")
    try:
        _checkout(repo, workdir)
        cause = _smoke(repo, command, timeout, workdir)
        if cause is None:
            could_not_run.forget(repo)
        return cause
    finally:
        tmp_hygiene.remove_dir(workdir)
