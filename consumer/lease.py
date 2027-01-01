"""A lease: an exclusive flock on a file under <FLEET_STATE_DIR>/leases/, released in `finally`
and by the kernel when the process dies."""
from __future__ import annotations

import contextlib
import fcntl
import os
import time
from pathlib import Path

from consumer import config


def state_dir() -> Path:
    return Path(os.environ.get("FLEET_STATE_DIR") or config.get().state_dir)


def issue_lease(repo_full_name: str, issue_number: int) -> str:
    return f"issue-{repo_full_name.replace('/', '__')}#{issue_number}"


def closure_lease(repo_full_name: str, issue_number: int) -> str:
    """Held while an issue's post-merge step (poll.after_merge) runs, so the recovery pass never runs it twice."""
    return f"closure-{repo_full_name.replace('/', '__')}#{issue_number}"


def epic_completion_lease(repo_full_name: str, epic_number: int) -> str:
    """Held across an epic's completion check, its closer's retry included (epic.check_epic_completion())."""
    return f"epic-completion-{repo_full_name.replace('/', '__')}#{epic_number}"


def epic_approval_lease(repo_full_name: str, epic_number: int) -> str:
    """Held across an epic's plan approval, from reading its state to recording its milestones
    (epic.process_plan_approval()), so two approvals handled at once never both file the milestones."""
    return f"epic-approval-{repo_full_name.replace('/', '__')}#{epic_number}"


def pr_lease(repo_full_name: str, pr_number: int) -> str:
    return f"pr-{repo_full_name.replace('/', '__')}#{pr_number}"


@contextlib.contextmanager
def hold(name: str, wait: bool = False):
    """Yields whether the lease was taken: wait=True blocks until it is, wait=False does not."""
    directory = state_dir() / "leases"
    directory.mkdir(parents=True, exist_ok=True)
    with open(directory / f"{name}.lock", "a+") as lock_file:  # "a+": a refused contender leaves the file alone
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            taken = True
            lock_file.seek(0)
            lock_file.truncate()
            lock_file.write(str(time.time()))  # when it was taken, for held_since()
            lock_file.flush()
        except BlockingIOError:
            taken = False
        try:
            yield taken
        finally:
            if taken:
                fcntl.flock(lock_file, fcntl.LOCK_UN)


def held_names(prefix: str = "") -> list[str]:
    """Names of the leases (starting with `prefix`) that some process holds right now."""
    directory = state_dir() / "leases"
    if not directory.is_dir():
        return []
    return [p.name[: -len(".lock")] for p in sorted(directory.glob(f"{prefix}*.lock"))
            if held_since(p.name[: -len(".lock")]) is not None]


def taken_at(name: str) -> float | None:
    """Epoch seconds at which the lease `name` was last taken, held or not; None when it never was (or unreadable)."""
    try:
        return float((state_dir() / "leases" / f"{name}.lock").read_text().strip())
    except (OSError, ValueError):
        return None


def restamp(name: str, at: float) -> None:
    """Sets the taken-at time of the lease `name` back to `at`. Only for the holder, before it lets go."""
    (state_dir() / "leases" / f"{name}.lock").write_text(str(at))


def held_since(name: str) -> float | None:
    """Epoch seconds at which the lease `name` was taken, or None when nobody holds it (or the
    time is unreadable). Reads only: a probe never takes or changes the lease."""
    path = state_dir() / "leases" / f"{name}.lock"
    try:
        with open(path, "r") as lock_file:
            try:
                fcntl.flock(lock_file, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return float(lock_file.read().strip() or os.fstat(lock_file.fileno()).st_mtime)
            fcntl.flock(lock_file, fcntl.LOCK_UN)
            return None
    except (OSError, ValueError):
        return None
