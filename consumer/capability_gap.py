"""The single door for every fleet fault filing (ADR-0021).

One gap was once filed four times in three seconds, in four
different repos (each then triaged to needs-human). A fleet capability gap belongs in
the fleet repo only, and once. Every gap filing (missing token, disk headroom,
the liveness issue) goes through file_capability_gap():

* always files into FLEET_REPO, whatever repo hit the gap; with none set a fault is logged, not filed
  (consumer/reports.py says where the owner-facing reports go instead);
* dedupes against OPEN issues by exact title (the fleet's or an owner's) or marker (the fleet's
  only) via the REST list (search lags): anyone else's issue is ignored, as is one without the intake label;
* serialises list+create under a host-wide file lock so concurrent workers cannot race;
* a new fault issue is held for the owner (`needs-human`, never `ready`): hold_fault();
* a second hit adds a "live instance" comment to the existing issue instead;
* nothing is filed while a GitHub rate-limit pause holds (usage_limit.github_holds()): the open issues cannot be
  listed, and a fault noted then is the quota's. A list refused for the rate limit sets that pause.
"""
from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable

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


# An unrelated finding in the fleet repo is held until an owner approves it (ADR-0021). The hold is this visible line
# of the body as filed; approval rewrites it to APPROVED_FINDING. Matched on any line, so text added above releases
# nothing.
HELD_FINDING = "Held for the owner: unrelated finding. Severity: "
APPROVED_FINDING = "Approved by the owner: unrelated finding. Severity: "
# In every repo, what a review of review-filed work files is held the same way (consumer/review_round.py).
HELD_ROUND = "Held for the owner: second-round review finding. Severity: "
HELD_FINDING_RE = re.compile(
    r"^Held for the owner: (unrelated finding|second-round review finding)\. Severity: (\w*)", re.MULTILINE)
HOW_TO_APPROVE = "To approve it for building, an owner replies `Approve`, and nothing else."


def is_held_finding(repo_full_name: str, body: str) -> bool:
    """True for a review finding no owner has approved: a second-round one in any repo, an unrelated one in the fleet
    repo."""
    return any(repo_full_name == FLEET_REPO or m.group(1) != "unrelated finding"
               for m in HELD_FINDING_RE.finditer(body or ""))


def approved_body(body: str) -> str:
    """`body` with every held line rewritten as approved."""
    return HELD_FINDING_RE.sub(lambda m: f"Approved by the owner: {m.group(1)}. Severity: {m.group(2)}", body)


def raised_severity(body: str, level: str) -> str:
    """`body` with its held line's severity raised to `level` when that is higher."""
    return HELD_FINDING_RE.sub(
        lambda m: f"Held for the owner: {m.group(1)}. Severity: {highest_severity([m.group(2), level])}", body)


def highest_severity(severities) -> str:
    """The highest of `severities` (SEVERITIES is ordered); Standard when none is one."""
    return min((s for s in severities if s in SEVERITIES), key=SEVERITIES.index, default="Standard")


def is_fault_row(repo_full_name: str, row: dict) -> bool:
    """True for an issue, as GitHub returns it, that is held for the owner by design (a fleet fault or an unapproved
    finding): not unclaimed, not stuck, never re-routed, and closing it releases its waiters."""
    return (is_fleet_capability_issue(repo_full_name, row.get("title"), row.get("body"))
            or is_held_finding(repo_full_name, row.get("body")))


def held_for_owner(repo_full_name: str, number: int, title: str, body: str, context: str) -> str | None:
    """A fleet gap issue or an unapproved finding needs the owner's decision, never the implementer or the planner:
    logs why and returns the outcome to hand back, writing nothing (the items waiting on it, and the owner closing
    it, work as before)."""
    if is_fleet_capability_issue(repo_full_name, title, body):
        what = "a fleet fault issue"
    elif is_held_finding(repo_full_name, body):
        what = "an unapproved review finding"
    else:
        return None
    outcome = f"SKIPPED: {what} is the owner's to decide, never triaged, planned or implemented"
    _log(f"{context} -- {repo_full_name}#{number} -- {outcome}")
    return outcome


def hold_fault(number: int, repo: str | None = None) -> bool:
    """Gives issue `number` of `repo` (default: the fleet repo, a fault) the held state, `needs-human`. Never raises: the hold is read from
    the issue's title and body (held_for_owner()), so a failed label write releases nothing."""
    try:
        from consumer.issue_state import (
            STATE_NEEDS_HUMAN,  # lazy, as transition imports this module's callers
        )
        from consumer.transition import Item, transition

        return transition(Item(repo or FLEET_REPO, number), STATE_NEEDS_HUMAN)
    except Exception as e:  # noqa: BLE001
        _log(f"capability-gap: could not hold fault #{number}: {e!r}")
        return False


def _list_open(env: dict, repo: str) -> list[dict] | None:
    result = _run(
        ["gh", "api", f"repos/{repo}/issues?state=open&per_page=100", "--paginate", "--jq",
         ('.[] | select(.pull_request | not) | {number, title, body, author_association, labels: [.labels[].name], '
          'created_at, html_url, user: {login: .user.login, type: .user.type, id: .user.id}}')],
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


def file_capability_gap(title: str, body: str, instance: str | None = None, marker: str | tuple[str, ...] | None = None,
                        prediction: str = LEAVES_NEEDS_HUMAN, filed: list | None = None,
                        comment_existing: bool = True, repo: str | None = None,
                        same: Callable[[str], bool] | None = None,
                        on_existing: Callable[[dict], str | None] | None = None) -> int | None:
    """File (once) or find the gap issue in biffo-fleet; a repeat hit adds an instance comment.
    `instance` names the live occurrence (e.g. "<owner>/<repo>#<n>"). Returns the issue number, or
    None on failure. `filed`, if given, receives the number when this call filed a new issue
    (so the caller can tell a new gap from a found one). `comment_existing=False` finds an open issue
    without adding the instance comment (a report the caller edits in place). `repo` is for a report or notice
    that goes elsewhere when no fleet repo is set. An open issue whose body holds `marker` (any one, of several) is
    this gap too. `same`, given an open issue's fault_text(), replaces the exact-title match. `on_existing`, given
    the open issue found, words the comment to add to it in place of the instance comment (None adds nothing); it
    runs under the filing lock. Never raises."""
    new: list[int] = []
    number = _file(title, body, instance, marker, prediction, new, comment_existing, repo, same, on_existing)
    if new:
        if filed is not None:
            filed.extend(new)
        # Outside the filing lock. Only faults: the reports and notices that come through here keep their state.
        if is_fleet_capability_issue(repo or FLEET_REPO, title, body):
            hold_fault(new[0])
    return number


def _file(title: str, body: str, instance: str | None, marker: str | tuple[str, ...] | None, prediction: str,
          filed: list, comment_existing: bool, repo: str | None, same: Callable[[str], bool] | None,
          on_existing: Callable[[dict], str | None] | None) -> int | None:
    markers = (marker,) if isinstance(marker, str) else marker or ()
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
            wanted = fault_text(title)
            matches = same or (lambda text: text == wanted)
            found = next(
                (i for i in items
                 if (matches(fault_text(i.get("title")))
                     or (any(m in (i.get("body") or "") for m in markers) and trusted_issues([i])))
                 and intake.may_reuse(repo, int(i["number"]), i.get("labels") or []) is True),
                None,
            )
            existing = None if found is None else int(found["number"])
            if existing is not None and not comment_existing:
                return existing
            if existing is not None:
                note = f"Live instance: {instance}" if instance else "Live instance: gap hit again"
                if instance and _INSTANCE_RE.fullmatch(instance.strip()):
                    note = f"### Live instances\n- {instance.strip()}: {prediction}"
                if on_existing is not None:
                    note = on_existing(found)
                    if note is None:
                        return existing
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
            filed.append(int(m.group(1)))
            return int(m.group(1))
    except Exception as e:  # noqa: BLE001
        _log(f"capability-gap: could not file {title!r}: {e}")
        return None
