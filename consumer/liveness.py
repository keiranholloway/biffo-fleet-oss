"""The liveness alarm (ADR-0020 path 8): a stuck item is found by the fleet, not by a person.

`scan()` runs from the poller's one 15-minute timer, next to waiting.check_pass(). In every enabled repo
it looks for:

* an issue `ready` and unclaimed for over READY_UNCLAIMED_SECONDS while the repo is below its
  in-progress cap;
* a claim (an issue lease) held for over CLAIM_HELD_SECONDS;
* an in-progress issue with no lease holder, claimed over `[agents] claim_grace_minutes` ago: it is also
  released to `ready`, as startup does (poll.release_unheld_claim());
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
With no `[repos] fleet`, there is one such issue per enabled repo, listing only that repo's items (another
repo's name is redacted: one may be public and another private); install-wide lines (the queue, a lost
login) go in reports.install_repo()'s.
A `needs-human` item that is a DECISION is never reported (it waits on the owner). The interval and the thresholds are
constants, not knobs.
"""
from __future__ import annotations
from consumer.branding import PRODUCT_NAME

import json
import re
import subprocess
import threading
import time
from datetime import datetime, timezone

from consumer import capability_gap, config, intake, lease, reports, usage_limit
from consumer.credentials import env_for
from consumer import waiting
from consumer.issue_state import (
    IN_PROGRESS_LABELS, RECOGNISED_STATE_LABELS, STATE_NEEDS_HUMAN, STATE_READY, STATE_WAITING, in_progress_count,
    max_in_progress_per_repo,
)
from consumer.model_state import _is_decision_ask
from consumer.owner_comments import fleet_bot_login, is_fleet_actor, trusted_comments, with_comments
from consumer.reads import COULD_NOT_READ
from consumer.repos import load_enabled_repos

CHECK_PASS_INTERVAL_SECONDS = 15 * 60
READY_UNCLAIMED_SECONDS = 30 * 60
CLAIM_HELD_SECONDS = 3 * 60 * 60
PR_NO_STATE_SECONDS = 2 * 60 * 60
QUEUE_AGE_SECONDS = 5 * 60
TITLE = "Fleet liveness"
_LEASE_RE = re.compile(r"^issue-(.+?)__(.+)#(\d+)$")
_REF_RE = re.compile(r"(?<![\w./-])([\w.-]+/[\w.-]+)#\d+")
_local = threading.local()  # the scan in progress on this thread: what it could not read


def log(msg: str) -> None:
    print(msg, flush=True)


def is_liveness_issue(repo_full_name: str, title: str | None) -> bool:
    return reports.holds_reports(repo_full_name) and (title or "").strip() == TITLE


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


def _note_unread(repo: str, what: str) -> None:
    """A read of the scan failed: it is logged, and noted for the report (find_stuck()), because a scan that could not
    read a repo has not found it clear."""
    log(f"liveness: could not read {what} of {repo}: not scanned")
    unread = getattr(_local, "unread", None)
    if unread is not None and f"{repo} ({what})" not in unread:
        unread.append(f"{repo} ({what})")


def _gh_list(repo: str, args: list[str]):
    """`gh <args>` as a list of rows; COULD_NOT_READ when it fails or does not answer with one (never an empty list)."""
    try:
        result = subprocess.run(["gh", *args], env=env_for(repo), capture_output=True, text=True)
    except (OSError, RuntimeError):  # gh could not be run, or there is no token for the repo
        return COULD_NOT_READ
    if result.returncode != 0:
        return COULD_NOT_READ
    try:
        rows = json.loads(result.stdout)
    except json.JSONDecodeError:
        return COULD_NOT_READ
    return rows if isinstance(rows, list) else COULD_NOT_READ


def _list(repo: str, label: str):
    """The repo's open issues with `label`; COULD_NOT_READ when they cannot be listed (never "none")."""
    return _gh_list(repo, ["issue", "list", "--repo", repo, "--state", "open", "--label", label, "--limit", "200",
                           "--json", "number,title,body,updatedAt"])


def _list_prs(repo: str):
    """The repo's open PRs; COULD_NOT_READ when they cannot be listed (never "none")."""
    return _gh_list(repo, ["pr", "list", "--repo", repo, "--state", "open", "--limit", "200",
                           "--json", "number,updatedAt,labels,author"])


def _list_items(repo: str, label: str) -> list[dict]:
    """Open issues and PRs of `repo` with `label`: {number, comments}. A list or an item's comments that cannot be
    read leaves that part out and is noted (_note_unread), so the scan does not report the repo clear."""
    out: list[dict] = []
    for kind in ("issue", "pr"):
        rows = _gh_list(repo, [kind, "list", "--repo", repo, "--state", "open", "--label", label, "--limit", "200",
                               "--json", "number,labels,author" if kind == "pr" else "number,labels,title,body"])
        if rows is COULD_NOT_READ:
            _note_unread(repo, f"its `{label}` {kind}s")
            continue
        read = with_comments(repo, [r for r in rows if isinstance(r, dict) and (
            intake.may_work_pr(repo, int(r["number"]), r.get("author"), r.get("labels") or []) if kind == "pr"
            else intake.may_work_issue(repo, int(r["number"]), r.get("labels") or [])) is True])
        if any(r["comments"] is None for r in read):
            _note_unread(repo, f"the comments of some `{label}` {kind}s")
        out.extend(r for r in read if r["comments"] is not None)
    return out


def is_decision(comments) -> bool:
    """True when a comment is a DECISION ask (a question with options) rather than a bare park: one the fleet
    wrote, or an epic plan an owner/maintainer posted."""
    from consumer.epic import PLAN_COMMENT_MARKER  # lazy: epic imports the dispatch pipeline

    for c in trusted_comments(comments, owners=True):
        from consumer.decision_options import strip_action

        body = c.get("body") or ""
        first = next((l for l in strip_action(body).splitlines() if l.strip()), "")
        if not trusted_comments([c]):
            if first.lower().lstrip("#*_ ").startswith(PLAN_COMMENT_MARKER.lower()):
                return True
            continue
        if _is_decision_ask(first) or "DECISION for the owner" in body or "Reserved-decision options proposed" in body:
            return True
    return False


def _target_info(target) -> dict | None:
    """{state, labels, is_pr, fault, merged, comments} of a wait target; None when unreadable. `comments` is
    COULD_NOT_READ when they alone could not be read (never "none")."""
    repo, number = target
    data = waiting._gh_json(repo, ["api", f"repos/{repo}/issues/{number}"])
    if not isinstance(data, dict):
        return None
    comments = waiting._gh_json(repo, ["api", f"repos/{repo}/issues/{number}/comments"])
    pr = data.get("pull_request")
    return {"state": str(data.get("state") or "").lower(),
            "labels": [l.get("name") for l in data.get("labels") or [] if isinstance(l, dict)],
            "is_pr": bool(pr), "fault": capability_gap.is_fault_row(repo, data),
            "merged": bool(isinstance(pr, dict) and pr.get("merged_at")),
            "comments": comments if isinstance(comments, list) else COULD_NOT_READ}


def _target_dead(target) -> str | None:
    """Why this wait target can never release a waiter, or None (live; or unreadable, which is noted)."""
    info = _target_info(target)
    if info is None:  # not "live": the scan does not report the repo clear
        _note_unread(target[0], f"the wait target #{target[1]}")
        return None
    if info["state"] == "closed":
        if info["is_pr"] and not info["merged"]:
            return "a closed-unmerged PR"
        return None
    if STATE_NEEDS_HUMAN not in info["labels"] or info.get("fault"):
        return None
    if info["comments"] is COULD_NOT_READ:  # not "no question": the scan does not report the repo clear
        _note_unread(target[0], f"the comments of the wait target #{target[1]}")
        return None
    if not is_decision(info["comments"]):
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
        if capability_gap.is_fault_row(repo, row):
            continue
        if not is_decision(row.get("comments")):
            lines.append(f"- {repo}#{row['number']} -- `needs-human` but not a DECISION (no question and options)")
    return lines


def unheld_claims(repo: str, now: float) -> list[str]:
    """Releases each in-progress issue of `repo` that has no lease holder and was claimed (its lease last taken; with
    no lease file, the issue last updated) longer ago than the grace period, and returns one line for each."""
    from consumer import poll  # lazy: poll imports this module

    grace = config.get().claim_grace_minutes * 60
    lines: list[str] = []
    for label in sorted(IN_PROGRESS_LABELS):
        rows = _list(repo, label)
        if rows is COULD_NOT_READ:
            _note_unread(repo, f"its `{label}` issues")
            continue
        for row in rows:
            number = int(row["number"])
            name = lease.issue_lease(repo, number)
            if lease.held_since(name) is not None:
                continue
            taken = lease.taken_at(name)
            age = _age(row.get("updatedAt") if taken is None else taken, now)
            if age is None or age <= grace:
                continue
            found = f"claimed {age / 60:.0f} minutes ago with no holder"
            try:
                allowed = intake.may_work_issue(repo, number)
                if allowed is False:  # not the fleet's to write, as at startup
                    continue
                released = None if allowed is not True else poll.release_unheld_claim(
                    repo, number, "liveness scan", f"liveness scan -- {repo}#{number} {found}, releasing",
                    f"The liveness scan found this issue {found}. Re-queued as `ready`; it will be claimed again.",
                    claimed_at=now - age)  # kept if the release fails, so the next scan still finds it
            except Exception as e:  # noqa: BLE001
                log(f"liveness: could not release {repo}#{number}: {e!r}")
                released = None
            if released is not False:
                lines.append(f"- {repo}#{number} -- {found}, "
                             + ("released to `ready`" if released else "could not be released"))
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


def find_stuck(repos, now: float | None = None, unread: list[str] | None = None) -> list[str]:
    """One line per stuck item: `- owner/repo#N -- reason`. Never raises. A repo, list or comment thread that could
    not be read is appended to `unread` (when given): a scan that read nothing of a repo found nothing stuck in it
    only in the sense that it did not look."""
    now = time.time() if now is None else now
    logged_out = usage_limit.login_lost_line()
    lines: list[str] = [logged_out] if logged_out else []
    _local.unread = unread if unread is not None else []
    try:
        return _find_stuck(repos, now, lines)
    finally:
        _local.unread = None


def _find_stuck(repos, now: float, lines: list[str]) -> list[str]:
    enabled = {r.lower(): r for r in repos}
    for repo in sorted(repos):
        try:
            running = in_progress_count(repo)
            if running is None:  # not "at the cap": whether a ready issue should have been claimed is unknown
                _note_unread(repo, "its in-progress count")
            elif running < max_in_progress_per_repo():  # at the cap a ready issue is only queued
                ready = _list(repo, STATE_READY)
                if ready is COULD_NOT_READ:
                    _note_unread(repo, "its `ready` issues")
                for row in [] if ready is COULD_NOT_READ else ready:
                    if capability_gap.is_fault_row(repo, row):
                        continue
                    age = _age(row.get("updatedAt"), now)
                    if age is not None and age > READY_UNCLAIMED_SECONDS:
                        lines.append(f"- {repo}#{row['number']} -- `ready` and unclaimed for {_hours(age)} "
                                     f"while the repo is below its in-progress cap")
            prs = _list_prs(repo)
            if prs is COULD_NOT_READ:
                _note_unread(repo, "its open PRs")
            for row in [] if prs is COULD_NOT_READ else prs:
                labels = {l.get("name") for l in row.get("labels") or []}
                age = _age(row.get("updatedAt"), now)
                if (is_fleet_actor(row.get("author"), fleet_bot_login(repo)) and not labels & RECOGNISED_STATE_LABELS
                        and lease.held_since(lease.pr_lease(repo, int(row["number"]))) is None
                        and age is not None and age > PR_NO_STATE_SECONDS):
                    lines.append(f"- {repo}#{row['number']} -- open fleet PR with no state label, no lease and "
                                 f"no event for {_hours(age)}")
            if running:  # None (unreadable) is already noted as not scanned
                lines.extend(unheld_claims(repo, now))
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


def format_report(lines: list[str], unread: list[str] | None = None) -> str:
    not_scanned = ("\n\nNot scanned (a read failed, so these may hold more stuck items than the lines above): "
                   + "; ".join(unread)) if unread else ""
    return ("Stuck items found by the fleet's liveness scan (one line per item, with the reason). "
            "This is a report, not work: it is never `ready` and nothing is dispatched for it. It is "
            "edited in place on every scan and closes itself when nothing is stuck.\n\n"
            + "\n".join(lines) + not_scanned + f"\n\n(via {PRODUCT_NAME})")


def _edit(repo: str, number: int, args: list[str]) -> bool:
    return subprocess.run(["gh", "issue", *args, str(number), "--repo", repo], env=env_for(repo),
                          capture_output=True, text=True).returncode == 0


def _report(repo: str, lines: list[str], unread: list[str]) -> str:
    """Files, edits or closes the one report in `repo`. Lines that cannot be written are logged."""
    written = False
    try:
        existing = None
        listing = capability_gap.list_open_issues(repo)
        if listing is None:  # not "no report open"
            log("liveness: could not read the open issues: whether a report is open is unknown")
            if not lines:
                return "nothing stuck in what could be read; the open report could not be looked up"
        for issue in listing or []:
            # an unlabelled issue with this title is someone else's: never taken as the report, so never written to
            if issue.get("title") == TITLE and intake.may_reuse(
                    repo, int(issue["number"]), issue.get("labels") or []) is True:
                existing = int(issue["number"])
        if not lines:
            if unread:  # not "nothing stuck": what could not be read is not known to be clear, so the report stays open
                return (f"nothing stuck in what could be read; the report is not closed ({'; '.join(unread)} "
                        "could not be scanned)" if existing is not None else
                        f"nothing stuck in what could be read ({'; '.join(unread)} could not be scanned)")
            if existing is None:
                return "nothing stuck"
            _edit(repo, existing,
                  ["close", "--comment", f"A liveness scan found nothing stuck.\n\n(via {PRODUCT_NAME})"])
            return f"nothing stuck, closed #{existing}"
        body = format_report(lines, unread)
        number = capability_gap.file_capability_gap(TITLE, body, comment_existing=False, repo=repo)
        if number is None:
            return "could not file the liveness report"
        written = not (existing is not None or listing is None) or _edit(repo, number, ["edit", "--body", body])
        return f"{len(lines)} stuck, reported in #{number}"
    finally:
        if lines and not written:
            log("liveness: the report could not be written; stuck:\n" + "\n".join(lines))


def _only(repo: str, text: str) -> str:
    """`text` without the name of any other repo."""
    return _REF_RE.sub(lambda m: m.group(0) if m.group(1).lower() == repo.lower() else "another repo's item", text)


def _scan_per_repo(repos: list[str], now: float | None) -> str:
    """With no fleet repo: each enabled repo gets the report of its own items."""
    install = reports.install_repo()
    outcomes: list[str] = []
    for repo in repos:
        try:
            unread: list[str] = []
            found = find_stuck([repo], now, unread)
            lines = [_only(repo, line) for line in found if line.startswith(f"- {repo}#")
                     or (repo == install and not _REF_RE.match(line, 2))]
            mine = [_only(repo, u) if u.startswith(f"{repo} (") else "something this repo's items wait on"
                    for u in unread]
            outcomes.append(f"{repo}: {_report(repo, lines, mine)}")
        except Exception as e:  # noqa: BLE001 -- one repo's failure never costs another its report
            log(f"liveness: scan of {repo} failed: {e!r}")
            outcomes.append(f"{repo}: scan failed: {e!r}")
    return "; ".join(outcomes) or "no repo is enabled"


def scan(repos=None, now: float | None = None) -> str:
    """One liveness scan: files or edits the "Fleet liveness" issue (one in the fleet repo; with none set, one
    per enabled repo), or closes it when nothing is stuck. Returns an outcome string; never raises."""
    try:
        repos = sorted(load_enabled_repos()) if repos is None else list(repos)
        if not capability_gap.FLEET_REPO:
            return _scan_per_repo(repos, now)
        unread: list[str] = []
        lines = find_stuck(repos, now, unread)
        return _report(capability_gap.FLEET_REPO, lines, unread)
    except Exception as e:  # noqa: BLE001
        log(f"liveness: scan failed: {e!r}")
        return f"scan failed: {e!r}"
