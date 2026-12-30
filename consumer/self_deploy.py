"""Event-driven self-deploy: a merged PR on the fleet's own default branch is prepared in a release directory
of its own (a `git worktree` per sha), the unit suite and the startup preflight run there, and (only if green) the
release waits for a restart: the poller is asked to exit gracefully (so systemd's Restart=always brings it back on
the new code) once no agent is running, or `[self_deploy] restart_window_minutes` after the first merge waiting to go
live, whichever is first. Merges inside the window share that one restart, onto the newest release that passed. A
restart nobody asked for takes the waiting release too: it is already recorded as pending for the start guard.

Layout: the systemd unit's WorkingDirectory is the `current` symlink, e.g. ~/.local/share/biffo-fleet-v2/deploy, and
the release directories sit beside it in `<link>.releases/<sha>`. The directory the running poller uses is never
modified: its launch scripts, agent definitions and settings stay as they were until the restart. At the restart
the start guard (bin/start_guard.py) switches the symlink atomically to the pending release, and back to the last
good one when the new commit never reaches "listening". Older releases are removed, keeping the last two.
A plain clone (no `.releases` parent) is the pre-migration layout; see consumer/README.md for the migration.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import tomllib
from datetime import datetime, timezone
from pathlib import Path

from consumer import config, intake, reports
from consumer.credentials import env_for, git_identity_env
from consumer.reads import COULD_NOT_READ, error_line

FLEET_REPO = config.get().fleet_repo  # [repos] fleet
DEPLOY_DIR = Path(__file__).resolve().parent.parent
DEPENDENCY_MANIFESTS = ("pyproject.toml",)
TEST_TIMEOUT = 1800
PREFLIGHT_TIMEOUT = 300
# State-dir records shared with bin/start_guard.py (stdlib-only, so it repeats these names).
PENDING_FILE = "pending-deploy.json"
ROLLED_BACK_FILE = "rolled-back-deploy.json"
STARTUP_ERROR_FILE = "last-startup-error.txt"
LAST_GOOD_FILE = "last-good-sha"
RELEASES_SUFFIX = ".releases"
KEEP_RELEASES = 2

_stop = threading.Event()
# The sha prepared and handed to the restart. The running directory is not updated, so a second merged event before
# the restart would otherwise prepare, test and "deploy" the same commit again.
_deployed_sha: str | None = None
# When the first merge that is waiting to go live was received (epoch seconds); None when no release waits. Only the
# restart ends it, so it is never cleared in a running poller.
_pending_since: float | None = None
_restart_lock = threading.Lock()
# Serialises fetch, fast-forward, tests and the restart request: concurrent merged events
# would otherwise race on refs/remotes/origin/<branch> and the loser would never retry.
_deploy_lock = threading.Lock()


def restart_requested() -> bool:
    return _stop.is_set()


def request_restart() -> None:
    _stop.set()


def release_pending() -> bool:
    """True when a release passed its checks and this process has not yet been replaced by it."""
    return _pending_since is not None


def restart_window_seconds() -> float:
    return config.get().restart_window_minutes * 60


def _utc(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def restart_if_due(idle: bool, now: float | None = None) -> bool:
    """Asks for the restart a waiting release needs once it is due: `idle` (no agent running), or the window since
    the first waiting merge has passed. True when this call asked for it."""
    with _restart_lock:
        if _pending_since is None or restart_requested():
            return False
        window = restart_window_seconds()
        if (time.time() if now is None else now) - _pending_since >= window:
            why = f"the {window / 60:g} minute restart window has passed"
        elif idle:
            why = "no agent is running"
        else:
            return False
        _log(f"self-deploy: release {_deployed_sha} pending since {_utc(_pending_since)}: {why}, "
             "draining and exiting for restart")
        request_restart()
        return True


def _log(msg: str) -> None:
    print(msg, flush=True)


def _git(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    env = {**os.environ, **git_identity_env()}
    if args and args[0] in ("fetch", "pull", "push"):  # network calls: App token, fail closed
        if not reports.named(FLEET_REPO, f"git {args[0]}"):
            return subprocess.CompletedProcess(["git", *args], 1, "", "self-deploy: no `[repos] fleet` is set")
        try:
            env = env_for(FLEET_REPO)
        except RuntimeError as e:
            return subprocess.CompletedProcess(["git", *args], 1, "", f"self-deploy: refusing git {args[0]}, no App token: {e}")
    return subprocess.run(["git", *args], cwd=cwd or DEPLOY_DIR, capture_output=True, text=True, timeout=300, env=env)


# The commit the running poller started on (poll.main() sets it). The deploy clone moves on as soon as a fleet merge
# is pulled, before the drain ends and the restart brings the new code in, so HEAD is not the running code.
RUNNING_SHA: str | None = None


def running_includes(sha: str):
    """True when the code this process runs contains commit `sha`, False when it does not (or `sha` is empty or not a
    commit the deploy clone has). COULD_NOT_READ when the running commit is unknown or git could not say: never "does
    not contain it"."""
    if not sha:
        return False
    running = RUNNING_SHA or current_sha()
    if running == "unknown":
        return COULD_NOT_READ
    return ancestry(sha, running)


def ancestry(sha: str, commit: str):
    """ancestry_answer() of `git merge-base --is-ancestor sha commit` in the deploy clone."""
    try:
        result = _git("merge-base", "--is-ancestor", sha, commit)
    except (OSError, subprocess.SubprocessError) as e:
        _log(f"self-deploy: could not read whether {commit[:10]} contains {sha[:10]}: {type(e).__name__}")
        return COULD_NOT_READ
    return ancestry_answer(result, sha, commit)


def ancestry_answer(result: subprocess.CompletedProcess, sha: str, commit: str):
    """What a `git merge-base --is-ancestor sha commit` run says: True or False (exit 0 or 1; False too when git says
    the clone has no commit `sha`, so nothing in it contains it), else COULD_NOT_READ (logged): an error is never "not
    an ancestor"."""
    if result.returncode in (0, 1):
        return result.returncode == 0
    if re.search(rf"(Not a valid (commit|object) name|bad object) {re.escape(sha)}\b", result.stderr or ""):
        return False
    _log(f"self-deploy: could not read whether {commit[:10]} contains {sha[:10]}: git exit {result.returncode}: "
         f"{error_line(result.stderr)}")
    return COULD_NOT_READ


def current_sha(cwd: Path | None = None) -> str:
    try:
        result = _git("rev-parse", "HEAD", cwd=cwd)
        return result.stdout.strip() if result.returncode == 0 else "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def is_fleet_merge(payload: dict) -> bool:
    """True only for a merged PR into the fleet repo's default branch."""
    pr = payload.get("pull_request") or {}
    repo = payload.get("repository") or {}
    if payload.get("action") != "closed" or not pr.get("merged"):
        return False
    if repo.get("full_name") != FLEET_REPO:
        return False
    base = (pr.get("base") or {}).get("ref")
    return bool(base) and base == repo.get("default_branch")


def _file_issue(title: str, body: str) -> None:
    if not reports.named(FLEET_REPO, f"filing {title!r}"):
        _log(f"self-deploy: not filed: {title}\n{body}")
        return
    try:
        subprocess.run(
            intake.create_args(FLEET_REPO, ["gh", "issue", "create", "--repo", FLEET_REPO, "--title", title,
                                            "--body", body]),
            capture_output=True, text=True, timeout=120, env=env_for(FLEET_REPO),
        )
    except (OSError, subprocess.SubprocessError) as e:
        _log(f"self-deploy: could not file issue: {e}")


def releases_root(deploy_dir: Path | None = None) -> Path:
    """Where the release directories live: `<link>.releases`, beside the `current` symlink."""
    d = deploy_dir or DEPLOY_DIR
    if d.parent.name.endswith(RELEASES_SUFFIX):
        return d.parent
    return d.parent / (d.name + RELEASES_SUFFIX)


def current_link(deploy_dir: Path | None = None) -> Path | None:
    """The `current` symlink the unit runs from, or None for the pre-migration layout (a plain clone)."""
    d = deploy_dir or DEPLOY_DIR
    if not d.parent.name.endswith(RELEASES_SUFFIX):
        return None
    return d.parent.parent / d.parent.name.removesuffix(RELEASES_SUFFIX)


def _discard_release(path: Path) -> None:
    """Removes a release worktree. The directory the original clone lives in (its .git is a directory) is kept."""
    if (path / ".git").is_dir():
        return
    r = _git("worktree", "remove", "--force", str(path))
    if r.returncode != 0:
        shutil.rmtree(path, ignore_errors=True)
        _git("worktree", "prune")


def _prepare_release(new_sha: str) -> Path | None:
    """Checks `new_sha` out in a release directory of its own. None when that fails."""
    root = releases_root()
    path = root / new_sha
    try:
        root.mkdir(parents=True, exist_ok=True)
        if path.exists():
            _discard_release(path)
        _git("worktree", "prune")
        added = _git("worktree", "add", "--detach", str(path), new_sha)
    except (OSError, subprocess.SubprocessError) as e:
        _log(f"self-deploy: could not prepare a release directory: {e}")
        return None
    if added.returncode != 0:
        _log(f"self-deploy: git worktree add failed: {added.stderr.strip()}")
        return None
    return path


def prune_releases(keep_sha: str) -> None:
    """Keeps the two newest release directories (and `keep_sha`'s), removes the rest."""
    root = releases_root()
    try:
        dirs = sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return
    keep = {p.name for p in dirs[:KEEP_RELEASES]} | {keep_sha}
    link = current_link()
    if link is not None:
        try:
            keep.add(link.resolve().name)
        except OSError:
            pass
    for p in dirs:
        if p.name not in keep:
            _discard_release(p)


def _state_dir() -> Path:
    return Path(os.environ.get("FLEET_STATE_DIR") or config.get().state_dir)


def record_pending(new_sha: str, last_good_sha: str, since: float | None = None) -> None:
    """Record the deploy the next restart goes onto. The start guard switches to it and counts start attempts against
    it, whether that restart was asked for or not. `since` is when the first merge waiting to go live was received."""
    path = _state_dir() / PENDING_FILE
    try:
        previous = json.loads(path.read_text())
        # A deploy that never started is not a good commit: keep the older last-good sha.
        last_good_sha = previous.get("last_good_sha") or last_good_sha
    except (OSError, ValueError, AttributeError):
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {"new_sha": new_sha, "last_good_sha": last_good_sha, "attempts": 0}
    if since is not None:
        record["pending_since"] = _utc(since)
    tmp = path.with_suffix(".tmp")  # replaced whole: an unplanned restart may read it at any moment
    tmp.write_text(json.dumps(record))
    os.replace(tmp, path)


def listening(sha: str) -> None:
    """The poller reached "listening" on `sha`: clear the pending record (the sha becomes the last good one), and
    report a rollback the start guard made."""
    state = _state_dir()
    try:
        pending = json.loads((state / PENDING_FILE).read_text())
    except (OSError, ValueError):
        pending = None
    if isinstance(pending, dict):
        if pending.get("new_sha") == sha:
            (state / LAST_GOOD_FILE).write_text(sha)
            try:
                prune_releases(sha)
            except Exception as e:  # noqa: BLE001 -- housekeeping must not stop the poller
                _log(f"self-deploy: could not prune old releases: {e}")
        try:
            (state / PENDING_FILE).unlink()
        except OSError:
            pass
    try:
        rolled = json.loads((state / ROLLED_BACK_FILE).read_text())
    except (OSError, ValueError):
        return
    try:
        (state / ROLLED_BACK_FILE).unlink()
    except OSError:
        pass
    failed = str(rolled.get("failed_sha", "unknown"))
    _file_issue(f"Self-deploy rolled back: {failed[:7]} could not start",
                f"The poller failed to start on `{failed}` ({rolled.get('reason')}); the start guard switched the "
                f"`current` deploy directory back to the last good commit `{rolled.get('last_good_sha')}` and the poller is "
                f"listening on it.\n\nLast startup error:\n\n```\n{rolled.get('last_error')}\n```")


def record_startup_error(message: str) -> None:
    try:
        d = _state_dir()
        d.mkdir(parents=True, exist_ok=True)
        (d / STARTUP_ERROR_FILE).write_text(message[-2000:])
    except OSError:
        pass


def deploy(payload: dict) -> str:
    """Runs the deploy for a payload. Returns a short outcome string; never raises."""
    if not is_fleet_merge(payload):
        return "not-applicable"
    try:
        with _deploy_lock:
            # Whoever waited here fetches the remote head afresh, so a deploy that lost the
            # race still deploys anything newer than what the in-flight deploy picked up.
            return _deploy()
    except Exception as e:  # a deploy problem must never break message processing
        _log(f"self-deploy: unexpected error: {e}")
        return f"error: {e}"


def project_dependencies(pyproject: Path | None = None) -> list[str]:
    """The `[project] dependencies` requirement strings in the deploy clone's pyproject.toml."""
    path = pyproject or DEPLOY_DIR / "pyproject.toml"
    with open(path, "rb") as f:
        return [str(d) for d in tomllib.load(f).get("project", {}).get("dependencies", [])]


def sync_dependencies(project_dir: Path | None = None) -> str | None:
    """Installs the dependencies named in pyproject.toml into the running venv, before the restart. Returns None on
    success and the failure text otherwise, so the caller rolls the deploy back. Only the dependencies are installed:
    the poller keeps running from the deploy clone (`python -c "from consumer.poll import main ..."`), so the
    project itself is not copied into the venv. `project_dir` is the release directory being prepared."""
    project_dir = project_dir or DEPLOY_DIR
    try:
        deps = project_dependencies(project_dir / "pyproject.toml")
    except (OSError, ValueError) as e:  # ValueError covers tomllib.TOMLDecodeError
        return f"could not read the dependencies from pyproject.toml: {e}"
    if not deps:
        return None
    pip = [sys.executable, "-m", "pip", "install", *deps]
    uv = shutil.which("uv")
    try:
        result = subprocess.run(pip, capture_output=True, text=True, cwd=project_dir, timeout=900)
        if result.returncode != 0 and uv and "No module named pip" in (result.stderr or ""):
            result = subprocess.run([uv, "pip", "install", "--python", sys.executable, *deps],
                                    capture_output=True, text=True, cwd=project_dir, timeout=900)
    except (OSError, subprocess.SubprocessError) as e:
        return f"dependency install could not run: {e}"
    return None if result.returncode == 0 else (result.stderr or result.stdout or "install failed").strip()


def _deploy_branch() -> str:
    branch = (_git("rev-parse", "--abbrev-ref", "HEAD").stdout or "").strip()
    if branch and branch != "HEAD":
        return branch
    # A release directory is a detached checkout: use the remote's default branch.
    ref = (_git("symbolic-ref", "--short", "refs/remotes/origin/HEAD").stdout or "").strip()
    return ref.removeprefix("origin/") or "main"


def _deploy() -> str:
    global _deployed_sha, _pending_since
    received = time.time()
    link = current_link()
    if link is None and not (DEPLOY_DIR / ".git").exists():  # the container image, or a package install
        _log(f"self-deploy: off, {DEPLOY_DIR} is not a git clone; upgrade by installing the new version "
             "(for the container, pull or build a new image)")
        return "not-migrated"
    if link is None or not link.is_symlink():
        _log(f"self-deploy: {DEPLOY_DIR} is not a release directory under a `current` symlink "
             f"({releases_root()}); not deploying until the install is migrated (consumer/README.md)")
        return "not-migrated"
    old_sha = current_sha()
    fetch = _git("fetch", "origin")
    if fetch.returncode != 0:
        _log(f"self-deploy: git fetch failed: {fetch.stderr.strip()}")
        return "fetch-failed"
    branch = _deploy_branch()
    new_sha = (_git("rev-parse", f"origin/{branch}").stdout or "").strip()
    if not new_sha:
        _log(f"self-deploy: could not resolve origin/{branch}")
        return "merge-failed"
    if new_sha in (old_sha, _deployed_sha):
        _log(f"self-deploy: already at {old_sha}, nothing to deploy")
        return "up-to-date"
    forward = ancestry(old_sha, new_sha)
    if forward is COULD_NOT_READ:  # not "not a fast-forward": nothing is deployed, the next merge looks again
        _log(f"self-deploy: could not read whether {new_sha} is a fast-forward of {old_sha}, not deploying")
        return "merge-failed"
    if not forward:
        _log(f"self-deploy: {new_sha} is not a fast-forward of {old_sha}")
        return "merge-failed"

    # The new commit is prepared, tested and preflighted in a directory of its own. The running poller's
    # directory (DEPLOY_DIR) is not touched: it keeps shelling out to the files it started with.
    release = _prepare_release(new_sha)
    if release is None:
        return "merge-failed"

    diff = _git("diff", "--name-only", old_sha, new_sha)
    changed = diff.stdout.split() if diff.returncode == 0 else None
    if changed is None:  # not "no manifest changed": the sync is never skipped over a diff that could not be read
        _log(f"self-deploy: git diff {old_sha[:7]}..{new_sha[:7]} failed ({(diff.stderr or '').strip()[:200]}); "
             "syncing dependencies anyway")
    if changed is None or any(Path(f).name in DEPENDENCY_MANIFESTS and "/" not in f for f in changed):
        failure = sync_dependencies(release)
        if failure is not None:
            _log(f"self-deploy: venv sync failed: {failure[-500:]}")
            _discard_release(release)
            _file_issue(f"Self-deploy blocked: dependency install failed for {new_sha[:7]}",
                        f"Venv sync failed; staying on {old_sha}.\n\n```\n{failure[-3000:]}\n```")
            return "deps-failed"

    tests = subprocess.run([sys.executable, "-m", "consumer._testing", "discover"], capture_output=True,
                           text=True, cwd=release, timeout=TEST_TIMEOUT)
    if tests.returncode != 0:
        tail = (tests.stderr or tests.stdout).strip()[-3000:]
        _log(f"self-deploy: unit suite RED at {new_sha}, staying on {old_sha}")
        _discard_release(release)
        _file_issue(f"Self-deploy blocked: unit suite red at {new_sha[:7]}",
                    f"After merging, the unit suite failed on `{new_sha}`; the release directory was "
                    f"discarded and the poller stays on `{old_sha}`.\n\n```\n{tail}\n```")
        return "tests-red"

    # The suite fakes HOME and config; only the new commit run against the live environment shows it can start.
    try:
        pre = subprocess.run([sys.executable, "-m", "consumer.poll", "--preflight"], capture_output=True,
                             text=True, cwd=release, timeout=PREFLIGHT_TIMEOUT)
        pre_rc, pre_out = pre.returncode, (pre.stderr or pre.stdout or "").strip()[-3000:]
    except (OSError, subprocess.SubprocessError) as e:
        pre_rc, pre_out = 1, f"preflight could not run: {e}"
    if pre_rc != 0:
        _log(f"self-deploy: startup preflight FAILED at {new_sha}, staying on {old_sha}")
        _discard_release(release)
        _file_issue(f"Self-deploy blocked: startup preflight failed at {new_sha[:7]}",
                    f"The unit suite passed on `{new_sha}` but `python -m consumer.poll --preflight` failed in the "
                    f"live environment; the release directory was discarded and the poller stays on "
                    f"`{old_sha}`.\n\n```\n{pre_out}\n```")
        return "preflight-failed"

    with _restart_lock:
        since = received if _pending_since is None else _pending_since
        try:
            record_pending(new_sha, old_sha, since)
        except OSError as e:
            _log(f"self-deploy: could not record the pending deploy, no start-guard rollback: {e}")
        _deployed_sha, _pending_since = new_sha, since
    _log(f"self-deploy: {old_sha} -> {new_sha} ready, release pending since {_utc(since)}: restart when no agent "
         f"is running, at the latest {_utc(since + restart_window_seconds())}")
    from consumer import pool  # lazy: pool imports this module

    pool.restart_if_due()  # at once when no agent is running (or the window is 0)
    return "deployed"
