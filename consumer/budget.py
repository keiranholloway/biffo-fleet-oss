"""The recheck budget (ADR-0020 rule 3, "no loop without a budget"): `allow(repo, number, agent)`
is the one place that decides whether an issue (or, kind="pr", a PR) may be automatically dispatched
again. Every automatic dispatch point (claim_ready_issue, closure checks, waiting re-checks, a builder
or rebaser re-dispatch on a PR) calls it before starting an agent.

An attempt is one automatic dispatch of an agent on an issue or a PR, recorded as `{at, agent, outcome}`
in the `attempts` of the issue's one fleet-record comment (consumer/waiting.py), read and written
in place. allow() only checks the limit; the attempt is recorded when its agent actually starts
(pool.agent_slot), and its outcome is filled in by its route (routes.apply_route) or by returned(). A
dispatch deferred before its agent starts (a self-deploy drain, no /tmp headroom) records nothing, so nothing
needs refunding: per-cause refund hooks missed cases, and an item was parked "budget spent" by a
retry deferred by a drain. A run that started and was cut off (a restart, an OOM kill) is charged: a run that
kills its process every time is a loop like any other, and only the budget stops it. An attempt whose outcome was
routed as a fleet-detected environment fault (routes.apply_route with `fault=`) carries `fault: true` and is
not charged.
Progress resets the count: an owner comment, an owner edit of the body, an owner label change, a blocker the item
waited on resolving (a `progress` entry waiting._clear records in the attempts), or a merged PR naming the issue (on a PR: a new human push to its branch, a commit
no fleet login authored) -- attempts older than the latest such event do not count. The limit is `max_recheck_attempts` from fleet-bounds.yml. When it is spent the
dispatch is refused and the item goes to `needs-human` via the ("budget", "SPENT") route (escalate.fail), with
one comment listing the attempts; an item already at `needs-human` is refused silently.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone

from consumer import bounds
from consumer.credentials import env_for


def log(msg: str) -> None:
    print(msg, flush=True)


def limit() -> int:
    """max_recheck_attempts, read through the bounds loader (never hard-coded here)."""
    try:
        value = bounds.load_manifest(bounds.REPO_ROOT)["max_recheck_attempts"]
        return int(value)
    except (OSError, ValueError, KeyError, TypeError):
        return bounds.DEFAULT_NUMERIC["max_recheck_attempts"]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(value) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


# ------------------------------------------------------------------ progress

_GRAPHQL = """query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r){issue(number:$n){
userContentEdits(first:50){nodes{editor{login __typename} createdAt}}
timelineItems(last:100,itemTypes:[LABELED_EVENT,UNLABELED_EVENT]){nodes{
... on LabeledEvent{actor{login __typename} createdAt} ... on UnlabeledEvent{actor{login __typename} createdAt}}}}}}"""


def _gh_json(args: list[str], repo: str):
    from consumer.issue_state import _run

    try:
        result = _run(args, env=env_for(repo))
    except RuntimeError:
        return None
    if result.returncode != 0:
        return None
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return None


_PR_GRAPHQL = """query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r){pullRequest(number:$n){
userContentEdits(first:50){nodes{editor{login __typename} createdAt}}
timelineItems(last:100,itemTypes:[LABELED_EVENT,UNLABELED_EVENT]){nodes{
... on LabeledEvent{actor{login __typename} createdAt} ... on UnlabeledEvent{actor{login __typename} createdAt}}}
commits(last:50){nodes{commit{committedDate authors(first:5){nodes{name user{login databaseId}}}}}}}}}"""


def _human_push_times(pr: dict, bot: str | None) -> list[datetime | None]:
    """Commit times of the PR's commits that no fleet login authored (a human push). The query asks no
    `__typename` of a commit author: GraphQL types it `User` even for the App bot, whose login there is
    `<slug>[bot]`, which no user can register."""
    from consumer.owner_comments import is_fleet_actor

    times = []
    for node in ((pr.get("commits") or {}).get("nodes") or []):
        commit = (node or {}).get("commit") or {}
        authors = ((commit.get("authors") or {}).get("nodes") or [])
        # An author GitHub resolves to no account is known only by its git name.
        actors = [a.get("user") or {"login": a.get("name")} for a in authors if a]
        actors = [who for who in actors if who.get("login")]
        if actors and not any(is_fleet_actor(who, bot) for who in actors):
            times.append(_parse(commit.get("committedDate")))
    return times


def latest_progress(repo: str, number: int, kind: str = "issue") -> datetime | None:
    """Time of the latest progress event on the issue or PR, or None. Unreadable sources count as no
    progress (the budget then simply applies)."""
    from consumer.owner_comments import (
        fetch_raw_comments, fleet_bot_login, filter_owner_comments, is_fleet_actor,
    )

    bot = fleet_bot_login(repo)
    times: list[datetime] = []
    is_pr = kind == "pr"
    try:
        raw = fetch_raw_comments(repo, number)
    except RuntimeError:  # no token for the owner
        raw = None
    for c in filter_owner_comments(raw or [], bot):
        times.append(_parse(c.get("createdAt")))
    owner, _, name = repo.partition("/")
    data = _gh_json(["gh", "api", "graphql", "-f", f"query={_PR_GRAPHQL if is_pr else _GRAPHQL}", "-F", f"o={owner}",
                     "-F", f"r={name}", "-F", f"n={number}"], repo)
    issue = (((data or {}).get("data") or {}).get("repository") or {}).get("pullRequest" if is_pr else "issue") or {}
    if is_pr:
        times.extend(_human_push_times(issue, bot))
    for node in ((issue.get("userContentEdits") or {}).get("nodes") or []):
        if node and not is_fleet_actor(node.get("editor"), bot):
            times.append(_parse(node.get("createdAt")))
    for node in ((issue.get("timelineItems") or {}).get("nodes") or []):
        if node and (node.get("actor") or {}).get("login") and not is_fleet_actor(node["actor"], bot):
            times.append(_parse(node.get("createdAt")))
    prs = [] if is_pr else _gh_json(["gh", "pr", "list", "--repo", repo, "--state", "merged", "--search", f"#{number}",
                                      "--limit", "50", "--json", "title,body,mergedAt"], repo)
    pattern = re.compile(rf"(?<![\w/])#{number}\b")
    for pr in prs if isinstance(prs, list) else []:
        if pattern.search(f"{pr.get('title') or ''}\n{pr.get('body') or ''}"):
            times.append(_parse(pr.get("mergedAt")))
    times = [t for t in times if t is not None]
    return max(times) if times else None


# ------------------------------------------------------------------ the decision

# The attempt outcome of the startup release of an answered item (poll._release_answered_items). It marks the
# moment the fleet acts on the owner's answer: it is not an attempt, and attempts before it (the ones that
# ignored the answer) are not charged against the budget.
ANSWER_RELEASE = "startup release: owner answer not yet acted on"


# Agents of the earlier one-time startup passes, whose entries already sit in live records.
_RELEASE_AGENTS = ("runner-lost-release", "startup-release", "migration")
# Agents whose plain entries only mark a one-time startup pass: never an attempt, never counted, and (unlike a
# release) they do not reset the budget, so attempts before them stay chargeable.
UNCOUNTED_AGENTS = frozenset({"template-ownership-migration"})


# The agents whose runs do work on an item: only their attempts are charged against the budget. A triage run, a
# failed claim or any other bookkeeping entry is never an attempt.
COUNTED_AGENTS = frozenset({"implementer", "builder", "rebaser", "verifier", "closer"})


def is_release(attempt: dict) -> bool:
    """A startup release entry: it resets the budget (the attempts before it were spent under the fault the
    release undoes) and is never itself an attempt."""
    return (attempt.get("outcome") == ANSWER_RELEASE or bool(attempt.get("release"))
            or attempt.get("agent") in _RELEASE_AGENTS)


def _since_release(attempts: list[dict]) -> list[dict]:
    """The attempts that count: those after the newest release entry (the entry itself never counts), less the
    ones that ended in a fleet fault. Only entries of an agent that did work on the item are attempts."""
    last = max((i for i, a in enumerate(attempts) if is_release(a)), default=-1)
    return [a for a in attempts[last + 1:] if not is_release(a) and a.get("agent") in COUNTED_AGENTS
            and not a.get("fault") and not a.get("progress")]


def begin_release(item, key: str, agent: str = "release", legacy=None) -> bool:
    """Starts the one-time startup release `key` of `item`: records the entry that resets its budget (once) and
    returns True, or False when the release already finished (`legacy(attempt)` recognises one an earlier
    version recorded) or the record cannot be written. The release is finished only by finish_release(),
    after its dispatch returned a decision, so one the poller was stopped in the middle of runs again."""
    comment_id, rec, attempts = _load(item)
    if any(a.get("release") == key and a.get("done") for a in attempts):
        return False
    if legacy is not None and any(legacy(a) for a in attempts):
        return False
    if any(a.get("release") == key for a in attempts):
        return True
    attempts.append({"at": _now().isoformat(), "agent": agent, "outcome": ANSWER_RELEASE, "release": key})
    return _save(item, comment_id, rec, attempts)


def finish_release(item, key: str) -> None:
    comment_id, rec, attempts = _load(item)
    for a in attempts:
        if a.get("release") == key:
            a["done"] = True
    _save(item, comment_id, rec, attempts)


def _counted(attempts: list[dict], progress: datetime | None) -> list[dict]:
    if progress is None:
        return attempts
    return [a for a in attempts if (_parse(a.get("at")) or progress) > progress]


def format_spent_comment(attempts: list[dict], budget: int, kind: str = "issue") -> str:
    noun = "PR" if kind == "pr" else "issue"
    lines = "\n".join(
        f"- {a.get('at', '?')}: {a.get('agent', '?')} -- {a.get('outcome') or 'no outcome recorded'}"
        for a in attempts
    )
    return (
        f"The fleet has automatically run agents on this {noun} {len(attempts)} times (budget: {budget}) "
        f"with no progress in between:\n\n{lines}\n\n"
        "Further automatic runs are stopped. A comment, a body edit, a label change, "
        + ("or a push to the PR's branch" if kind == "pr" else "or a merged PR that names this issue")
        + " counts as progress and lets the fleet try again."
    )


def _escalate(repo: str, number: int, attempts: list[dict], budget: int, kind: str = "issue",
              agent: str = "") -> None:
    from consumer.issue_state import STATE_NEEDS_HUMAN, current_issue_labels
    if kind == "pr":
        from consumer.decide import current_labels as labels_of
    else:
        labels_of = current_issue_labels
    labels = labels_of(repo, number)
    if labels is not None and STATE_NEEDS_HUMAN in labels:
        log(f"budget: {repo}#{number} budget spent, already needs-human, refusing silently")
        return
    from consumer.routes import apply_route

    step = agent or next((a.get("agent") for a in reversed(attempts) if a.get("agent")), "budget")
    apply_route("budget", "SPENT", repo, number, item_kind=kind,
                cause=f"{step}: {_last_failure(repo, number, attempts, kind)}",
                detail=format_spent_comment(attempts, budget, kind))
    log(f"budget: {repo}#{number} budget spent ({budget}), needs-human")


def _last_failure(repo: str, number: int, attempts: list[dict], kind: str) -> str:
    """The failure a spent budget names: the item's last recorded failure, else its last attempt's outcome, else
    its title. Never "the budget is spent": that line is the same for every item, so it says nothing."""
    from consumer import waiting
    from consumer.transition import Item

    try:
        _, rec = waiting.find_record(Item(repo, number, kind))
    except Exception:  # noqa: BLE001 -- an unreadable record falls back to the attempts
        rec = None
    prev = (rec or {}).get("failure") or {}
    if prev.get("cause") and prev.get("agent") != "budget":  # an earlier spent budget is no failure of its own
        return f"{prev.get('agent', '')} {prev.get('outcome', '')}: {prev['cause']}".strip()
    last = next((a for a in reversed(attempts) if a.get("outcome") and not a.get("fault") and not a.get("progress")
                 and not is_release(a)), None)
    if last:
        return f"{last.get('agent', '')} {last['outcome']}".strip()
    return f"no recorded failure on '{_title(repo, number, kind)}'"


def _title(repo: str, number: int, kind: str) -> str:
    try:
        view = _gh_json(["gh", "pr" if kind == "pr" else "issue", "view", str(number), "--repo", repo, "--json", "title"], repo)
    except Exception:  # noqa: BLE001
        view = None
    return (view or {}).get("title") or f"{repo} item"


def _load(item) -> tuple:
    from consumer import waiting

    comment_id, rec = waiting.find_record(item)
    return comment_id, rec, list((rec or {}).get("attempts") or [])


def _save(item, comment_id, rec, attempts: list[dict]) -> bool:
    from consumer import waiting

    extras = waiting._extras(rec)
    extras.pop("attempts", None)
    if attempts:
        extras["attempts"] = attempts
    return waiting._write_record(item, comment_id, list((rec or {}).get("targets", [])),
                                 (rec or {}).get("reason", ""), **extras)


def allow(repo: str, number: int, agent: str, kind: str = "issue") -> bool:
    """True if `agent` may be automatically dispatched on the issue (or, with kind="pr", the PR): the attempt is
    recorded when its agent starts (pool.on_agent_start). False if the budget is spent, after routing the item to
    needs-human (once)."""
    from consumer.transition import Item

    item = Item(repo, number, kind)
    budget = limit()
    comment_id, rec, attempts = _load(item)
    counted = _since_release(attempts)
    pruned = False
    if len(counted) >= budget:
        # Progress on GitHub, or recorded by the fleet itself: a blocker the item waited on resolved (waiting._clear).
        recorded = [t for t in (_parse(a.get("at")) for a in attempts if a.get("progress")) if t is not None]
        found = [t for t in [latest_progress(repo, number, kind), *recorded] if t is not None]
        counted = _counted(counted, max(found) if found else None)
        pruned = len(counted) < budget
    if len(counted) < budget:
        if pruned:  # progress since the older attempts: drop them, keep the release marker (it makes the release once-only)
            attempts = [a for a in attempts if is_release(a) or a.get("agent") in UNCOUNTED_AGENTS or a.get("triaged")] + counted
            _save(item, comment_id, rec, attempts)
        from consumer import pool

        pool.on_agent_start(lambda: _start(item, agent))
        return True
    _save(item, comment_id, rec, attempts)
    _escalate(repo, number, counted, budget, kind, agent)
    return False


def record_outcome(repo: str, number: int, agent: str, outcome: str, kind: str = "issue", fault: bool = False) -> None:
    """Attach the outcome to the latest attempt by `agent` (else the latest of any agent) that has none; `fault`
    marks it a fleet fault (not charged). Never raises."""
    try:
        from consumer.transition import Item

        item = Item(repo, number, kind)
        comment_id, rec, attempts = _load(item)
        open_ones = [a for a in attempts if not a.get("outcome")]
        same = [a for a in open_ones if a.get("agent") == agent]
        target = (same or open_ones or [None])[-1]
        if target is not None:
            target["outcome"] = f"{agent} {outcome}" if target.get("agent") != agent else outcome
            if fault:
                target["fault"] = True
            _save(item, comment_id, rec, attempts)
    except Exception as e:  # the record is advisory; never break a route over it
        log(f"budget: could not record outcome for {repo}#{number}: {e}")


def _body_key(body: str) -> str:
    import hashlib

    return hashlib.sha256((body or "").encode()).hexdigest()


def record_triaged_ready(repo: str, number: int, body: str) -> None:
    """Triage's READY verdict on the issue with this body: kept in the record (not an attempt) so an issue still
    `ready` with the same body is not triaged again (triaged_ready). Never raises."""
    try:
        from consumer.transition import Item

        item = Item(repo, number)
        comment_id, rec, attempts = _load(item)
        attempts = [a for a in attempts if not a.get("triaged")]
        attempts.append({"at": _now().isoformat(), "agent": "triage", "outcome": "READY", "triaged": _body_key(body)})
        _save(item, comment_id, rec, attempts)
    except Exception as e:  # the record is advisory
        log(f"budget: could not record the triage verdict for {repo}#{number}: {e}")


def triaged_ready(repo: str, number: int, body: str) -> bool:
    """True when the issue's last triage was READY on exactly this body."""
    try:
        from consumer.transition import Item

        _, _, attempts = _load(Item(repo, number))
    except Exception:  # noqa: BLE001 -- unreadable: not known to be triaged
        return False
    marks = [a.get("triaged") for a in attempts if a.get("triaged")]
    return bool(marks) and marks[-1] == _body_key(body)


def record_progress(repo: str, number: int, outcome: str, kind: str = "pr", agent: str = "update-from-base") -> None:
    """Records fresh evidence on the item as a `progress` entry in its attempts (like waiting._clear's): it is not
    an attempt, and attempts made before it no longer count (allow). An update from base restarts CI on a head
    that has the base's fixes: the builder's spent budget does not carry over it. Never raises."""
    try:
        from consumer.transition import Item

        item = Item(repo, number, kind)
        comment_id, rec, attempts = _load(item)
        attempts.append({"at": _now().isoformat(), "agent": agent, "progress": True, "outcome": outcome})
        _save(item, comment_id, rec, attempts)
    except Exception as e:  # the record is advisory; never break a route over it
        log(f"budget: could not record progress for {repo}#{number}: {e}")


def _start(item, agent: str) -> None:
    """`agent` started on the item: its attempt is charged, unless this dispatch is then cut short by the fleet's
    own deferral (pool.defer -> _cut). Never raises."""
    try:
        from consumer import pool

        at = _now().isoformat()
        comment_id, rec, attempts = _load(item)
        attempts.append({"at": at, "agent": agent, "outcome": None})
        if not _save(item, comment_id, rec, attempts):
            log(f"budget: could not write the attempt for {item.repo}#{item.number} to the record")
        pool.on_attempt_cut(lambda reason: _cut(item, agent, at, reason))
    except Exception as e:  # the record is advisory; never break a dispatch over it
        log(f"budget: could not record the attempt for {item.repo}#{item.number}: {e}")


def _cut(item, agent: str, at: str, reason: str) -> None:
    """The attempt `agent` started at `at` was cut short by the fleet itself (a self-deploy drain or the /tmp guard
    deferred its dispatch): if it has no outcome yet, it is a fleet fault and not charged. Never raises."""
    try:
        comment_id, rec, attempts = _load(item)
        target = next((a for a in attempts if a.get("at") == at and a.get("agent") == agent), None)
        if target is not None and not target.get("outcome"):
            target["outcome"] = f"cut short by the fleet ({reason})"
            target["fault"] = True
            _save(item, comment_id, rec, attempts)
    except Exception as e:  # the record is advisory; never break a deferral over it
        log(f"budget: could not un-charge the cut attempt for {item.repo}#{item.number}: {e}")


def returned(repo: str, number: int, agent: str, kind: str = "issue") -> None:
    """`agent`'s dispatch on the item returned: a dispatch that started no agent leaves nothing to charge a later
    agent on this thread with, and a started attempt still without a routed outcome says it returned without
    one (it is charged either way). Never raises."""
    try:
        from consumer import pool
        from consumer.transition import Item

        pool.on_agent_start(None)

        item = Item(repo, number, kind)
        comment_id, rec, attempts = _load(item)
        target = next((a for a in reversed(attempts) if a.get("agent") == agent and not a.get("outcome")), None)
        if target is not None:
            target["outcome"] = "returned with no routed outcome"
            _save(item, comment_id, rec, attempts)
    except Exception as e:  # the record is advisory; never break a dispatch over it
        log(f"budget: could not record the return for {repo}#{number}: {e}")
