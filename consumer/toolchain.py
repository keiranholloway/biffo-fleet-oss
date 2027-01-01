"""The toolchain checks the poller runs at each start (biffo-fleet#1456): for every enabled repo, the declared
runtimes are compared with what the agents run (consumer/runtimes.py) and the configured smoke command is run
(consumer/smoke.py).

A failed smoke command is a Critical fleet fault (ADR-0021's grade for environment faults); a runtime mismatch with
no smoke failure is a Standard one. One open issue per repo and cause; with no `[repos] fleet` the cause is logged.

startup_check() runs from the poller's startup backstop. A repo whose smoke command may not start yet (a usage pause,
no disk headroom, a self-deploy drain) stays owed: the backstop that runs again on resume, or the next start, checks
it.
"""

from __future__ import annotations

import functools
import re
import threading
from collections.abc import Callable, Iterable

from consumer import capability_gap, config, pool, runtimes, self_deploy, smoke

_LIBRARY = "missing shared library "
# What Python (`python -m` leaves the name unquoted) and Node print for a module they cannot find.
_MODULE = re.compile(r"(?:No module named|Cannot find (?:module|package)) '([^']+)'|No module named ([\w.]+)")
# The fixed wording that opens a cause from consumer/smoke.py, as it is or after _stable(), and what follows it.
_WORDING = re.compile(
    r"(?P<what>(?:smoke command|dependency install: `[^`]*`)"
    r" (?:failed \(exit -?(?:\d+|N)\)|timed out after (?:\d+|N)s))(?:(?:: |; )(?P<why>.+))?"
)
_INSTALL = re.compile(r"dependency install: `(\S+ [^\s`]+)[^`]*`")  # its package manager and subcommand
_NOT_INSTALLED = re.compile(r"missing package manager: (`[^`]*`) is not installed")
# A module or command name: its digits are part of the name, not what differs between two runs.
_TOOL = r"[A-Za-z][\w.+-]*: (?:command )?not found"
_NAME = rf"(?:No module named|Cannot find (?:module|package)) '[^']*'|{_TOOL}"
_NUMBER = r"(?<!exit )(?<![\d.])\d+(?:\.\d+)*"

_lock = threading.Lock()
_owed: set[str] | None = None  # None until this process's first check


def _log(msg: str) -> None:
    print(msg, flush=True)


def startup_check(load_repos: Callable[[], Iterable[str]]) -> None:
    """Checks every repo not yet checked since this process started, one at a time, and logs the summary line.
    Does nothing once all are checked, or while another thread is checking."""
    global _owed
    if not _lock.acquire(blocking=False):
        return
    checked = faults = 0
    try:
        if _owed is not None and not _owed:
            return
        try:
            if _owed is None:
                _owed = set(load_repos())
            cfg = config.get()
            installed = functools.cache(runtimes.installed_version)
            for repo in sorted(_owed):
                if self_deploy.restart_requested():  # the restarted poller checks them all
                    break
                try:
                    faults += _check(repo, cfg, installed)
                except pool.AgentDeferred as e:
                    pool.clear_deferred()
                    _log(f"toolchain: {repo}: not checked yet: {e}")
                    continue
                except Exception as e:  # noqa: BLE001 -- one repo's check must not stop the others
                    _log(f"toolchain: {repo}: could not be checked: {e!r}")
                checked += 1
                _owed.discard(repo)
        finally:
            _log(f"toolchain: checked {checked} repo(s), {faults} fault(s)")
    finally:
        _lock.release()


def _check(repo: str, cfg: config.Config, installed: Callable[..., str | None]) -> int:
    """One repo's checks; files what failed and returns the number of faults (0 or 1)."""
    mismatches = []
    try:
        for f in runtimes.compare_repo(runtimes.read_declarations(repo), installed):
            if f.status in (runtimes.MISMATCH, runtimes.NOT_INSTALLED):
                mismatches.append(f.words())
            elif f.status == runtimes.UNCHECKED:
                _log(f"toolchain: {repo}: {f.file} could not be checked: {f.reason}")
    except Exception as e:  # noqa: BLE001 -- the smoke command is still run
        _log(f"toolchain: {repo}: the declared runtimes could not be read: {e!r}")
    command = cfg.smoke_commands.get(repo, "").strip()
    if command:
        try:
            cause = smoke.run(repo, command, cfg.smoke_timeout_seconds)
        except pool.AgentDeferred:
            raise
        except Exception as e:  # noqa: BLE001 -- not a result of the command: logged, never filed as its failure
            _log(f"toolchain: {repo}: the smoke command could not be run: {e!r}")
            cause = None
        if cause is not None:
            _file_smoke_fault(repo, " ".join(cause.split()), mismatches)
            return 1
    if mismatches:
        _file_runtime_fault(repo, "; ".join(mismatches))
        return 1
    return 0


def _stable(cause: str, keep_names: bool = True) -> str:
    """`cause` without what differs between two runs of the same failure (paths, durations, counts, the installed
    patch release), so a later start finds the open issue. Library, module and command names and declared versions
    stay; without `keep_names`, the digits of module and command names go too, as in earlier keys."""
    out = []
    for part in cause.split("; "):
        if " declares " in part:
            part = re.sub(r"(installed is \d+)(\.\d+)?(\.\d+)*", _release, part)
        elif "missing shared library " not in part:
            part = re.sub(r"(?<![\w.])/[^\s:'\"]+", "<path>", part)
            pattern = f"({_NAME})|{_NUMBER}" if keep_names else f"(){_NUMBER}"
            part = re.sub(pattern, lambda m: m[1] or "N", part)
        out.append(part)
    return "; ".join(out)


def _release(m: re.Match) -> str:
    """The installed version as runtimes compares it: Node by major, Python by feature release."""
    return m[1] + (m[2] or "" if "declares python " in m.string else "")


def _wording(cause: str) -> tuple[str, str]:
    """Why the command failed, and the fixed wording of `cause` in brackets ("" when nothing follows the wording)."""
    m = _WORDING.fullmatch(cause)
    return (m["why"], f" ({m['what']})") if m and m["why"] else (cause, "")


def _smoke_key(repo: str, cause: str) -> str:
    """The key of a smoke fault. escalate cuts a long title, so what failed (the missing library, module or tool, or
    the outcome when nothing says why) goes first, then the repo, and the fixed wording last. Any other output may be
    long, so it follows the repo."""
    stable = _NOT_INSTALLED.sub(r"\1 is not installed", _stable(cause))
    m = _WORDING.fullmatch(stable)
    if m:
        short = _INSTALL.sub(r"`\1`", m["what"])
        outcome, timed_out, _ = short.partition(" timed out ")
        if timed_out:  # the outcome is what failed; what else is wrong follows the repo
            return f"{outcome} timed out in {repo}" + (f": {m['why']}" if m["why"] else "")
        if not m["why"]:
            return f"{short} in {repo}"
    why, what = _wording(stable)
    what = _INSTALL.sub(r"`\1`", what)
    first, separator, rest = why.partition("; ")
    if re.search(rf"{_TOOL}$|^`[^`]*` is not installed$", first):
        return f"{first} in {repo}{separator}{rest}{what}"
    return _missing_key(repo, cause, why, what)


def _missing_key(repo: str, cause: str, why: str, what: str) -> str:
    """The key that has a missing module or library ahead of the repo, and any other `why` after it. A module name is
    read from `cause` as printed: _stable() may blank its digits."""
    module = _MODULE.search(cause)
    if module:
        name = re.sub(r"^/.*/verifier-[^/]+/", "", module[1] or module[2])  # a file of the checkout, which moves
        return f"missing module {name} in {repo}{what}"
    parts = why.split("; ")
    libraries = "; ".join(p.replace(_LIBRARY, "missing ") for p in parts if p.startswith(_LIBRARY))
    rest = "; ".join(p for p in parts if not p.startswith(_LIBRARY))
    if libraries:
        return f"{libraries} in {repo}{'; ' + rest if rest else ''}{what}"
    return f"{repo}: {why}{what}"


def _former_keys(repo: str, cause: str) -> tuple[str, ...]:
    """The keys an open gap for `cause` may have been filed under before _smoke_key() read as it does now."""
    stable = _stable(cause, keep_names=False)
    why, what = _wording(stable)
    short = why.replace(_LIBRARY, "missing ")
    second = f"{short} in {repo}{what}" if why.startswith(_LIBRARY) else f"toolchain of {repo}: {short}{what}"
    return f"toolchain of {repo}: {stable}", second, _missing_key(repo, cause, why, what)


def _file_smoke_fault(repo: str, cause: str, mismatches: list[str]) -> None:
    from consumer import escalate  # lazy: it binds the config at import

    cause = "; ".join([cause, *(m for m in mismatches if m not in cause)])
    _log(f"toolchain: {repo}: {cause}")
    escalate.file_fault_gap(
        escalate.Fault(
            escalate.FAULT_HOST_RESOURCE,  # the environment kind whose key keeps its repo and library names
            f"{repo}: {cause}",
            _smoke_key(repo, cause),
            f"The smoke command of {repo} passes where the fleet's agents run",
            keep_paths=True,
            former_keys=_former_keys(repo, cause),
        )
    )


def _file_runtime_fault(repo: str, cause: str) -> None:
    _log(f"toolchain: {repo}: {cause}")
    title = f"FLEET FAULT (Standard): runtime mismatch in {repo}: {_stable(cause)}"[:256]
    body = (
        f"{capability_gap.CAPABILITY_MARKER}\n\nThe fleet's agents do not run the runtime {repo} declares, so they "
        f"cannot test it as its CI does.\n\n```\n{cause}\n```\n\n"
        f"### Done-when\n- [ ] The fleet's agents run the runtime {repo} declares"
    )
    capability_gap.file_capability_gap(title, body, comment_existing=False)
