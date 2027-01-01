"""The recheck budget (ADR-0020 rule 3, "no loop without a budget"): `allow(repo, number, agent)`
is the one place that decides whether an issue (or, kind="pr", a PR) may be automatically dispatched
again. Every automatic dispatch point (claim_ready_issue, closure checks, waiting re-checks, a builder
or rebaser re-dispatch on a PR) calls it before starting an agent.

An attempt is one automatic dispatch of an agent on an issue or a PR, recorded as `{at, agent, outcome}`
in the `attempts` of the issue's one fleet-record comment (consumer/waiting.py), read and written
in place. allow() only checks the limit; the attempt is recorded when its agent actually starts
(pool.agent_slot), and its outcome is filled in by its route (routes.apply_route) or by returned(). A
dispatch deferred before its agent starts (a self-deploy drain, no disk headroom) records nothing, so nothing
needs refunding: per-cause refund hooks missed cases, and an item was parked "budget spent" by a
retry deferred by a drain. A run that started and was cut off (a restart, an OOM kill) is charged: a run that
kills its process every time is a loop like any other, and only the budget stops it. An attempt whose outcome was
routed as a fleet-detected environment fault (routes.apply_route with `fault=`) carries `fault: true` and is
not charged. A rebaser run that pushed its resolution is progress, not a charge (rebase.py); the loop it could
make is bounded by a cap on consecutive resolved rebases of one PR (consecutive_rebases, merge_order.py).
Progress resets the count: an owner comment, an owner edit of the body, an owner label change, a blocker the item
waited on resolving (a `progress` entry waiting._clear records in the attempts), or a merged PR naming the issue (on a PR: a new human push to its branch, a commit
no fleet login authored) -- attempts older than the latest such event do not count. The limit is `max_recheck_attempts` from fleet-bounds.yml. When it is spent the
dispatch is refused and the item goes to `needs-human` via the ("budget", "SPENT") route (escalate.fail), with
one comment listing the attempts; an item already at `needs-human` is refused silently.

A record that cannot be read or parsed is not "no attempts": allow() returns COULD_NOT_READ and decides, writes and
escalates nothing, and an attempt whose charge cannot be written does not start (its dispatch defers,
pool.RecordUnread). Either way the item is left as it was for the next pass or redelivery. Any other change to the
attempts that cannot be made (_change) is kept on the retry path (retry.keep) and shows in every read of the attempts
until it is written, so a faulted or cut attempt is not charged meanwhile.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone

from consumer import bounds, retry
from consumer.credentials import env_for
from consumer.reads import COULD_NOT_READ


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
    """Time of the latest progress event on the issue or PR, or None when there is none. COULD_NOT_READ when any of
    its sources could not be read: never "no progress", which parked an item over an owner's comment or push."""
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
    if raw is None:
        return COULD_NOT_READ
    for c in filter_owner_comments(raw, bot):
        times.append(_parse(c.get("createdAt")))
    owner, _, name = repo.partition("/")
    data = _gh_json(["gh", "api", "graphql", "-f", f"query={_PR_GRAPHQL if is_pr else _GRAPHQL}", "-F", f"o={owner}",
                     "-F", f"r={name}", "-F", f"n={number}"], repo)
    if not isinstance(data, dict):
        return COULD_NOT_READ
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
    if not isinstance(prs, list):
        return COULD_NOT_READ
    pattern = re.compile(rf"(?<![\w/])#{number}\b")
    for pr in prs:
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
    release undoes) and is never itself an attempt. A release that keeps the attempts (begin_release()) is none."""
    if attempt.get("keeps_attempts"):
        return False
    return (attempt.get("outcome") == ANSWER_RELEASE or bool(attempt.get("release"))
            or attempt.get("agent") in _RELEASE_AGENTS)


def _since_release(attempts: list[dict]) -> list[dict]:
    """The attempts that count: those after the newest release entry (the entry itself never counts), less the
    ones that ended in a fleet fault. Only entries of an agent that did work on the item are attempts."""
    last = max((i for i, a in enumerate(attempts) if is_release(a)), default=-1)
    return [a for a in attempts[last + 1:] if not is_release(a) and a.get("agent") in COUNTED_AGENTS
            and not a.get("fault") and not a.get("progress")]


def begin_release(item, key: str, agent: str = "release", legacy=None, keeps_attempts: bool = False) -> bool:
    """Starts the one-time startup release `key` of `item`: records the entry that resets its budget (once) and
    returns True, or False when the release already finished (`legacy(attempt)` recognises one an earlier
    version recorded) or the record cannot be written. The release is finished only by finish_release(),
    after its dispatch returned a decision, so one the poller was stopped in the middle of runs again.
    `keeps_attempts`: the release only marks itself done once; the attempts already spent stay charged."""
    comment_id, rec, attempts = _load(item)
    if any(a.get("release") == key and a.get("done") for a in attempts):
        return False
    if legacy is not None and any(legacy(a) for a in attempts):
        return False
    if any(a.get("release") == key for a in attempts):
        return True
    entry = {"at": _now().isoformat(), "agent": agent, "release": key}
    entry.update({"keeps_attempts": True} if keeps_attempts else {"outcome": ANSWER_RELEASE})
    attempts.append(entry)
    return _save(item, comment_id, rec, attempts)


def finish_release(item, key: str) -> None:
    _change(item, {"op": "release_done", "key": key}, f"the end of its release {key} could not be recorded")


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
              agent: str = "", on_spent=None) -> None:
    from consumer.issue_state import STATE_NEEDS_HUMAN, current_issue_labels
    if kind == "pr":
        from consumer.decide import current_labels as labels_of
    else:
        labels_of = current_issue_labels
    labels = labels_of(repo, number)
    if labels is None:  # not "not parked yet": nothing is escalated now; the next allow() decides again
        log(f"budget: {repo}#{number} budget spent, not escalated now: its labels could not be read")
        return
    # `on_spent` replaces the ask of an already parked item (a review release); the same ask is not posted twice.
    if STATE_NEEDS_HUMAN in labels and on_spent is None:
        log(f"budget: {repo}#{number} budget spent, already needs-human, refusing silently")
        return
    step = agent or next((a.get("agent") for a in reversed(attempts) if a.get("agent")), "budget")
    if on_spent is not None:  # the caller knows what the person is to do, even after attempts that all succeeded
        on_spent(f"{step}: its budget ({budget}) is spent", format_spent_comment(attempts, budget, kind))
        log(f"budget: {repo}#{number} budget spent ({budget}), needs-human")
        return
    if all_succeeded(attempts):
        from consumer.transition import Item

        waited = retry.fault(Item(repo, number, kind), f"its budget ({budget}) is spent on attempts that all "
                                                        f"succeeded, the last by {step}")
        log(f"budget: {repo}#{number} budget spent ({budget}) on attempts that all succeeded: "
            + ("waiting on the fleet fault gap" if waited else "fault gap wait not recorded, left as it is"))
        return
    from consumer.routes import apply_route

    cause = f"{step}: {_last_failure(repo, number, attempts, kind)}"
    apply_route("budget", "SPENT", repo, number, item_kind=kind,
                cause=cause, identity=cause,  # a recorded cause is already readable: stripped again it loses a fault's path
                detail=format_spent_comment(attempts, budget, kind))
    log(f"budget: {repo}#{number} budget spent ({budget}), needs-human")


# A verdict against the item (its PR is broken or inert) is a step that ran, but not one that succeeded.
_VERDICTS_AGAINST = {("prosecutor", "BROKEN"), ("prosecutor", "INERT")}


def all_succeeded(attempts: list[dict]) -> bool:
    """Every charged attempt with an outcome ended on a route that needs no person (and is no verdict against the
    item): a budget spent on these is the fleet going round in a loop of its own, not an item that failed."""
    from consumer.routes import ROUTES

    def ok(a: dict) -> bool:
        agent, outcome = str(a.get("agent") or ""), str(a["outcome"])
        if " " in outcome:  # record_outcome() names another agent's outcome "<agent> <OUTCOME>"
            agent, outcome = outcome.split(" ", 1)
        route = ROUTES.get((agent, outcome))
        return route is not None and route.human is None and (agent, outcome) not in _VERDICTS_AGAINST

    ran = [a for a in attempts if a.get("outcome") and not a.get("fault") and not a.get("progress")
           and not is_release(a)]
    return bool(ran) and all(ok(a) for a in ran) and _builder_fixes(ran) < 2


def _builder_fixes(attempts: list[dict]) -> int:
    """Builder runs that ended FIXED. A second one means the first was not enough: review or the PR's checks sent it
    back, which the attempts themselves do not record."""
    return sum(1 for a in attempts if (a.get("agent"), a.get("outcome")) == ("builder", "FIXED"))


def _last_failure(repo: str, number: int, attempts: list[dict], kind: str) -> str:
    """The failure a spent budget names: the item's last recorded failure, else its last attempt's outcome, else
    its title. Never "the budget is spent": that line is the same for every item, so it says nothing."""
    from consumer import waiting
    from consumer.transition import Item

    try:
        _, rec = waiting.find_record(Item(repo, number, kind))
    except Exception:  # noqa: BLE001 -- an unreadable record falls back to the attempts
        rec = None
    prev = (waiting.as_unknown(rec) or {}).get("failure") or {}
    if prev.get("cause") and prev.get("agent") != "budget":  # an earlier spent budget is no failure of its own
        return f"{prev.get('agent', '')} {prev.get('outcome', '')}: {prev['cause']}".strip()
    last = next((a for a in reversed(attempts) if a.get("outcome") and not a.get("fault") and not a.get("progress")
                 and not is_release(a)), None)
    fixes = _builder_fixes(attempts)
    if fixes > 1:
        return f"{fixes} builder runs did not get the PR through review and its checks"
    if last:
        return f"{last.get('agent', '')} {last['outcome']}".strip()
    return f"no recorded failure on '{_title(repo, number, kind)}'"


def _title(repo: str, number: int, kind: str) -> str:
    try:
        view = _gh_json(["gh", "pr" if kind == "pr" else "issue", "view", str(number), "--repo", repo, "--json", "title"], repo)
    except Exception:  # noqa: BLE001
        view = None
    return (view or {}).get("title") or f"{repo} item"


def _load(item, with_kept: bool = True) -> tuple:
    """The item's record (comment id, record) and its attempts; `with_kept`: as the writes still kept leave them."""
    from consumer import waiting

    comment_id, rec = waiting.find_record(item)
    rec = waiting.as_unknown(rec)
    attempts = [dict(a) for a in (rec or {}).get("attempts") or []]
    if with_kept and rec is not waiting.RECORD_UNKNOWN:
        for write in retry.kept(item):
            if write.get("kind") == "attempts":
                _apply(attempts, write)
    return comment_id, rec, attempts


def _save(item, comment_id, rec, attempts: list[dict]) -> bool:
    from consumer import waiting

    extras = waiting._extras(rec)
    extras.pop("attempts", None)
    if attempts:
        extras["attempts"] = attempts
    ok = waiting._write_record(item, comment_id, list((rec or {}).get("targets", [])),
                               (rec or {}).get("reason", ""), **extras)
    if ok:  # the kept changes these attempts already show are written
        retry.drop_kept(item, lambda w: w.get("kind") == "attempts"
                        and not _apply([dict(a) for a in attempts], dict(w)))
    return ok


def _is_attempt(a: dict) -> bool:
    return not (a.get("progress") or a.get("triaged") or a.get("release") or is_release(a))


def _apply(attempts: list[dict], write: dict) -> bool:
    """Makes the change `write` describes to `attempts`, in place; False when they already show it (or hold nothing
    it names). An outcome that names no attempt picks one on first use and keeps the choice in `write`."""
    op = write["op"]
    if op == "outcome":
        agent = write["agent"]
        if not write.get("at"):
            before = _parse(write["before"])
            open_ones = [a for a in attempts if _is_attempt(a) and not a.get("outcome")
                         and (_parse(a.get("at")) or before) <= before]
            same = [a for a in open_ones if a.get("agent") == agent]
            found = (same or ([] if write.get("same_only") else open_ones) or [None])[-1]
            if found is None:
                return False
            write["at"], write["of"] = found.get("at"), found.get("agent")
        of = write.get("of", agent)
        target = next((a for a in reversed(attempts) if a.get("at") == write["at"] and a.get("agent") == of), None)
        if target is None or target.get("outcome"):
            return False
        target["outcome"] = write["outcome"] if of == agent else f"{agent} {write['outcome']}"
        if write.get("fault"):
            target["fault"] = True
        return True
    if op == "add":
        entry = write["entry"]
        at = _parse(entry["at"])
        if any(a.get("at") == entry["at"] and a.get("agent") == entry["agent"] for a in attempts):
            return False
        if entry.get("triaged"):
            if any(a.get("triaged") and (_parse(a.get("at")) or at) > at for a in attempts):
                return False  # a later verdict stands
            attempts[:] = [a for a in attempts if not a.get("triaged")]
        later = next((i for i, a in enumerate(attempts) if (_parse(a.get("at")) or at) > at), len(attempts))
        attempts.insert(later, dict(entry))
        return True
    if op == "release_done":
        found = [a for a in attempts if a.get("release") == write["key"] and not a.get("done")]
        for a in found:
            a["done"] = True
        return bool(found)
    before = _parse(write["before"])  # "capped"
    run = [a for a in _rebase_run(attempts) if (_parse(a.get("at")) or before) <= before]
    for a in run:
        a["capped"] = True
    return bool(run)


def _change(item, write: dict, why: str) -> None:
    """One change to the item's attempts. One that cannot be made (the record cannot be read, parsed or written) is
    kept on the retry path. Never raises."""
    write = {"kind": "attempts", **write}
    try:
        if _make(item, write):
            return
    except Exception as e:  # noqa: BLE001 -- never break a route or a deferral over it
        log(f"budget: {item.repo}#{item.number}: {why}: {e!r}")
    retry.keep(item, write, why)


def write_kept(item, write: dict) -> bool:
    """Makes one kept change, for retry.flush(): it is the oldest still to be made, so the writes still kept are
    later ones and are not applied ahead of it (a later outcome would take its attempt). As _make()."""
    return _make(item, write, with_kept=False)


def _make(item, write: dict, with_kept: bool = True) -> bool:
    """Makes one change to the attempts (_apply). True when it is written, or there is nothing to write."""
    from consumer import waiting

    comment_id, rec, attempts = _load(item, with_kept)
    if rec is waiting.RECORD_UNKNOWN:
        return False
    if not _apply(attempts, write):
        return True
    return _save(item, comment_id, rec, attempts)


def allow(repo: str, number: int, agent: str, kind: str = "issue", on_spent=None):
    """True if `agent` may be automatically dispatched on the issue (or, with kind="pr", the PR): the attempt is
    recorded when its agent starts (pool.on_agent_start). False if the budget is spent, after routing the item to
    needs-human (once; `on_spent(cause, detail)`, when given, does that routing). COULD_NOT_READ when the item's record could not be read or parsed: its attempts are unknown,
    so nothing is dispatched, written or escalated."""
    from consumer import waiting
    from consumer.transition import Item

    item = Item(repo, number, kind)
    budget = limit()
    comment_id, rec, attempts = _load(item)
    if rec is waiting.RECORD_UNKNOWN:
        log(f"budget: {repo}#{number} {agent} not dispatched: its record could not be read, so its attempts are unknown")
        return COULD_NOT_READ
    counted = _since_release(attempts)
    pruned = False
    if len(counted) >= budget:
        # Progress on GitHub, or recorded by the fleet itself: a blocker the item waited on resolved (waiting._clear).
        recorded = [t for t in (_parse(a.get("at")) for a in attempts if a.get("progress")) if t is not None]
        progress = latest_progress(repo, number, kind)
        if progress is COULD_NOT_READ:  # spent unless there was progress, which could not be read: nothing decided
            log(f"budget: {repo}#{number} {agent} not dispatched: its progress could not be read")
            return COULD_NOT_READ
        found = [t for t in [progress, *recorded] if t is not None]
        counted = _counted(counted, max(found) if found else None)
        pruned = len(counted) < budget
    if len(counted) < budget:
        if pruned:  # progress since the older attempts: drop them, keep the release marker (it makes the release once-only)
            attempts = ([a for a in attempts if is_release(a) or a.get("release") or a.get("triaged")
                         or a.get("agent") in UNCOUNTED_AGENTS or a.get("reviews")]
                        + _rebase_run(attempts) + counted)  # the run of rebases outlives the prune: its cap counts it
            _save(item, comment_id, rec, attempts)
        from consumer import pool

        pool.on_agent_start(lambda: _start(item, agent))
        return True
    _save(item, comment_id, rec, attempts)
    _escalate(repo, number, counted, budget, kind, agent, on_spent)
    return False


def record_outcome(repo: str, number: int, agent: str, outcome: str, kind: str = "issue", fault: bool = False) -> None:
    """Attach the outcome to the latest attempt by `agent` (else the latest of any agent) that has none; `fault`
    marks it a fleet fault (not charged). Never raises."""
    from consumer.transition import Item

    _change(Item(repo, number, kind),
            {"op": "outcome", "agent": agent, "outcome": outcome, "fault": fault, "before": _now().isoformat()},
            f"the {agent}'s outcome {outcome} could not be recorded")


def _body_key(body: str) -> str:
    import hashlib

    return hashlib.sha256((body or "").encode()).hexdigest()


def record_triaged_ready(repo: str, number: int, body: str) -> None:
    """Triage's READY verdict on the issue with this body: kept in the record (not an attempt) so an issue still
    `ready` with the same body is not triaged again (triaged_ready). Never raises."""
    from consumer.transition import Item

    entry = {"at": _now().isoformat(), "agent": "triage", "outcome": "READY", "triaged": _body_key(body)}
    _change(Item(repo, number), {"op": "add", "entry": entry}, "its triage verdict could not be recorded")


def triaged_ready(repo: str, number: int, body: str):
    """True when the issue's last triage was READY on exactly this body. COULD_NOT_READ when the item's record could
    not be read or parsed: never "not triaged" (the issue would be triaged again, a paid run, over a record that may
    say it need not be); the caller defers."""
    try:
        from consumer import waiting
        from consumer.transition import Item

        _, rec, attempts = _load(Item(repo, number))
        if rec is waiting.RECORD_UNKNOWN:
            log(f"budget: {repo}#{number}: its record could not be read, so whether it was triaged is unknown")
            return COULD_NOT_READ
    except Exception as e:  # noqa: BLE001 -- unreadable: not known
        log(f"budget: {repo}#{number}: could not read whether it was triaged: {e!r}")
        return COULD_NOT_READ
    marks = [a.get("triaged") for a in attempts if a.get("triaged")]
    return bool(marks) and marks[-1] == _body_key(body)


def record_progress(repo: str, number: int, outcome: str, kind: str = "pr", agent: str = "update-from-base") -> None:
    """Records fresh evidence on the item as a `progress` entry in its attempts (like waiting._clear's): it is not
    an attempt, and attempts made before it no longer count (allow). An update from base restarts CI on a head
    that has the base's fixes: the builder's spent budget does not carry over it. Never raises."""
    from consumer.transition import Item

    entry = {"at": _now().isoformat(), "agent": agent, "progress": True, "outcome": outcome}
    _change(Item(repo, number, kind), {"op": "add", "entry": entry}, f"its progress ({outcome}) could not be recorded")


# Entries that track a rejecting review on a PR, by its review ids. Neither an attempt nor progress.
REVIEW_GIVEN = "review-given"  # the builder ran with the review in its brief
REVIEW_WAIT = "review-wait"  # the PR began waiting for its reviewer to look again


def review_marks(repo: str, number: int, agent: str):
    """{review id: when it was first marked `agent` (REVIEW_GIVEN or REVIEW_WAIT)} on the PR. COULD_NOT_READ when the
    PR's record cannot be read."""
    from consumer import waiting
    from consumer.transition import Item

    _, rec, attempts = _load(Item(repo, number, "pr"))
    if rec is waiting.RECORD_UNKNOWN:
        return COULD_NOT_READ
    marks: dict[str, datetime] = {}
    for a in attempts:
        if a.get("agent") == agent:
            for review in a.get("reviews") or []:
                marks.setdefault(review, _parse(a.get("at")) or _now())
    return marks


def mark_reviews(repo: str, number: int, agent: str, reviews) -> None:
    """Records `agent` (REVIEW_GIVEN or REVIEW_WAIT) for the review ids. Never raises."""
    from consumer.transition import Item

    entry = {"at": _now().isoformat(), "agent": agent, "reviews": list(reviews),
             "outcome": f"rejecting review(s) {', '.join(reviews)}"}
    _change(Item(repo, number, "pr"), {"op": "add", "entry": entry}, f"its {agent} could not be recorded")


def _rebase_run(attempts: list[dict]) -> list[dict]:
    """The progress entries of the resolved rebases in a row on a PR: those since the last release or met wait,
    less the ones a cap wait has already answered (end_rebase_run). Other agents' runs in between do not end the
    run: each rebase resets their budget too, so only this count bounds a rebase -> builder -> rebase loop."""
    last = max((i for i, a in enumerate(attempts) if is_release(a) or a.get("agent") == "wait"), default=-1)
    return [a for a in attempts[last + 1:] if a.get("agent") == "rebaser" and a.get("progress") and not a.get("capped")]


def consecutive_rebases(repo: str, number: int, cap: int) -> int:
    """How many rebases in a row have resolved and pushed on the PR (_rebase_run). At `cap`, GitHub is also asked
    for the owner's own progress (a comment, a push, ...), which ends the run like it resets the budget."""
    from consumer.transition import Item

    _, _, attempts = _load(Item(repo, number, "pr"))
    run = _rebase_run(attempts)
    if len(run) >= cap:
        run = _counted(run, latest_progress(repo, number, "pr"))
    return len(run)


def end_rebase_run(repo: str, number: int) -> None:
    """The PR was made to wait at the rebase cap: the rebases so far are answered, and the next run starts at 0."""
    from consumer.transition import Item

    _change(Item(repo, number, "pr"), {"op": "capped", "before": _now().isoformat()},
            "the end of its run of rebases could not be recorded")


def _start(item, agent: str) -> None:
    """`agent` is starting on the item: its attempt is charged, unless this dispatch is then cut short by the fleet's
    own deferral (pool.defer -> _cut). An attempt that cannot be charged (its record cannot be read, parsed or
    written) is not run uncharged: the dispatch defers (pool.RecordUnread)."""
    from consumer import pool, waiting

    at = _now().isoformat()
    try:
        comment_id, rec, attempts = _load(item)
        attempts.append({"at": at, "agent": agent, "outcome": None})
        charged = rec is not waiting.RECORD_UNKNOWN and _save(item, comment_id, rec, attempts)
    except Exception as e:  # noqa: BLE001 -- not charged, so not run
        log(f"budget: could not record the attempt for {item.repo}#{item.number}: {e!r}")
        charged = False
    if not charged:
        pool.defer(f"{agent} on {item.repo}#{item.number} not started: its attempt could not be charged",
                   pool.RecordUnread)
    pool.on_attempt_cut(lambda reason: _cut(item, agent, at, reason))


def charge(item, agent: str, outcome: str) -> bool:
    """One attempt that has already run, with its outcome, for a step the fleet would otherwise repeat for ever.
    False when the record could not be read or written."""
    from consumer import waiting

    comment_id, rec, attempts = _load(item)
    if rec is waiting.RECORD_UNKNOWN:
        return False
    attempts.append({"at": _now().isoformat(), "agent": agent, "outcome": outcome})
    return bool(_save(item, comment_id, rec, attempts))


def _cut(item, agent: str, at: str, reason: str) -> None:
    """The attempt `agent` started at `at` was cut short by the fleet itself (a self-deploy drain or the headroom
    guard deferred its dispatch): if it has no outcome yet, it is a fleet fault and not charged. Never raises."""
    _change(item, {"op": "outcome", "agent": agent, "at": at, "outcome": f"cut short by the fleet ({reason})",
                   "fault": True, "before": _now().isoformat()}, f"the {agent}'s cut attempt could not be un-charged")


def returned(repo: str, number: int, agent: str, kind: str = "issue") -> None:
    """`agent`'s dispatch on the item returned: a dispatch that started no agent leaves nothing to charge a later
    agent on this thread with, and a started attempt still without a routed outcome says it returned without
    one (it is charged either way). Never raises."""
    from consumer import pool
    from consumer.transition import Item

    pool.on_agent_start(None)
    _change(Item(repo, number, kind), {"op": "outcome", "agent": agent, "outcome": "returned with no routed outcome",
                                       "same_only": True, "before": _now().isoformat()},
            f"the {agent}'s return could not be recorded")
