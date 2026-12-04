"""The liveness alarm (ADR-0020 path 8): a stuck item is found by the fleet, not by a person.

`scan()` runs from the poller's one 15-minute timer, next to waiting.check_pass(). In every enabled repo
it looks for:

* an issue `ready` and unclaimed for over READY_UNCLAIMED_SECONDS while the repo is below its
  in-progress cap;
* a claim (an issue lease) held for over CLAIM_HELD_SECONDS;
* an open PR authored by the fleet with no state label, no lease and no update for over
  PR_NO_STATE_SECONDS (it is stranded: nothing will ever run for it);
* a `waiting` item none of whose conditions can still flip (every one is an item that is a closed-unmerged PR,
  or an open `needs-human` item that is not a DECISION; an item with an event, check or timed wait is live);
* a `needs-human` item that is not a DECISION (no question and options);
* the queue itself: its oldest message older than QUEUE_AGE_SECONDS (intake is behind).

Findings go into ONE issue in biffo-fleet titled "Fleet liveness", found or filed through
capability_gap.file_capability_gap() (so it is never duplicated) and edited in place: one line per
stuck item with the reason. It is a report, not work: it is never set to `ready` or dispatched
(is_liveness_issue() is how dispatch recognises it), and it closes itself when a scan finds nothing.
A `needs-human` item that is a DECISION is never reported (it waits on the owner). The interval and the thresholds are
constants, not knobs.
"""
from __future__ import annotations
from consumer.branding import PRODUCT_NAME

import json
import re
import subprocess
import time
from datetime import datetime, timezone

from consumer import capability_gap, config, lease
from consumer.credentials import env_for
from consumer import waiting
from consumer.issue_state import (
    RECOGNISED_STATE_LABELS, STATE_NEEDS_HUMAN, STATE_READY, STATE_WAITING, repo_at_capacity,
)
from consumer.model_state import _is_decision_ask
from consumer.owner_comments import fleet_bot_login, is_fleet_actor, trusted_comments, with_comments
from consumer.repos import load_enabled_repos

CHECK_PASS_INTERVAL_SECONDS = 15 * 60
READY_UNCLAIMED_SECONDS = 30 * 60
CLAIM_HELD_SECONDS = 3 * 60 * 60
PR_NO_STATE_SECONDS = 2 * 60 * 60
QUEUE_AGE_SECONDS = 5 * 60
TITLE = "Fleet liveness"
_LEASE_RE = re.compile(r"^issue-(.+?)__(.+)#(\d+)$")


def log(msg: str) -> None:
    print(msg, flush=True)


def is_liveness_issue(repo_full_name: str, title: str | None) -> bool:
    return repo_full_name == capability_gap.FLEET_REPO and (title or "").strip() == TITLE


def _age(value, now: float) -> float | None:
    """Seconds since an ISO-8601 time (or an epoch number); None when unreadable."""
    try:
        if isinstance(value, (int, float)):
            return now - float(value)
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return now - dt.timestamp()
    except (TypeError, ValueError):
        return None


def _hours(seconds: float) -> str:
    return f"{seconds / 3600:.1f}h"


def _list(repo: str, label: str) -> list[dict]:
    result = subprocess.run(
        ["gh", "issue", "list", "--repo", repo, "--state", "open", "--label", label, "--limit", "200",
         "--json", "number,title,updatedAt"],
        env=env_for(repo), capture_output=True, text=True,
    )
    if result.returncode != 0:
        return []
    try:
        rows = json.loads(result.stdout)
    except json.JSONDecodeError:
        return []
    return rows if isinstance(rows, list) else []


def _list_prs(repo: str) -> list[dict]:
    result = subprocess.run(
        ["gh", "pr", "list", "--repo", repo, "--state", "open", "--limit", "200",
         "--json", "number,updatedAt,labels,author"],
        env=env_for(repo), capture_output=True, text=True,
    )
    if result.returncode != 0:
        return []
    try:
        rows = json.loads(result.stdout)
    except json.JSONDecodeError:
        return []
    return rows if isinstance(rows, list) else []


def _list_items(repo: str, label: str) -> list[dict]:
    """Open issues and PRs of `repo` with `label`: {number, comments}. An item whose comments cannot be read is
    left out: nothing is known about it."""
    out: list[dict] = []
    for kind in ("issue", "pr"):
        result = subprocess.run(
            ["gh", kind, "list", "--repo", repo, "--state", "open", "--label", label, "--limit", "200",
             "--json", "number"],
            env=env_for(repo), capture_output=True, text=True,
        )
        if result.returncode != 0:
            continue
        try:
            rows = json.loads(result.stdout)
        except json.JSONDecodeError:
            continue
        if isinstance(rows, list):
            out.extend(r for r in with_comments(repo, [r for r in rows if isinstance(r, dict)])
                       if r["comments"] is not None)
    return out


def is_decision(comments) -> bool:
    """True when a comment is a DECISION ask (a question with options) rather than a bare park: one the fleet
    wrote, or an epic plan an owner/maintainer posted."""
    from consumer.epic import PLAN_COMMENT_MARKER  # lazy: epic imports the dispatch pipeline

    for c in trusted_comments(comments, owners=True):
        body = c.get("body") or ""
        first = next((l for l in body.splitlines() if l.strip()), "")
        if not trusted_comments([c]):
            if first.lower().lstrip("#*_ ").startswith(PLAN_COMMENT_MARKER.lower()):
                return True
            continue
        if _is_decision_ask(first) or "DECISION for the owner" in body or "Reserved-decision options proposed" in body:
            return True
    return False


def _target_info(target) -> dict | None:
    """{state, labels, is_pr, merged, comments} of a wait target; None when unreadable."""
    repo, number = target
    data = waiting._gh_json(repo, ["api", f"repos/{repo}/issues/{number}"])
    if not isinstance(data, dict):
        return None
    comments = waiting._gh_json(repo, ["api", f"repos/{repo}/issues/{number}/comments"])
    pr = data.get("pull_request")
    return {"state": str(data.get("state") or "").lower(),
            "labels": [l.get("name") for l in data.get("labels") or [] if isinstance(l, dict)],
            "is_pr": bool(pr), "merged": bool(isinstance(pr, dict) and pr.get("merged_at")),
            "comments": comments if isinstance(comments, list) else []}


def _target_dead(target) -> str | None:
    """Why this wait target can never release a waiter, or None (live, or unreadable)."""
    info = _target_info(target)
    if info is None:
        return None
    if info["state"] == "closed":
        if info["is_pr"] and not info["merged"]:
            return "a closed-unmerged PR"
        return None
    if STATE_NEEDS_HUMAN in info["labels"] and not is_decision(info["comments"]):
        return "a bare `needs-human` item (no question and options)"
    return None


def stuck_waits_and_parks(repo: str) -> list[str]:
    lines: list[str] = []
    for row in _list_items(repo, STATE_WAITING):
        rec = waiting.record_from_comments(row.get("comments"))
        if not rec or not rec.get("targets"):
            continue
        if any(rec.get(k) for k in ("events", "checks", "core_wait", "recheck_at")):
            continue  # an event, a check or a timed wait can still flip
        why = [_target_dead(t) for t in rec["targets"]]
        if all(why):
            names = ", ".join(f"{t[0]}#{t[1]} ({w})" for t, w in zip(rec["targets"], why))
            lines.append(f"- {repo}#{row['number']} -- `waiting` on conditions that can never flip: {names}")
    for row in _list_items(repo, STATE_NEEDS_HUMAN):
        if not is_decision(row.get("comments")):
            lines.append(f"- {repo}#{row['number']} -- `needs-human` but not a DECISION (no question and options)")
    return lines


def queue_oldest_age_seconds(now: float | None = None) -> float | None:
    """The queue's ApproximateAgeOfOldestMessage over the last 10 minutes (its maximum), from CloudWatch;
    None when the event source is not SQS, QUEUE_URL is unset or the metric cannot be read."""
    import os
    from datetime import timedelta

    url = os.environ.get("QUEUE_URL")
    if not url or config.get().event_source != "sqs":
        return None
    try:
        import boto3

        end = datetime.fromtimestamp(time.time() if now is None else now, tz=timezone.utc)
        points = boto3.client("cloudwatch").get_metric_statistics(
            Namespace="AWS/SQS", MetricName="ApproximateAgeOfOldestMessage",
            Dimensions=[{"Name": "QueueName", "Value": url.rstrip("/").rsplit("/", 1)[-1]}],
            StartTime=end - timedelta(minutes=10), EndTime=end, Period=60, Statistics=["Maximum"],
        ).get("Datapoints") or []
        return max((float(p["Maximum"]) for p in points), default=None)
    except Exception as e:  # noqa: BLE001
        log(f"liveness: queue age unreadable: {e!r}")
        return None


def find_stuck(repos, now: float | None = None) -> list[str]:
    """One line per stuck item: `- owner/repo#N -- reason`. Never raises."""
    now = time.time() if now is None else now
    lines: list[str] = []
    enabled = {r.lower(): r for r in repos}
    for repo in sorted(repos):
        try:
            if not repo_at_capacity(repo):  # at the cap (or unreadable) a ready issue is only queued
                for row in _list(repo, STATE_READY):
                    age = _age(row.get("updatedAt"), now)
                    if age is not None and age > READY_UNCLAIMED_SECONDS:
                        lines.append(f"- {repo}#{row['number']} -- `ready` and unclaimed for {_hours(age)} "
                                     f"while the repo is below its in-progress cap")
            for row in _list_prs(repo):
                labels = {l.get("name") for l in row.get("labels") or []}
                age = _age(row.get("updatedAt"), now)
                if (is_fleet_actor(row.get("author"), fleet_bot_login(repo)) and not labels & RECOGNISED_STATE_LABELS
                        and lease.held_since(lease.pr_lease(repo, int(row["number"]))) is None
                        and age is not None and age > PR_NO_STATE_SECONDS):
                    lines.append(f"- {repo}#{row['number']} -- open fleet PR with no state label, no lease and "
                                 f"no event for {_hours(age)}")
            lines.extend(stuck_waits_and_parks(repo))
        except Exception as e:  # noqa: BLE001
            log(f"liveness: scan of {repo} failed: {e!r}")
    try:
        for name in lease.held_names("issue-"):
            m = _LEASE_RE.match(name)
            since = lease.held_since(name)
            if not m or since is None:
                continue
            repo = enabled.get(f"{m.group(1)}/{m.group(2)}".lower())
            if repo is not None and now - since > CLAIM_HELD_SECONDS:
                lines.append(f"- {repo}#{m.group(3)} -- claim (lease) held for {_hours(now - since)}")
    except Exception as e:  # noqa: BLE001
        log(f"liveness: lease scan failed: {e!r}")
    try:
        age = queue_oldest_age_seconds(now)
        if age is not None and age > QUEUE_AGE_SECONDS:
            lines.append(f"- queue -- oldest message is {age / 60:.0f} min old (intake is behind)")
    except Exception as e:  # noqa: BLE001
        log(f"liveness: queue age check failed: {e!r}")
    return lines


def format_report(lines: list[str]) -> str:
    return ("Stuck items found by the fleet's liveness scan (one line per item, with the reason). "
            "This is a report, not work: it is never `ready` and nothing is dispatched for it. It is "
            "edited in place on every scan and closes itself when nothing is stuck.\n\n"
            + "\n".join(lines) + f"\n\n(via {PRODUCT_NAME})")


def _edit(number: int, args: list[str]) -> bool:
    repo = capability_gap.FLEET_REPO
    return subprocess.run(["gh", "issue", *args, str(number), "--repo", repo], env=env_for(repo),
                          capture_output=True, text=True).returncode == 0


def scan(repos=None, now: float | None = None) -> str:
    """One liveness scan: files or edits the one "Fleet liveness" issue, or closes it when nothing is
    stuck. Returns an outcome string; never raises."""
    try:
        repos = sorted(load_enabled_repos()) if repos is None else list(repos)
        lines = find_stuck(repos, now)
        existing = None
        for issue in capability_gap.list_open_issues() or []:
            if issue.get("title") == TITLE:
                existing = int(issue["number"])
        if not lines:
            if existing is None:
                return "nothing stuck"
            _edit(existing, ["close", "--comment", f"A liveness scan found nothing stuck.\n\n(via {PRODUCT_NAME})"])
            return f"nothing stuck, closed #{existing}"
        body = format_report(lines)
        number = capability_gap.file_capability_gap(TITLE, body, comment_existing=False)
        if number is None:
            return "could not file the liveness report"
        if existing is not None:
            _edit(number, ["edit", "--body", body])
        return f"{len(lines)} stuck, reported in #{number}"
    except Exception as e:  # noqa: BLE001
        log(f"liveness: scan failed: {e!r}")
        return f"scan failed: {e!r}"
