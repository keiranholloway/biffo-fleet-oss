"""The closer's check after a green deploy or CI run (consumer/deploy_watch.py): run once, not after every success.

It runs again only when the issue's or owner's text changes, a PR referencing the issue merges, or an item it was
waiting on closes. What was last checked is one file per issue under the state dir. A run that reached no verdict, or
that left the issue with nothing that will check it again, records nothing. Anything missing or unread runs the closer."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from consumer import lease, no_verdict, run_item, waiting
from consumer.issue_state import (
    STATE_IN_PROGRESS,
    STATE_NEEDS_HUMAN,
    STATE_READY,
    STATE_WAITING,
    current_issue_view,
)
from consumer.owner_comments import owner_input
from consumer.transition import Item

# The states in which something else will look at the issue again: an implementer, a wait, or the owner.
_FOLLOWED_UP = {STATE_READY, STATE_IN_PROGRESS, STATE_WAITING, STATE_NEEDS_HUMAN}
UNCHANGED = "nothing changed since the closer last checked it: closer not run"


def log(msg: str) -> None:
    print(msg, flush=True)


def _path(item: Item) -> Path:
    name = hashlib.sha256(f"{item.repo}#{item.number}".lower().encode()).hexdigest()[
        :32
    ]
    return lease.state_dir() / "later-green" / f"{name}.json"


def _load(item: Item) -> dict | None:
    """What was last checked; None when missing or unreadable."""
    try:
        data = json.loads(_path(item).read_text())
    except (OSError, ValueError):
        return None
    if not (
        isinstance(data, dict)
        and isinstance(data.get("input"), str)
        and isinstance(data.get("fixes"), list)
        and isinstance(data.get("waits"), dict)
    ):
        return None
    return data


def _save(item: Item, data: dict) -> None:
    try:
        path = _path(item)
        path.parent.mkdir(parents=True, exist_ok=True)
        part = path.with_name(f"{path.name}.part")
        part.write_text(json.dumps(data))
        part.replace(path)
    except OSError as e:  # not recorded: the next success runs the closer
        log(
            f"later_green: could not record the check of {item.repo}#{item.number}: {e}"
        )


def _fixes(item: Item) -> list[str] | None:
    """The merge commits of the merged PRs that reference the issue; None when unreadable."""
    prs = waiting._referencing_prs(item.repo, item.number)
    return None if prs is None else sorted(sha for sha, _ in prs)


def _waits(item: Item, known) -> dict | None:
    """{"owner/repo#N": closed now} for the items in `known` and those the item's record waits on; None when the
    record or one of them cannot be read."""
    _, rec = waiting.find_record(item)
    if waiting.unknown(rec):
        return None
    targets = list((rec or {}).get("targets") or [])
    targets += [
        waiting.resolve_target(item.repo, args[0])
        for primitive, args in (rec or {}).get("checks") or []
        if primitive in ("issue_closed", "pr_merged") and args
    ]
    targets += [waiting.resolve_target(item.repo, ref) for ref in known]
    found: dict[str, bool] = {}
    for target in targets:
        if target is None:
            return None
        info = waiting.read_target(target)
        if not isinstance(info, dict):
            return None
        found[f"{target[0]}#{target[1]}"] = info.get("state") == "closed"
    return found


def _followed_up(item: Item) -> bool:
    view = current_issue_view(item.repo, item.number)
    return view is not None and not view[0] and bool(view[1] & _FOLLOWED_UP)


def check(
    repo_full_name: str,
    issue_number: int,
    issue_title: str,
    issue_body: str,
    default_branch: str,
    evidence: str,
) -> str:
    """check_issue_closure() for a green run, unless the last one still stands. Returns its outcome, or UNCHANGED."""
    from consumer.closure import (
        check_issue_closure,  # lazy: closure -> live_instances imports deploy_watch
    )

    item = Item(repo_full_name, issue_number)
    # Read before the run: an owner comment or a merge that lands during it counts as a change next time.
    key = no_verdict.input_key(issue_title, issue_body, owner_input(item).inputs())
    fixes = _fixes(item)
    last = _load(item)
    if (
        last
        and fixes is not None
        and last["input"] == key
        and set(fixes) <= set(last["fixes"])
    ):
        waits = _waits(item, last["waits"])
        if (
            waits is not None
            and not any(
                closed and last["waits"].get(ref) is not True
                for ref, closed in waits.items()
            )
            and _followed_up(item)
        ):
            _save(
                item, {**last, "waits": waits}
            )  # a wait recorded since is remembered too
            return UNCHANGED

    verdict: list[str] = []
    outcome = check_issue_closure(
        repo_full_name,
        issue_number,
        issue_title,
        issue_body,
        default_branch,
        extra_evidence=evidence,
        trigger=run_item.LATER_GREEN,
        verdict=verdict,
    )
    # "FAILED": a close or label write that did not happen.
    if verdict and fixes is not None and "FAILED" not in outcome and _followed_up(item):
        waits = _waits(item, ())
        if waits is not None:
            _save(item, {"input": key, "fixes": fixes, "waits": waits})
            return outcome
    try:
        _path(item).unlink(missing_ok=True)  # the run does not count
    except OSError as e:
        log(
            f"later_green: could not drop the last check of {item.repo}#{item.number}: {e}"
        )
    return outcome
