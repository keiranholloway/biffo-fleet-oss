"""One filing per thing: a find-then-create of an issue holds lease(key) across both steps, and records the number
it filed, because a search-backed listing may not show a new issue yet."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from pathlib import Path

from consumer import lease, reads
from consumer.credentials import env_for
from consumer.dispatch import run_bounded
from consumer.reads import COULD_NOT_READ


def _name(key: str) -> str:
    return hashlib.sha256(key.lower().encode()).hexdigest()[:32]


def hold(key: str):
    """The lease held across the lookup and the create for `key`."""
    return lease.hold(f"filing-{_name(key)}", wait=True)


def _path(key: str) -> Path:
    return lease.state_dir() / "just-filed" / _name(key)


def record(key: str, number: int) -> None:
    try:
        path = _path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        part = path.with_name(f"{path.name}.part")
        part.write_text(str(number))
        part.replace(path)
    except OSError as e:
        reads.log(f"just_filed: could not record #{number} for {key}: {e}")


def still_open(repo: str, key: str):
    """For a listing that shows no match: {number, title, ...} of the issue last filed for `key` in `repo`, when a
    direct read (which does not lag as a search does) says it is still open; None when none was filed or it has since
    closed or gone; COULD_NOT_READ when the record or the issue cannot be read."""
    try:
        number = int(_path(key).read_text())
    except (FileNotFoundError, ValueError):
        return None
    except OSError:
        return COULD_NOT_READ

    def run():
        try:
            env = env_for(repo)
        except RuntimeError:  # no token for the owner
            return None
        return run_bounded(["gh", "api", f"repos/{repo}/issues/{number}"], env=env)

    def answer(r: subprocess.CompletedProcess):
        if r.returncode != 0:
            return {} if re.search(r"\bHTTP (404|410)\b", r.stderr or "") else COULD_NOT_READ
        try:
            issue = json.loads(r.stdout)
        except json.JSONDecodeError:
            return COULD_NOT_READ
        return issue if isinstance(issue, dict) else COULD_NOT_READ

    issue = reads.read("just_filed.still_open", f"{repo}#{number}", run, answer, lambda: "no credentials for the owner")
    if issue is COULD_NOT_READ:
        return COULD_NOT_READ
    return {**issue, "number": number} if issue.get("state") == "open" else None
