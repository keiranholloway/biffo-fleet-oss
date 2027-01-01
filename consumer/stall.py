"""Stalled wait chains: a root that has made no progress for STALL_ESCALATE_SECONDS is re-assessed (ADR-0020 A4).

Every check pass (waiting.check_pass) follows each open `waiting` item's item conditions to its root: the first
item that is not itself waiting on another `waiting` item (a check a root holds is escalated through the item that
holds it). A root's last progress is the newest of its fleet-record `attempts[].at`, its newest state (label)
change, a change of a root check's evidence string (recorded in the record's `stall` field; the same "absent"
evidence again is not progress), and the owner's `Keep waiting 48h` (an answer given under the withdrawn options).
Past the limit the fleet re-assesses the root and hands nothing over:
  (a) impossible under A2 (a target closed as not planned or gone, a check that can never be met): the A1.3
      `Redesign` / `Close` decision, with a Stalled comment; the items behind it stay `waiting` and move when it does;
  (b) possible and nothing is working on it (its conditions are met or closed: released; a `ready` target:
      dispatched): the fleet acts on the root;
  (c) external: it stays `waiting` and is marked `stall.shown_at` for the dashboard's stalled-chain view.
A root that is `ready`, `fleet-in-progress`, or a timed re-check still inside its window is never re-assessed.
"""
from __future__ import annotations

import functools
import time

from consumer import bounds, intake, pool
from consumer.branding import PRODUCT_NAME
from consumer.owner_comments import with_comments

# The owner's answers already given under the withdrawn 48-hour options keep working (poll._stalled_choice).
# Nothing posts these options any more (ADR-0020 Amendment 1, A4).
CLOSE_OPTION = "Close as not needed"
KEEP_OPTION = "Keep waiting 48h"
_SKIP_LABELS = {"fleet-in-progress", "ready"}


def log(msg: str) -> None:
    print(msg, flush=True)


def limit() -> int:
    """STALL_ESCALATE_SECONDS, read through the bounds loader (never hard-coded here)."""
    try:
        return int(bounds.load_manifest(bounds.REPO_ROOT)["STALL_ESCALATE_SECONDS"])
    except (OSError, ValueError, KeyError, TypeError):
        return bounds.DEFAULT_NUMERIC["STALL_ESCALATE_SECONDS"]


def _key(repo: str, number: int) -> tuple[str, int]:
    return (repo.lower(), int(number))


def _fmt_age(seconds: float) -> str:
    hours = int(seconds // 3600)
    return f"{hours}h"


def _evidence(check) -> str | None:
    """The check's current evidence string, or None when it cannot be read."""
    try:
        from consumer import checks as checks_module

        primitive, args = check
        if not bounds.is_allowed("check_primitives", primitive):
            return None
        result = getattr(checks_module, primitive)(*args)
        return str(result.get("evidence", "")) if isinstance(result, dict) else None
    except Exception as e:  # noqa: BLE001
        log(f"stall: evidence of {check} unreadable: {e!r}")
        return None


def _state_changed_at(repo: str, number: int) -> float | None:
    """Epoch seconds of the newest label change on the issue, or None when unreadable."""
    from datetime import datetime

    from consumer import waiting

    result = waiting._gh(repo, ["api", "--paginate", f"repos/{repo}/issues/{number}/events", "--jq",
                                '.[] | select(.event=="labeled" or .event=="unlabeled") | .created_at'])
    if result is None or result.returncode != 0:
        return None
    best = None
    for line in result.stdout.split():
        try:
            when = datetime.fromisoformat(line.strip().strip('"').replace("Z", "+00:00")).timestamp()
        except ValueError:
            continue
        best = when if best is None else max(best, when)
    return best


def _attempt_times(rec: dict) -> list[float]:
    from consumer import budget

    out = []
    for a in rec.get("attempts") or []:
        when = budget._parse(a.get("at"))
        if when is not None:
            out.append(when.timestamp())
    return out


def _load(repos: list[str]) -> dict:
    """{(repo, number): {repo, number, labels, rec}} of every open `waiting` issue in the enabled repos."""
    from consumer import waiting

    nodes: dict = {}
    for repo in repos:
        rows = waiting._gh_json(repo, ["issue", "list", "--repo", repo, "--state", "open", "--label", "waiting",
                                       "--limit", "200", "--json", "number,labels"])
        for row in with_comments(repo, rows):
            rec = waiting.record_from_comments(row.get("comments")) or {}
            labels = {l.get("name") for l in row.get("labels") or [] if isinstance(l, dict)}
            nodes[_key(repo, row["number"])] = {"repo": repo, "number": int(row["number"]), "labels": labels,
                                                "rec": rec}
    return nodes


def roots(nodes: dict, parked: frozenset | set = frozenset()) -> dict:
    """{root key: set of waiting node keys behind it}. A node is a root when none of its item conditions is
    another waiting node; one that waits on several has several roots."""
    out: dict = {}

    def walk(start, key, seen):
        if any(_key(*t) in parked for t in nodes[key]["rec"].get("targets", [])):
            return  # behind an open needs-human blocker: its decision is the one shown
        deps = [_key(*t) for t in nodes[key]["rec"].get("targets", []) if _key(*t) in nodes and _key(*t) != key]
        if not deps:
            out.setdefault(key, set())
            if start != key:
                out[key].add(start)
            return
        for d in deps:
            if d not in seen:
                walk(start, d, seen | {d})
        # a cycle with no way out: nothing to escalate by chain walking

    for key in nodes:
        walk(key, key, {key})
    return out


def last_progress(node: dict, evidence: dict[str, str]) -> tuple[float | None, dict | None]:
    """(epoch of the root's last progress or None when unknown, the `stall` record to write or None)."""
    rec = node["rec"]
    stall = dict(rec.get("stall") or {})
    times = _attempt_times(rec)
    changed = _state_changed_at(node["repo"], node["number"])
    if changed is None:
        return None, None
    times.append(changed)
    for k in ("changed_at", "kept_at", "dispatched_at"):
        if isinstance(stall.get(k), (int, float)):
            times.append(float(stall[k]))
    write = None
    old = stall.get("evidence")
    if evidence and evidence != old:
        write = dict(stall)
        write["evidence"] = evidence
        if isinstance(old, dict) and old:  # first sight is a baseline, not progress
            write["changed_at"] = time.time()
            times.append(write["changed_at"])
    return max(times), write


def _parked_targets(nodes: dict) -> set:
    """Keys of the open `needs-human` issues that some waiting node's item condition names. A target that could not be
    read is never "not parked" (its waiter would be escalated with a second decision over a parked blocker): it counts
    as parked for this pass, so that waiter is skipped and the next pass reads it again."""
    from consumer import waiting

    seen: dict = {}
    for node in nodes.values():
        for t in node["rec"].get("targets", []):
            k = _key(*t)
            if k in nodes or k in seen:
                continue
            view = waiting._gh_json(k[0], ["issue", "view", str(k[1]), "--repo", k[0], "--json", "state,labels"])
            if view is None:
                log(f"stall: {k[0]}#{k[1]} could not be read: its waiters are skipped this pass")
                seen[k] = True
                continue
            seen[k] = isinstance(view, dict) and str(view.get("state", "")).upper() == "OPEN" and any(
                isinstance(l, dict) and l.get("name") == "needs-human" for l in view.get("labels") or [])
    return {k for k, v in seen.items() if v}


def _comment(node: dict, behind: int, evidence: dict[str, str], age: float, why: str) -> str:
    """The facts of an impossible stalled wait; waiting._park adds the A1.3 question (Redesign / Close)."""
    from datetime import datetime, timezone

    from consumer import waiting
    from consumer.decision import DECISION_COMMENT_MARKER

    rec = node["rec"]
    waits = [waiting._fmt(t) for t in rec.get("targets", [])] + [
        waiting._check_condition(c) for c in rec.get("checks") or []]
    since = datetime.fromtimestamp(time.time() - age, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [f"{DECISION_COMMENT_MARKER} -- labelled needs-human; this needs your decision.", "",
             "**Stalled**",
             f"- Waiting on: {', '.join(waits) or 'nothing recorded'}",
             f"- Why it can never be met: {why}",
             f"- No progress since: {since} ({_fmt_age(age)})",
             f"- Current evidence: {'; '.join(evidence.values()) or 'none (the wait is on an item)'}",
             f"- Items waiting behind it: {behind}"]
    return "\n".join(lines)


def _target_info(target) -> dict | str | None:
    """{state, labels, is_pr, not_planned} of an item target, NOT_FOUND when it cannot exist,
    COULD_NOT_READ when unreadable."""
    from consumer import waiting

    info = waiting.read_target(target)
    if not isinstance(info, dict):
        return info
    out = dict(info)
    out["not_planned"] = False
    if info.get("state") == "closed":
        data = waiting._gh_json(target[0], ["api", f"repos/{target[0]}/issues/{target[1]}"])
        out["not_planned"] = isinstance(data, dict) and data.get("state_reason") == "not_planned"
    return out


def _dispatch_ready(target) -> bool:
    """Dispatch the `ready` root itself (the poller's own claim guard decides whether it runs)."""
    from consumer import poll

    poll.dispatch_ready(target[0], target[1])
    return True


def _failure_tracked(node: dict, check) -> bool:
    """The failed check is a deploy wait's, and an open issue is on that failed deploy (or it could not be read
    whether one is): a later deploy still meets it."""
    from consumer import deploy_gate
    from consumer.transition import Item

    return (check[0] == "delivered" and deploy_gate.parse_wait_reason(node["rec"].get("reason")) is not None
            and deploy_gate.tracked_by(Item(node["repo"], node["number"]), *check[1]) != "")


def assess(node: dict) -> tuple[str, str]:
    """A4's re-assessment of one stalled root: ("impossible", why) | ("met", ...) | ("dispatch", ref, target) |
    ("external", ...). Only impossibility needs a person; an unreadable condition is not impossible."""
    from consumer import waiting
    from consumer.waiting import FAILED, NOT_FOUND

    rec = node["rec"]
    ready = None
    met = True
    for t in rec.get("targets", []):
        info = _target_info(t)
        if info == NOT_FOUND:
            return "impossible", f"{waiting._fmt(t)} no longer exists"
        if not isinstance(info, dict):
            met = False
            continue
        if info["state"] == "closed":
            if info.get("not_planned"):
                return "impossible", f"{waiting._fmt(t)} was closed as not planned"
            continue
        met = False
        labels = set(info.get("labels") or [])
        if "ready" in labels and "fleet-in-progress" not in labels and ready is None:
            ready = t
    for c in rec.get("checks") or []:
        state = waiting.check_met(c)
        if state == FAILED and not _failure_tracked(node, c):
            return "impossible", f"{waiting._check_condition(c)} can no longer be met"
        if state is not True:
            met = False
    if ready is not None:
        return "dispatch", waiting._fmt(ready), ready
    if met and (rec.get("targets") or rec.get("checks")):
        return "met", "all its conditions are met"
    return "external", "waiting on something outside the fleet"


def escalate_stalled(repos: list[str]) -> list[str]:
    """One pass over the enabled repos: re-assesses each stalled root (A4). Returns one line per action taken."""
    from consumer import waiting
    from consumer.transition import Item

    out: list[str] = []
    nodes = _load(repos)
    max_age = limit()
    for key, behind in sorted(roots(nodes, _parked_targets(nodes)).items()):
        node = nodes[key]
        if intake.may_work_issue(node["repo"], node["number"], node["labels"]) is not True:
            continue
        rec = node["rec"]
        conditions = rec.get("targets") or rec.get("checks") or rec.get("events") or rec.get("recheck_at")
        if not conditions or node["labels"] & _SKIP_LABELS:
            continue
        due = rec.get("recheck_at")
        if due and time.time() < due:
            continue
        item = Item(node["repo"], node["number"])
        evidence = {waiting._check_condition(c): ev for c in rec.get("checks") or []
                    if (ev := _evidence(c)) is not None}
        progress, write = last_progress(node, evidence)
        recorded = rec.get("stall")  # what the record holds
        if write is not None:
            if waiting.update_record(item, stall=write):  # unwritten, the next pass computes it again
                recorded = write
            rec["stall"] = write
        if progress is None:
            continue
        age = time.time() - progress
        if age < max_age:
            continue
        verdict = assess(node)
        stall = dict(rec.get("stall") or {})
        ref = f"{node['repo']}#{node['number']}"
        if verdict[0] == "impossible":
            # Marked after the park: writing `needs-human` supersedes any earlier marker (waiting.supersede_stall).
            if waiting._park(item, _comment(node, len(behind), evidence, age, verdict[1])):
                stall["escalated_at"] = time.time()
                waiting.keep_record(item, expect={"stall": recorded}, stall=stall)
            line = f"{ref}: stalled {_fmt_age(age)}, {verdict[1]}: decision (Redesign / Close), {len(behind)} behind it"
        elif verdict[0] == "met":
            outcome, unread = pool.skip_unread(functools.partial(waiting.recheck, item))
            if unread is not None:
                outcome = f"deferred, retried on the next pass ({unread})"
            line = f"{ref}: stalled {_fmt_age(age)} but {verdict[1]}: {outcome}"
        elif verdict[0] == "dispatch":
            stall["dispatched_at"] = time.time()
            if not waiting.update_record(item, stall=stall):
                log(f"stall: {ref}: its dispatch could not be recorded: not dispatched, looked at on the next pass")
                continue
            _dispatch_ready(verdict[2])
            line = f"{ref}: stalled {_fmt_age(age)} behind ready {verdict[1]}: dispatched it"
        else:
            if not stall.get("shown_at"):
                stall["shown_at"] = time.time()
                waiting.update_record(item, stall=stall)
                log(f"stall: {ref}: stalled {_fmt_age(age)}, {verdict[1]}: stays waiting, shown on the dashboard")
            continue
        log(f"stall: {line}")
        out.append(line)
    return out


def escalated(rec: dict | None) -> bool:
    return bool(((rec or {}).get("stall") or {}).get("escalated_at"))


def keep_waiting(item) -> bool:
    """The owner chose `Keep waiting 48h`: the clock resets once (recorded) and the root returns to `waiting`
    on the conditions its record still carries."""
    from consumer import waiting
    from consumer.issue_state import STATE_WAITING
    from consumer.transition import transition

    comment_id, rec = waiting.find_record(item)
    if comment_id is waiting.COULD_NOT_READ:
        return False
    stall = dict((rec or {}).get("stall") or {})
    stall.pop("escalated_at", None)
    stall["kept_at"] = time.time()
    stall["kept"] = int(stall.get("kept") or 0) + 1
    if not waiting.update_record(item, stall=stall):
        return False
    waiting._ensure_waiting_label(item.repo)
    return bool(transition(item, STATE_WAITING))


def close_not_needed(item) -> bool:
    """The owner chose `Close as not needed`: the root closes, so the items behind it are released."""
    from consumer import waiting
    from consumer.credentials import env_for

    waiting.update_record(item, stall=None)
    result = waiting._run(["gh", "issue", "close", str(item.number), "--repo", item.repo, "--reason", "not planned",
                           "--comment", f"Closed as not needed: its wait stalled and the owner chose to close it.\n\n"
                                        f"(via {PRODUCT_NAME})"], env=env_for(item.repo))
    if result.returncode != 0:
        return False
    waiting.drop_closed_waits(item)  # this close does not go through transition()
    return True
