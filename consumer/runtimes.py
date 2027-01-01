"""The Node and Python versions a repo declares on its base branch, compared with what the fleet's agents run.

Declared in `.nvmrc`, `.python-version` and `engines.node` in `package.json`, all at the repo's root. Node is
compared by major. Python is compared by feature release (3.12 and 3.13 are different runtimes; the leading 3
says nothing), or by the leading number alone when that is all the repo declares.

A repo with a `uv.lock`, at the root or below, does not run on `python3`: its declared Python is compared with the
one `uv` would choose for it, found without downloading an interpreter.

`compare_repo()` is the comparison; it prints and files nothing, so any caller can word the findings.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import quote

from consumer import service_install

MISMATCH, NOT_INSTALLED, UNCHECKED, MATCH = "mismatch", "not-installed", "unchecked", "match"
TOOLS = {"node": "node", "python": "python3"}  # runtime -> the command an agent runs it by
FILES = {".nvmrc": "node", ".python-version": "python", "package.json": "node"}
# Its key among the declarations marks a repo that uses uv: "" when it does, None when that could not be told.
UV_LOCK = "uv.lock"
_NOT_THE_REPOS = {".git", ".venv", "node_modules"}  # a uv.lock in one of these is not the repo's own


@dataclass
class Finding:
    status: str  # MATCH, MISMATCH, NOT_INSTALLED or UNCHECKED
    file: str  # the declaring file
    runtime: str = ""
    declared: str = ""
    installed: str = ""
    reason: str = ""  # why it could not be checked
    uv: bool = False  # compared with the Python uv chooses, not with `python3`

    def have(self) -> str:
        """What the agents have instead, in words."""
        if self.installed:
            return f"installed is {self.installed}"
        if self.uv:
            return "uv has no matching Python installed"
        return f"`{TOOLS[self.runtime]}` is not installed"

    def words(self) -> str:
        """A mismatched or missing runtime, as a fault's cause names it."""
        but = "" if self.installed else "but "
        return f"{self.file} declares {self.runtime} {self.declared}, {but}{self.have()}"


def read_declarations(repo: str) -> dict[str, str | None]:
    """{file name: text} of the FILES on the repo's base branch; None for one that could not be read. An absent file
    is left out. Raises when the base branch itself cannot be read."""
    from consumer import checks, release_cut  # lazy: they read the config at import

    branch = release_cut.integration_branch(repo)
    if not isinstance(branch, str) or not branch:
        raise RuntimeError("the base branch could not be read")
    out = {}
    for name in FILES:
        state, text = checks._read_file(repo, name, branch)
        if state != "absent":
            out[name] = text if state == "ok" else None
    if ".python-version" in out:
        try:
            if _branch_uses_uv(repo, branch):
                out[UV_LOCK] = ""
        except Exception:  # noqa: BLE001 -- not knowing is "could not be checked", never "no uv"
            out[UV_LOCK] = None
    return out


def _is_repos_lock(path: PurePosixPath) -> bool:
    return path.name == UV_LOCK and not _NOT_THE_REPOS.intersection(path.parts)


def _branch_uses_uv(repo: str, branch: str) -> bool:
    """Whether `branch` holds a uv.lock anywhere. Raises when that cannot be told."""
    from consumer import checks

    r = checks._gh(["api", f"repos/{repo}/git/trees/{quote(branch, safe='')}?recursive=1"], repo)
    if r.returncode != 0:
        raise RuntimeError("the file list of the base branch could not be read")
    data = json.loads(r.stdout)
    if any(_is_repos_lock(PurePosixPath(entry["path"])) for entry in data["tree"]):
        return True
    if data.get("truncated"):
        raise RuntimeError("the file list of the base branch is incomplete")
    return False


def checkout_uses_uv(workdir: Path) -> bool:
    """Whether a checkout holds a uv.lock anywhere."""
    for _, dirs, files in os.walk(workdir):
        dirs[:] = [d for d in dirs if d not in _NOT_THE_REPOS]
        if UV_LOCK in files:
            return True
    return False


NO_UNIT = "no unit in "  # starts the reason when nothing is installed, as under another supervisor


def agent_path() -> str | None:
    """The PATH the installed poller unit gives agents, which can differ from this shell's (an nvm Node, say).
    None, meaning this process's PATH, when agent_path_source() finds none."""
    return agent_path_source()[0]


def agent_path_source() -> tuple[str | None, str]:
    """(the PATH of the installed poller unit, whatever its name; the unit or drop-in file that sets it) or
    (None, why there is none)."""
    unit_dir = service_install.default_unit_dir()
    units = service_install.poller_units(unit_dir)
    if not units:
        return None, f"{NO_UNIT}{unit_dir} runs the poller"
    if len(units) > 1:
        return None, f"several units in {unit_dir} run the poller: {', '.join(u.name for u in units)}"
    try:
        path, source = service_install.unit_environment(units[0]).get("PATH", ("", units[0]))
    except OSError as e:
        return None, f"{units[0]} could not be read: {e}"
    if not path:
        return None, f"{units[0]} sets no PATH"
    return path.replace("%h", str(Path.home())), str(source)


def installed_version(tool: str, request: str = "") -> str | None:
    """`<tool> --version` as the fleet's agents would run it; None when it is not installed. For `uv`, the version
    of the Python it would choose for `request`, or None when it has none; raises when uv cannot answer."""
    path = agent_path()
    found = shutil.which(tool, path=path)
    if tool == "uv":
        if not found:
            raise RuntimeError("`uv` is not installed")
        found = _uv_python(found, request, path)
    if not found:
        return None
    env = _env_with(path)  # a shim calls other programs by name
    r = subprocess.run([found, "--version"], capture_output=True, text=True, timeout=20, check=False, env=env)
    if r.returncode != 0:
        raise RuntimeError(f"`{found if tool == 'uv' else tool} --version` exited {r.returncode}")
    return (r.stdout or r.stderr).strip()


def _env_with(path: str | None) -> dict[str, str]:
    """This process's environment, with PATH replaced by `path` when there is one."""
    env = dict(os.environ)
    if path:
        env["PATH"] = path
    return env


def _uv_python(uv: str, request: str, path: str | None) -> str | None:
    """The interpreter uv would run for a repo that pins `request`; None when it has none installed. `UV_PYTHON`
    overrides the pin, as it does for `uv run`. Run from `/`, so that no project of the fleet's own is read."""
    env = _env_with(path)
    args = [uv, "python", "find", "--no-project", "--system", "--no-python-downloads", env.get("UV_PYTHON") or request]
    r = subprocess.run(args, capture_output=True, text=True, timeout=60, check=False, env=env, cwd="/")
    if r.returncode == 0 and r.stdout.strip():
        return r.stdout.strip()
    if "No interpreter found" in r.stderr:
        return None
    said = r.stderr.strip().splitlines()
    raise RuntimeError(f"`uv python find` exited {r.returncode}: {said[-1] if said else 'no output'}")


# ------------------------------------------------------------------ declared versions
# A version is (major, minor, patch); a span is [low, high). Both parsers raise ValueError for what they cannot read.

_ANY = ((0, 0, 0), (10**9, 0, 0))
_PARTIAL = re.compile(r"v?(\d+|[xX*])(?:\.(\d+|[xX*]))?(?:\.(\d+|[xX*]))?(?:[-+][0-9A-Za-z.+-]*)?")


def _partial(text: str) -> tuple[int, ...]:
    """The numbers given, up to the first wildcard: "20.x" -> (20,), "*" -> ()."""
    m = _PARTIAL.fullmatch(text)
    if not m:
        raise ValueError(f"not a version: {text!r}")
    out: list[int] = []
    for part in m.groups():
        if part is None or not part.isdigit():
            break
        out.append(int(part))
    return tuple(out)


def _low(v: tuple[int, ...]) -> tuple:
    return (*v, 0, 0, 0)[:3]


def _past(v: tuple[int, ...]) -> tuple:
    """The first version after every one that `v` names."""
    return _low((*v[:-1], v[-1] + 1)) if v else _ANY[1]


def _comparator(op: str, v: tuple[int, ...]) -> tuple[tuple, tuple]:
    if not v:
        if op in ("<", ">"):
            raise ValueError(f"not a range: {op}*")
        return _ANY
    if op == ">=":
        return _low(v), _ANY[1]
    if op == ">":
        return _past(v), _ANY[1]
    if op == "<":
        return _ANY[0], _low(v)
    if op == "<=":
        return _ANY[0], _past(v)
    if op in ("~", "~>"):
        return _low(v), _past(v[:2])
    if op == "^":
        keep = next((i + 1 for i, n in enumerate(v) if n), len(v))  # up to the first non-zero part
        return _low(v), _past(v[:keep])
    return _low(v), _past(v)


def range_spans(text: str) -> list[tuple[tuple, tuple]]:
    """The spans of an npm `engines` range, one per `||` alternative."""
    spans = []
    for alternative in text.split("||"):
        hyphen = re.fullmatch(r"\s*(\S+)\s+-\s+(\S+)\s*", alternative)
        if hyphen:
            first, last = _partial(hyphen[1]), _partial(hyphen[2])
            spans.append((_low(first), _past(last)))
            continue
        low, high = _ANY
        for term in re.sub(r"(>=|<=|~>|[<>=~^])\s+", r"\1", alternative).split():
            m = re.fullmatch(r"(>=|<=|~>|[<>=~^])?(.+)", term)
            lo, hi = _comparator(m[1] or "", _partial(m[2]))
            low, high = max(low, lo), min(high, hi)
        spans.append((low, high))
    return spans


def _lines(text: str) -> list[str]:
    return [line for line in (raw.split("#", 1)[0].strip() for raw in text.splitlines()) if line]


def _pins(file: str, text: str) -> list[tuple[int, ...]]:
    """The versions a `.nvmrc` or `.python-version` pins (pyenv allows several, any of which will do)."""
    words = [w for line in _lines(text) for w in line.split()]
    if file == ".nvmrc" and len(words) > 1:
        raise ValueError("more than one version")
    pins = [_partial(re.sub(r"^(cpython|python)[-@]?", "", w) if file == ".python-version" else w) for w in words]
    if not pins or not all(pins):
        raise ValueError("no version number")
    return pins


def _declared(file: str, text: str) -> tuple[str, Callable[[tuple], bool]] | None:
    """(the declaration as written, whether an installed version satisfies it), or None when nothing is declared."""
    if file == "package.json":
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError("not a JSON object")
        engines = data.get("engines", {})
        if not isinstance(engines, dict):
            raise ValueError("`engines` is not an object")
        if "node" not in engines:
            return None
        wanted = engines["node"]
        if not isinstance(wanted, str):
            raise ValueError("`engines.node` is not a string")
        spans = range_spans(wanted)
        # Judged by major: outside the range only when no release of the installed major is inside it.
        return wanted, lambda v: any(max(lo, (v[0], 0, 0)) < min(hi, (v[0] + 1, 0, 0)) for lo, hi in spans)
    pins = _pins(file, text)
    depth = 2 if file == ".python-version" else 1
    return " ".join(_lines(text)), lambda v: any(v[: min(depth, len(p))] == p[:depth] for p in pins)


def compare(
    file: str, text: str | None, installed: Callable[..., str | None], uv: bool | None = False
) -> Finding | None:
    """One declaring file's text against the installed runtime; None when it declares nothing. `text` None means
    it could not be read. `installed` is as installed_version(). `uv` says whether the repo uses uv, None when that
    could not be told; it matters to Python only."""
    runtime = FILES[file]
    if text is None:
        return Finding(UNCHECKED, file, runtime, reason="the file could not be read")
    try:
        declared = _declared(file, text)
    except (ValueError, RecursionError) as e:
        return Finding(UNCHECKED, file, runtime, reason=f"the file could not be parsed: {e}")
    if declared is None:
        return None
    wanted, satisfied = declared
    if runtime == "python" and uv is None:
        return Finding(UNCHECKED, file, runtime, wanted, reason="whether the repo uses uv could not be told")
    uv = runtime == "python" and bool(uv)
    tool = "uv" if uv else TOOLS[runtime]
    try:
        # uv reads the first version of `.python-version` and no other
        out = installed(tool, _lines(text)[0]) if uv else installed(tool)
    except Exception as e:  # noqa: BLE001 -- a probe that fails is "could not be checked", never a match
        return Finding(UNCHECKED, file, runtime, wanted, reason=f"`{tool}` could not be run: {e}", uv=uv)
    if out is None:
        return Finding(MISMATCH if uv else NOT_INSTALLED, file, runtime, wanted, uv=uv)
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", out)
    if not m:
        reason = f"`{tool}` gave no version: {out!r}"
        return Finding(UNCHECKED, file, runtime, wanted, reason=reason, uv=uv)
    status = MATCH if satisfied(tuple(map(int, m.groups()))) else MISMATCH
    return Finding(status, file, runtime, wanted, m[0], uv=uv)


def compare_repo(files: dict[str, str | None], installed: Callable[..., str | None]) -> list[Finding]:
    """A Finding for each declaration in `files` (as read_declarations() returns them)."""
    uv = False
    if UV_LOCK in files:
        uv = None if files[UV_LOCK] is None else True
    found = (compare(name, files[name], installed, uv) for name in FILES if name in files)
    return [f for f in found if f is not None]
