"""The single door for every fleet gap / CAPABILITY filing.

One gap was once filed four times in three seconds, in four
different repos (each then triaged to needs-human). A fleet capability gap belongs in
the fleet repo only, and once. Every gap filing (missing token, /tmp headroom,
the liveness issue) goes through file_capability_gap():

* always files into FLEET_REPO, whatever repo hit the gap;
* dedupes against OPEN issues by exact title (the fleet's or an owner's) or marker (the fleet's
  only) via the REST list (search lags): anyone else's issue is ignored;
* serialises list+create under a host-wide file lock so concurrent workers cannot race;
* a second hit adds a "live instance" comment to the existing issue instead.
"""
from __future__ import annotations

import json
import re
import subprocess

from consumer import config, lease
from consumer.credentials import env_for
from consumer.owner_comments import trusted_issues

FLEET_REPO = config.get().fleet_repo  # [repos] fleet
LOCK_NAME = "capability-gap"
CAPABILITY_MARKER = "Blocker class: CAPABILITY"


def _log(msg: str) -> None:
    print(msg, flush=True)


def _run(args: list[str], env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, env=env, capture_output=True, text=True, timeout=120)


def is_fleet_capability_issue(repo_full_name: str, title: str, body: str) -> bool:
    """True for a CAPABILITY issue filed in the fleet repo: already specified, skips triage."""
    lines = (x.strip() for x in (body or "").splitlines())
    first = next((x for x in lines if x and not (x.startswith("<!--") and x.endswith("-->"))), "")
    return repo_full_name == FLEET_REPO and ((title or "").startswith("CAPABILITY:") or first == CAPABILITY_MARKER)


def held_for_owner(repo_full_name: str, number: int, title: str, body: str, context: str) -> str | None:
    """A fleet gap issue needs the owner's decision, never the implementer or the planner: logs why and returns the
    outcome to hand back, writing nothing (the items waiting on it, and the owner closing it, work as before)."""
    if not is_fleet_capability_issue(repo_full_name, title, body):
        return None
    outcome = "SKIPPED: a fleet CAPABILITY gap issue is the owner's to decide, never triaged, planned or implemented"
    _log(f"{context} -- {repo_full_name}#{number} -- {outcome}")
    return outcome


def _list_open(env: dict) -> list[dict] | None:
    result = _run(
        ["gh", "api", f"repos/{FLEET_REPO}/issues?state=open&per_page=100", "--paginate", "--jq",
         ('.[] | select(.pull_request | not) | {number, title, body, author_association, '
          'user: {login: .user.login, type: .user.type, id: .user.id}}')],
        env=env,
    )
    if result.returncode != 0:
        _log(f"capability-gap: could not list issues, not filing: {(result.stderr or '').strip()[-200:]}")
        return None
    items = []
    for line in (result.stdout or "").splitlines():
        line = line.strip()
        if line:
            try:
                items.append(json.loads(line))
            except ValueError:
                continue
    return trusted_issues(items, owners=True)


def list_open_issues() -> list[dict] | None:
    """Open issues of the fleet repo filed by the fleet or an owner ({number, title, body, user,
    author_association}), or None when unreadable."""
    return _list_open(env_for(FLEET_REPO))


_INSTANCE_RE = re.compile(r"[A-Za-z0-9][\w.-]*/[\w.-]+#\d+")
LEAVES_NEEDS_HUMAN = "leaves needs-human"


def _with_live_instance(body: str, instance: str | None, prediction: str) -> str:
    """Appends `### Live instances` naming the triggering item (owner/repo#N) with its prediction."""
    if not instance or not _INSTANCE_RE.fullmatch(instance.strip()) or "### Live instances" in body:
        return body
    return f"{body.rstrip()}\n\n### Live instances\n- {instance.strip()}: {prediction}\n"


def file_capability_gap(title: str, body: str, instance: str | None = None, marker: str | None = None,
                        prediction: str = LEAVES_NEEDS_HUMAN, filed: list | None = None,
                        comment_existing: bool = True) -> int | None:
    """File (once) or find the gap issue in biffo-fleet; a repeat hit adds an instance comment.
    `instance` names the live occurrence (e.g. "<owner>/<repo>#<n>"). Returns the issue number, or
    None on failure. `filed`, if given, receives the number when this call filed a new issue
    (so the caller can tell a new gap from a found one). `comment_existing=False` finds an open issue
    without adding the instance comment (a report the caller edits in place). Never raises."""
    try:
        env = env_for(FLEET_REPO)
        with lease.hold(LOCK_NAME, wait=True):
            items = _list_open(env)
            if items is None:
                return None
            existing = next(
                (int(i["number"]) for i in items
                 if i.get("title") == title
                 or (marker and marker in (i.get("body") or "") and trusted_issues([i]))),
                None,
            )
            if existing is not None and not comment_existing:
                return existing
            if existing is not None:
                note = f"Live instance: {instance}" if instance else "Live instance: gap hit again"
                if instance and _INSTANCE_RE.fullmatch(instance.strip()):
                    note = f"### Live instances\n- {instance.strip()}: {prediction}"
                _run(["gh", "issue", "comment", str(existing), "--repo", FLEET_REPO, "--body", note], env=env)
                return existing
            created = _run(
                ["gh", "issue", "create", "--repo", FLEET_REPO, "--title", title, "--body",
                 _with_live_instance(body, instance, prediction)],
                env=env,
            )
            m = re.search(r"/issues/(\d+)", created.stdout or "")
            if created.returncode != 0 or not m:
                _log(f"capability-gap: create failed: {(created.stderr or '').strip()[-200:]}")
                return None
            if filed is not None:
                filed.append(int(m.group(1)))
            return int(m.group(1))
    except Exception as e:  # noqa: BLE001
        _log(f"capability-gap: could not file {title!r}: {e}")
        return None
