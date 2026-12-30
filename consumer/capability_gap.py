"""The single door for every fleet fault filing (ADR-0021).

One gap was once filed four times in three seconds, in four
different repos (each then triaged to needs-human). A fleet capability gap belongs in
the fleet repo only, and once. Every gap filing (missing token, /tmp headroom,
the liveness issue) goes through file_capability_gap():

* always files into FLEET_REPO, whatever repo hit the gap; with none set a fault is logged, not filed
  (consumer/reports.py says where the owner-facing reports go instead);
* dedupes against OPEN issues by exact title (the fleet's or an owner's) or marker (the fleet's
  only) via the REST list (search lags): anyone else's issue is ignored, as is one without the intake label;
* serialises list+create under a host-wide file lock so concurrent workers cannot race;
* a second hit adds a "live instance" comment to the existing issue instead;
* nothing is filed while a GitHub rate-limit pause holds (usage_limit.github_holds()): the open issues cannot be
  listed, and a fault noted then is the quota's. A list refused for the rate limit sets that pause.
"""
from __future__ import annotations

import json
import re
import subprocess

from consumer import config, intake, lease, reports, usage_limit
from consumer.credentials import env_for
from consumer.owner_comments import trusted_issues

FLEET_REPO = config.get().fleet_repo  # [repos] fleet
LOCK_NAME = "capability-gap"
CAPABILITY_MARKER = "Blocker class: FLEET FAULT"
# The owner's severities (ADR-0021), a bounded vocabulary (fleet-bounds.yml `fault_severities`). A fault's
# title is `FLEET FAULT (<severity>): <what is wrong>`; the filing site chooses the severity.
SEVERITIES = ("Critical", "High", "Standard", "Low")
FAULT_TITLE_RE = re.compile(r"^FLEET FAULT \((?:" + "|".join(SEVERITIES) + r")\): ")


def fault_text(title: str) -> str:
    """The title without its `FLEET FAULT (<severity>): ` prefix: what a repeat of the same fault is matched on,
    so an owner's re-grade of an open fault holds (ADR-0021 §4). Any other title is returned unchanged."""
    return FAULT_TITLE_RE.sub("", title or "", count=1)


def _log(msg: str) -> None:
    print(msg, flush=True)


def _run(args: list[str], env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, env=env, capture_output=True, text=True, timeout=120)


def is_fleet_capability_issue(repo_full_name: str, title: str, body: str) -> bool:
    """True for a fleet fault issue filed in the fleet repo: already specified, skips triage."""
    lines = (x.strip() for x in (body or "").splitlines())
    first = next((x for x in lines if x and not (x.startswith("<!--") and x.endswith("-->"))), "")
    return repo_full_name == FLEET_REPO and (bool(FAULT_TITLE_RE.match(title or "")) or first == CAPABILITY_MARKER)


def held_for_owner(repo_full_name: str, number: int, title: str, body: str, context: str) -> str | None:
    """A fleet gap issue needs the owner's decision, never the implementer or the planner: logs why and returns the
    outcome to hand back, writing nothing (the items waiting on it, and the owner closing it, work as before)."""
    if not is_fleet_capability_issue(repo_full_name, title, body):
        return None
    outcome = "SKIPPED: a fleet fault issue is the owner's to decide, never triaged, planned or implemented"
    _log(f"{context} -- {repo_full_name}#{number} -- {outcome}")
    return outcome


def _list_open(env: dict, repo: str) -> list[dict] | None:
    result = _run(
        ["gh", "api", f"repos/{repo}/issues?state=open&per_page=100", "--paginate", "--jq",
         ('.[] | select(.pull_request | not) | {number, title, body, author_association, labels: [.labels[].name], '
          'user: {login: .user.login, type: .user.type, id: .user.id}}')],
        env=env,
    )
    if result.returncode != 0:
        usage_limit.github_limited(result.stderr)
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


def list_open_issues(repo: str | None = None) -> list[dict] | None:
    """Open issues of `repo` (default: the fleet repo) filed by the fleet or an owner ({number, title, body, user,
    author_association}), or None when unreadable."""
    repo = repo or FLEET_REPO
    if not reports.named(repo, "listing the open reports"):
        return None
    return _list_open(env_for(repo), repo)


_INSTANCE_RE = re.compile(r"[A-Za-z0-9][\w.-]*/[\w.-]+#\d+")
LEAVES_NEEDS_HUMAN = "leaves needs-human"


def _with_live_instance(body: str, instance: str | None, prediction: str) -> str:
    """Appends `### Live instances` naming the triggering item (owner/repo#N) with its prediction."""
    if not instance or not _INSTANCE_RE.fullmatch(instance.strip()) or "### Live instances" in body:
        return body
    return f"{body.rstrip()}\n\n### Live instances\n- {instance.strip()}: {prediction}\n"


def file_capability_gap(title: str, body: str, instance: str | None = None, marker: str | None = None,
                        prediction: str = LEAVES_NEEDS_HUMAN, filed: list | None = None,
                        comment_existing: bool = True, repo: str | None = None) -> int | None:
    """File (once) or find the gap issue in biffo-fleet; a repeat hit adds an instance comment.
    `instance` names the live occurrence (e.g. "<owner>/<repo>#<n>"). Returns the issue number, or
    None on failure. `filed`, if given, receives the number when this call filed a new issue
    (so the caller can tell a new gap from a found one). `comment_existing=False` finds an open issue
    without adding the instance comment (a report the caller edits in place). `repo` is for a report or notice
    that goes elsewhere when no fleet repo is set. Never raises."""
    try:
        if usage_limit.github_holds():
            _log(f"capability-gap: not filing {title!r}: a GitHub rate-limit pause holds")
            return None
        repo = repo or FLEET_REPO
        if not reports.named(repo, f"filing {title!r}"):
            _log(f"capability-gap: not filed: {title!r}\n{_with_live_instance(body, instance, prediction)}")
            return None
        env = env_for(repo)
        with lease.hold(LOCK_NAME, wait=True):
            items = _list_open(env, repo)
            if items is None:
                return None
            existing = next(
                (int(i["number"]) for i in items
                 if (fault_text(i.get("title")) == fault_text(title)
                     or (marker and marker in (i.get("body") or "") and trusted_issues([i])))
                 and intake.may_reuse(repo, int(i["number"]), i.get("labels") or []) is True),
                None,
            )
            if existing is not None and not comment_existing:
                return existing
            if existing is not None:
                note = f"Live instance: {instance}" if instance else "Live instance: gap hit again"
                if instance and _INSTANCE_RE.fullmatch(instance.strip()):
                    note = f"### Live instances\n- {instance.strip()}: {prediction}"
                _run(["gh", "issue", "comment", str(existing), "--repo", repo, "--body", note], env=env)
                return existing
            created = _run(
                intake.create_args(repo, ["gh", "issue", "create", "--repo", repo, "--title", title, "--body",
                                                _with_live_instance(body, instance, prediction)]),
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
