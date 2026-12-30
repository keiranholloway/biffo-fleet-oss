"""Fleet temp-dir hygiene: one creation helper, a startup reaper, and a headroom guard.

- make_fleet_dir()/fleet_dir()/agent_output(): every agent workdir/output path is created
  here; fleet_dir()/agent_output() are context managers that remove it in a `finally`
  (success, exception, timeout, kill). make_fleet_dir() dirs are also removed at interpreter
  exit as a backstop (e.g. a self-deploy drain).
- reap_stale(): on poller start, removes fleet-prefixed work-root entries older than 24h that no
  live process holds (cwd, open fds, or named on a command line).
- headroom_ok(): work-root space/inode usage above 85% defers dispatch; each deferral logs what filled it.
- reap_literal_tmp(): the enforcing backstop for agents (or the poller's own tools) that write literal /tmp
  paths, which TMPDIR cannot catch. It removes ONLY entries in the system temp dir that a ledger records as
  created/first seen under a fleet process (the poller or a descendant), that nothing has touched for an hour
  and no live process holds. Entries it cannot attribute are never removed; each removal is logged by path
  and size. Runs at startup and at most hourly at dispatch.
- work_root(): ~/.cache/biffo-fleet/work, same filesystem as the caches, so installs hardlink.
- agent_tmp_env()/agent_run_env(): every agent subprocess runs with TMPDIR/TMP/TEMP inside a per-run
  fleet_dir() (deleted with the agent, however it ends) and its tool caches under ~/.cache/biffo-fleet/,
  bounded by trim_caches() at startup and daily.
"""
from __future__ import annotations

import atexit
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from consumer import config

FLEET_PREFIXES = (
    "implementer-", "prosecutor-", "builder-", "rebaser-", "closer-",
    "verifier-", "implementer-output-", "agent-tmp-", "core-template-",
)
REAP_MIN_AGE_SECONDS = 24 * 3600
RECLAIM_MIN_AGE_SECONDS = 3600  # reap age used when headroom is already short
HEADROOM_THRESHOLD_PERCENT = 85.0
HEADROOM_ISSUE_REPO = config.get().fleet_repo  # [repos] fleet

_live: set[str] = set()
_live_lock = threading.Lock()


def log(msg: str) -> None:
    print(msg, flush=True)


def work_root() -> Path:
    """The dir all fleet working dirs live under: `work` inside CACHE_ROOT, so it is on the same filesystem
    as the shared caches (pnpm/uv can then hardlink from their stores instead of copying). Created on demand."""
    root = WORK_ROOT if WORK_ROOT is not None else Path(CACHE_ROOT) / "work"
    root.mkdir(parents=True, exist_ok=True)
    return root


def make_fleet_dir(prefix: str) -> Path:
    path = Path(tempfile.mkdtemp(prefix=prefix, dir=work_root()))
    with _live_lock:
        _live.add(str(path))
    return path


def remove_dir(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)
    with _live_lock:
        _live.discard(str(path))


def _atexit_cleanup() -> None:
    with _live_lock:
        paths = list(_live)
        _live.clear()
    for p in paths:
        shutil.rmtree(p, ignore_errors=True)


atexit.register(_atexit_cleanup)


@contextmanager
def fleet_dir(prefix: str):
    """A fresh fleet-prefixed dir, always removed on exit."""
    path = make_fleet_dir(prefix)
    try:
        yield path
    finally:
        remove_dir(path)


@contextmanager
def agent_output(prefix: str):
    """Yields <tmp>/<prefix>-output-XXXX/<prefix>-output.json; the dir is always removed."""
    directory = make_fleet_dir(f"{prefix}-output-")
    try:
        yield directory / f"{prefix}-output.json"
    finally:
        remove_dir(directory)


# ---- per-agent TMPDIR and shared, bounded caches --------------------------------------

CACHE_ROOT = config.get().cache_dir  # [paths] cache_dir
WORK_ROOT = config.get().work_dir  # [paths] work_dir; None means <cache_dir>/work
# env var -> (cache subdirectory, size cap in bytes)
CACHE_VARS = {
    "NODE_COMPILE_CACHE": ("node-compile-cache", 1 * 1024**3),
    "npm_config_store_dir": ("pnpm-store", 4 * 1024**3),
    "UV_CACHE_DIR": ("uv", 2 * 1024**3),
    "PIP_CACHE_DIR": ("pip", 1 * 1024**3),
    "TF_PLUGIN_CACHE_DIR": ("terraform-plugins", 2 * 1024**3),
}
CACHE_MAX_AGE_SECONDS = 14 * 24 * 3600
CACHE_TRIM_INTERVAL_SECONDS = 24 * 3600
_last_cache_trim = 0.0


def _under_tmp(value: str) -> bool:
    tmp = os.path.realpath(tempfile.gettempdir())
    real = os.path.realpath(value)
    return real == tmp or real.startswith(tmp + os.sep)


def cache_env(env: dict, cache_root: Path | None = None) -> dict:
    """Points tool caches at the shared dirs under cache_root (mutates env). A cache the environment
    already places outside /tmp is left alone."""
    root = Path(cache_root or CACHE_ROOT)
    for var, (sub, _cap) in CACHE_VARS.items():
        current = env.get(var)
        if current and not _under_tmp(current):
            continue
        path = root / sub
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError:
            continue
        env[var] = str(path)
    return env


_NPX_FAULT = re.compile(r"\b(ENOTEMPTY|EEXIST)\b")


def is_npx_rename_fault(output: str) -> bool:
    """True when npm failed renaming inside its `_npx` directory (ENOTEMPTY/EEXIST): two installs racing in one
    npx directory. An infrastructure fault, retried once; never a decision."""
    return "_npx" in output and bool(_NPX_FAULT.search(output))


def isolate_npx_cache(env: dict, base: Path) -> dict:
    """Gives this run its own npm cache directory (so its `_npx` installs never share a directory with another
    run's) whose `_cacache`, the download cache, is the shared one: packages are not fetched again. Mutates env."""
    shared = Path(env.get("npm_config_cache") or Path(env.get("HOME") or os.path.expanduser("~")) / ".npm")
    own = base / "npm"
    try:
        own.mkdir()
        if (shared / "_cacache").is_dir():  # never create the shared cache here: only share one that exists
            (own / "_cacache").symlink_to(shared / "_cacache", target_is_directory=True)
    except OSError:
        return env
    env["npm_config_cache"] = str(own)
    return env


# pytest-xdist's `-n auto` starts one worker per core: 12 workers plus the controller at ~330 MB each on the fleet
# host, past an agent scope's 4G MemoryMax (dispatch.AGENT_MEMORY_MAX). A subject repo documents its test lane as
# `pytest -n auto`, so a closer following it was OOM-killed every time (biffo-fleet#1333). xdist reads this
# variable for `-n auto`; 4 workers stay near 1.3 GB, leaving the agent itself room under the cap.
XDIST_AUTO_WORKERS_VAR = "PYTEST_XDIST_AUTO_NUM_WORKERS"
XDIST_AUTO_WORKERS = 4  # = bin/tmp_guard.py XDIST_MAX_WORKERS, which refuses an explicit -n past it (#1335)


def _cap_workers(env: dict, var: str, cap: int) -> None:
    try:
        current = int(env.get(var) or 0)
    except ValueError:
        current = 0
    if not 0 < current <= cap:
        env[var] = str(cap)


def cap_xdist_workers(env: dict) -> dict:
    """Caps `pytest -n auto` at XDIST_AUTO_WORKERS (mutates env). A lower number already set is kept."""
    _cap_workers(env, XDIST_AUTO_WORKERS_VAR, XDIST_AUTO_WORKERS)
    return env


# Vitest starts about one worker per core too, and eight trees tested at once OOM-killed an implementer (#1375).
# Vitest 4 reads VITEST_MAX_WORKERS; vitest 3 reads VITEST_MAX_THREADS / VITEST_MAX_FORKS. All three REPLACE the
# repo config's maxWorkers, so the cap is the lowest one a subject repo configures (2): higher would raise it.
NODE_TEST_WORKER_VARS = ("VITEST_MAX_WORKERS", "VITEST_MAX_THREADS", "VITEST_MAX_FORKS")
NODE_TEST_WORKERS = 2


def cap_node_test_workers(env: dict) -> dict:
    """Caps vitest's workers at NODE_TEST_WORKERS (mutates env). A lower number already set is kept."""
    for var in NODE_TEST_WORKER_VARS:
        _cap_workers(env, var, NODE_TEST_WORKERS)
    return env


@contextmanager
def agent_tmp_env(env: dict | None = None, cache_root: Path | None = None):
    """Yields env (a copy) for one agent run: TMPDIR/TMP/TEMP inside a fresh fleet_dir() that is removed
    when the run ends (success, failure, timeout, kill), plus the shared bounded caches and the xdist
    and vitest worker caps."""
    out = dict(os.environ if env is None else env)
    with fleet_dir("agent-tmp-") as base:
        tmp = base / "tmp"
        tmp.mkdir()
        # CLAUDE_CODE_TMPDIR: Claude Code's own scratch dir (its task output and tool temp files) defaults to /tmp
        # and ignores TMPDIR, so the agent's own session wrote to shared /tmp however its subprocesses were set.
        # PYTEST_DEBUG_TEMPROOT: pytest's basetemp root, pinned so a tool that resets TMPDIR still avoids /tmp.
        for var in ("TMPDIR", "TMP", "TEMP", "CLAUDE_CODE_TMPDIR", "PYTEST_DEBUG_TEMPROOT"):
            out[var] = str(tmp)
        cache_env(out, cache_root)
        isolate_npx_cache(out, base)
        cap_xdist_workers(out)
        cap_node_test_workers(out)
        yield out


def _tree_files(path: Path):
    for root, _dirs, files in os.walk(path):
        for name in files:
            p = os.path.join(root, name)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            yield p, st.st_size, max(st.st_atime, st.st_mtime)


def trim_cache(path: Path, max_bytes: int, max_age: float = CACHE_MAX_AGE_SECONDS,
               now: float | None = None) -> int:
    """Deletes files unused for max_age, then the least recently used until path is within max_bytes.
    Returns bytes freed."""
    now = time.time() if now is None else now
    files = sorted(_tree_files(path), key=lambda f: f[2])
    total = sum(f[1] for f in files)
    freed = 0
    for p, size, used in files:
        if total <= max_bytes and now - used < max_age:
            break
        try:
            os.unlink(p)
        except OSError:
            continue
        total -= size
        freed += size
    return freed


def trim_caches(cache_root: Path | None = None, now: float | None = None) -> int:
    root = Path(cache_root or CACHE_ROOT)
    freed = 0
    for sub, cap in CACHE_VARS.values():
        d = root / sub
        if d.is_dir():
            freed += trim_cache(d, cap, now=now)
    log(f"cache-trim: freed {freed / 1_000_000:.1f} MB under {root}")
    return freed


def trim_caches_daily(now: float | None = None) -> None:
    """trim_caches() at most once per CACHE_TRIM_INTERVAL_SECONDS per process. Never raises."""
    global _last_cache_trim
    t = time.time() if now is None else now
    if t - _last_cache_trim < CACHE_TRIM_INTERVAL_SECONDS:
        return
    _last_cache_trim = t
    try:
        trim_caches(now=now)
    except Exception as e:  # noqa: BLE001
        log(f"cache-trim: failed: {e}")


# ---- headroom guard -------------------------------------------------------------------

def usage_percent(path: str | os.PathLike = None) -> tuple[float, float]:
    """(space%, inode%) used on the filesystem holding path (default: the fleet work root)."""
    st = os.statvfs(path or work_root())
    space = 100.0 * (1 - st.f_bavail / st.f_blocks) if st.f_blocks else 0.0
    inodes = 100.0 * (1 - st.f_favail / st.f_files) if st.f_files else 0.0
    return space, inodes


def headroom_ok(path: str | os.PathLike = None, threshold: float = HEADROOM_THRESHOLD_PERCENT) -> tuple[bool, str]:
    """(ok, detail). Not ok when work-root space or inodes are above the threshold."""
    space, inodes = usage_percent(path)
    detail = f"{path or work_root()} space {space:.0f}%, inodes {inodes:.0f}% (threshold {threshold:.0f}%)"
    return (space <= threshold and inodes <= threshold), detail


def largest_entries(path: str | os.PathLike = None, n: int = 5) -> list[tuple[str, int]]:
    """The n largest non-fleet entries (name, bytes) directly under path (default the work root)."""
    root = Path(path or work_root())
    sizes = []
    try:
        for entry in root.iterdir():
            if not entry.name.startswith(FLEET_PREFIXES):
                sizes.append((entry.name, _size_bytes(entry)))
    except OSError:
        pass
    return sorted(sizes, key=lambda e: -e[1])[:n]


def file_headroom_issue(detail: str) -> None:
    """One deduplicated fleet fault issue, through the shared fault path. Never raises."""
    from consumer.escalate import file_fault_gap, host_resource_fault  # noqa: PLC0415

    file_fault_gap(host_resource_fault(detail))


def guard_dispatch(path: str | os.PathLike = None) -> bool:
    """True if an agent may start. False (after logging + filing the issue) if /tmp is too full."""
    trim_caches_daily()
    try:
        record_fleet_tmp()
    except Exception as e:  # noqa: BLE001
        log(f"tmp-reap-literal: record failed: {e}")
    reap_literal_tmp_hourly()
    ok, detail = headroom_ok(path)
    if ok:
        return True
    # Self-heal first: reap stale fleet dirs (older than an hour, held by no live process), then re-check.
    reap_stale(path, min_age=RECLAIM_MIN_AGE_SECONDS)
    ok, detail = headroom_ok(path)
    if ok:
        return True
    log(f"tmp-headroom: deferring dispatch, {detail}")
    try:
        big = ", ".join(f"{name} {size / 1_000_000:.0f} MB" for name, size in largest_entries(path))
        log(f"tmp-headroom: largest non-fleet entries: {big or 'none'}")
    except Exception as e:  # noqa: BLE001
        log(f"tmp-headroom: could not measure entries: {e}")
    file_headroom_issue(detail)
    return False


# ---- literal /tmp backstop ------------------------------------------------------------

LITERAL_TMP_MIN_AGE_SECONDS = 3600
LITERAL_TMP_INTERVAL_SECONDS = 3600
_last_literal_reap = 0.0


def _newest_mtime(path: Path) -> float:
    """Newest mtime anywhere under path (a dir's own mtime only moves when its direct children change)."""
    newest = 0.0
    try:
        newest = path.lstat().st_mtime
        if path.is_dir() and not path.is_symlink():
            for root, dirs, files in os.walk(path):
                for name in dirs + files:
                    try:
                        newest = max(newest, os.lstat(os.path.join(root, name)).st_mtime)
                    except OSError:
                        pass
    except OSError:
        pass
    return newest


def _ledger_path() -> Path:
    return Path(CACHE_ROOT) / "literal-tmp-ledger.json"


def _load_ledger() -> dict:
    try:
        data = json.loads(_ledger_path().read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_ledger(ledger: dict) -> None:
    path = _ledger_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(ledger))
        os.replace(tmp, path)
    except OSError:
        pass


def fleet_process_paths(proc_root: str = "/proc", root_pid: int | None = None) -> set[str]:
    """Paths (cwd, open fds, command-line args) referenced by this process and its descendants: the poller's
    own subprocesses and every agent run it started."""
    root_pid = os.getpid() if root_pid is None else root_pid
    children: dict[int, list[int]] = {}
    try:
        pids = [int(p) for p in os.listdir(proc_root) if p.isdigit()]
    except OSError:
        return set()
    for pid in pids:
        try:
            with open(os.path.join(proc_root, str(pid), "stat")) as f:
                ppid = int(f.read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        children.setdefault(ppid, []).append(pid)
    family, stack = {root_pid}, [root_pid]
    while stack:
        for c in children.get(stack.pop(), []):
            if c not in family:
                family.add(c)
                stack.append(c)
    paths: set[str] = set()
    for pid in family:
        base = os.path.join(proc_root, str(pid))
        try:
            paths.add(os.readlink(os.path.join(base, "cwd")))
        except OSError:
            pass
        try:
            for fd in os.listdir(os.path.join(base, "fd")):
                try:
                    paths.add(os.readlink(os.path.join(base, "fd", fd)))
                except OSError:
                    pass
        except OSError:
            pass
        try:
            with open(os.path.join(base, "cmdline"), "rb") as f:
                for arg in f.read().split(b"\0"):
                    if arg:
                        paths.add(arg.decode(errors="replace"))
        except OSError:
            pass
    return paths


def record_fleet_tmp(tmp_dir: str | os.PathLike | None = None, fleet_paths: set[str] | None = None,
                     now: float | None = None) -> int:
    """Records, in the ledger, each entry directly under tmp_dir that a fleet process (the poller or a
    descendant) currently references. Entries already recorded keep their first-seen time. Returns the number
    of newly recorded entries."""
    root = Path(tmp_dir or tempfile.gettempdir())
    now = time.time() if now is None else now
    if fleet_paths is None:
        fleet_paths = fleet_process_paths()
    prefix = str(root).rstrip("/") + "/"
    names = set()
    for p in fleet_paths:
        if p.startswith(prefix):
            first = p[len(prefix):].split("/", 1)[0]
            if first:
                names.add(first)
    ledger = _load_ledger()
    new = 0
    for name in names:
        entry = root / name
        try:
            st = entry.lstat()
        except OSError:
            continue
        key = str(entry)
        rec = ledger.get(key)
        if rec and rec.get("ino") == st.st_ino and rec.get("dev") == st.st_dev:
            continue
        ledger[key] = {"ino": st.st_ino, "dev": st.st_dev, "first_seen": now}
        new += 1
    if new:
        _save_ledger(ledger)
    return new


def reap_literal_tmp(tmp_dir: str | os.PathLike | None = None, now: float | None = None,
                     min_age: float = LITERAL_TMP_MIN_AGE_SECONDS, held: set[str] | None = None,
                     uid: int | None = None, fleet_paths: set[str] | None = None) -> tuple[int, int]:
    """Removes this user's regular files/dirs/symlinks directly under the system temp dir that the ledger
    attributes to a fleet process, that nothing in them has modified for min_age and that no live process
    holds. Anything not recorded as fleet-created is left alone, as are sockets, other users' entries and
    anything containing the work or cache root. Each removal is logged by path and size.
    Returns (entries, bytes freed)."""
    root = Path(tmp_dir or tempfile.gettempdir())
    record_fleet_tmp(root, fleet_paths, now)
    ledger = _load_ledger()
    now = time.time() if now is None else now
    uid = os.getuid() if uid is None else uid
    protected = [os.path.realpath(work_root()), os.path.realpath(CACHE_ROOT)]
    candidates = []
    try:
        entries = list(root.iterdir())
    except OSError:
        entries = []
    for entry in entries:
        if entry.name.endswith("-unix") or entry.name.startswith(("systemd-private-", "snap-private-")):
            continue
        try:
            st = entry.lstat()
        except OSError:
            continue
        if st.st_uid != uid or not (entry.is_symlink() or entry.is_file() or entry.is_dir()):
            continue
        rec = ledger.get(str(entry))
        if not rec or rec.get("ino") != st.st_ino or rec.get("dev") != st.st_dev:
            continue  # not attributable to the fleet
        real = os.path.realpath(entry)
        if any(p == real or p.startswith(real + os.sep) or real.startswith(p + os.sep) for p in protected):
            continue
        if now - _newest_mtime(entry) < min_age:
            continue
        candidates.append(entry)
    removed = freed = 0
    if candidates:
        if held is None:
            held = held_paths()
        for entry in candidates:
            if _is_held(entry, held):
                continue
            size = _size_bytes(entry)
            try:
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry)
                else:
                    entry.unlink()
            except OSError:
                continue
            removed += 1
            freed += size
            ledger.pop(str(entry), None)
            log(f"tmp-reap-literal: removed {entry} ({size} bytes)")
    # drop records of entries that no longer exist
    _save_ledger({k: v for k, v in ledger.items() if os.path.lexists(k)})
    log(f"tmp-reap-literal: removed {removed} entries ({freed / 1_000_000:.1f} MB) under {root}")
    return removed, freed


def reap_literal_tmp_hourly(now: float | None = None) -> None:
    """reap_literal_tmp() at most once per LITERAL_TMP_INTERVAL_SECONDS per process. Never raises."""
    global _last_literal_reap
    t = time.time() if now is None else now
    if t - _last_literal_reap < LITERAL_TMP_INTERVAL_SECONDS:
        return
    _last_literal_reap = t
    try:
        reap_literal_tmp(now=now)
    except Exception as e:  # noqa: BLE001
        log(f"tmp-reap-literal: failed: {e}")


# ---- startup reaper -------------------------------------------------------------------

def held_paths(proc_root: str = "/proc") -> set[str]:
    """Absolute paths referenced by any live process: cwd, open fds, and command-line args."""
    held: set[str] = set()
    try:
        pids = [p for p in os.listdir(proc_root) if p.isdigit()]
    except OSError:
        return held
    for pid in pids:
        base = os.path.join(proc_root, pid)
        try:
            held.add(os.readlink(os.path.join(base, "cwd")))
        except OSError:
            pass
        try:
            for fd in os.listdir(os.path.join(base, "fd")):
                try:
                    held.add(os.readlink(os.path.join(base, "fd", fd)))
                except OSError:
                    pass
        except OSError:
            pass
        try:
            with open(os.path.join(base, "cmdline"), "rb") as f:
                for arg in f.read().split(b"\0"):
                    if arg:
                        held.add(arg.decode(errors="replace"))
        except OSError:
            pass
    return held


def _is_held(entry: Path, held: set[str]) -> bool:
    prefix = str(entry)
    for h in held:
        if h == prefix or h.startswith(prefix + "/") or (prefix in h and re.search(re.escape(prefix) + r"(?:/|$|[^\w.-])", h)):
            return True
    return False


def _size_bytes(path: Path) -> int:
    total = 0
    try:
        if path.is_symlink() or path.is_file():
            return path.lstat().st_size
        for root, _dirs, files in os.walk(path):
            for name in files:
                try:
                    total += os.lstat(os.path.join(root, name)).st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


def reap_stale(tmp_dir: str | os.PathLike | None = None, now: float | None = None,
               min_age: float = REAP_MIN_AGE_SECONDS, held: set[str] | None = None) -> tuple[int, int]:
    """Removes fleet-prefixed entries in tmp_dir older than min_age that no live process holds.
    Returns (entries removed, bytes freed) and logs `tmp-reap: removed N entries (X MB)`."""
    root = Path(tmp_dir or work_root())
    now = time.time() if now is None else now
    removed = 0
    freed = 0
    try:
        entries = list(root.iterdir())
    except OSError:
        entries = []
    candidates = []
    for entry in entries:
        if not entry.name.startswith(FLEET_PREFIXES):
            continue
        try:
            if now - entry.lstat().st_mtime < min_age:
                continue
        except OSError:
            continue
        candidates.append(entry)
    if candidates:
        if held is None:
            held = held_paths()
        for entry in candidates:
            if _is_held(entry, held):
                continue
            size = _size_bytes(entry)
            try:
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry)
                else:
                    entry.unlink()
            except OSError:
                continue
            removed += 1
            freed += size
    log(f"tmp-reap: removed {removed} entries ({freed / 1_000_000:.1f} MB)")
    return removed, freed
