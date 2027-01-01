"""Where owner-facing reports go (#1389), and the one check for "is there a repo to ask a token for".

With `[repos] fleet` set, everything goes to that repo. With it empty (what `biffo-fleet setup` produces):

* the liveness report is one issue per enabled repo, listing only that repo's items (consumer/liveness.py);
* the lost-login notice and other install-wide notices are one issue in install_repo();
* a fleet fault is not filed anywhere (a product repo is no place for fleet-code faults): the item goes to
  `needs-human` with the cause in its own comment (park_without_fleet_repo()).

named() is that shared check: every call site that uses the fleet repo's name asks it before it asks for a
token, so none is ever asked for an empty repo name.
"""

from __future__ import annotations

import subprocess

from consumer.branding import PRODUCT_NAME
from consumer.credentials import env_for
from consumer.repos import load_enabled_repos

PARKED = "needs-human: a fleet fault, and no `[repos] fleet` is set to file it in"


def log(msg: str) -> None:
    print(msg, flush=True)


def named(repo: str | None, what: str) -> bool:
    """True when `repo` names a repo. Otherwise logs that `what` is not done, and the caller does nothing."""
    if repo:
        return True
    log(f"reports: no repo to use (`[repos] fleet` is empty): {what} is not done")
    return False


def fleet_repo() -> str:
    from consumer import capability_gap

    return capability_gap.FLEET_REPO


def holds_reports(repo: str) -> bool:
    """Whether the fleet's reports and notices can live in `repo`: the fleet repo, or with none set any enabled
    repo. Their titles there are never triaged or built."""
    if fleet_repo():
        return repo == fleet_repo()
    return repo.casefold() in {r.casefold() for r in load_enabled_repos()}


def _is_private(repo: str) -> bool:
    """Unreadable counts as public."""
    try:
        result = subprocess.run(
            ["gh", "api", f"repos/{repo}", "--jq", ".private"],
            env=env_for(repo),
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and result.stdout.strip() == "true"


def install_repo() -> str:
    """The repo for an install-wide notice: the fleet repo; with none set, the first enabled private repo, or the
    first enabled repo if none is private (in name order). "" when nothing is enabled."""
    if fleet_repo():
        return fleet_repo()
    repos = sorted(load_enabled_repos())
    return next((r for r in repos if _is_private(r)), repos[0] if repos else "")


def _already_posted(item, lead: str) -> bool:
    """Whether the fleet has already posted this fault's comment. Unreadable comments count as not posted."""
    from consumer.owner_comments import fetch_raw_comments, fleet_bodies

    return any(lead in body for body in fleet_bodies(fetch_raw_comments(item.repo, item.number)))


def park_without_fleet_repo(item, cause: str, detail: str = "") -> bool:
    """With no fleet repo, puts `item` at `needs-human` with the fault's cause in its own comment. True when both
    are done; False when a fleet repo is set (nothing to do here), or when it failed, which is logged with the cause.
    A fleet record that cannot be parsed is not written over: the item is parked without it, and as the record then
    cannot say the fault was posted, the item's comments do, so it is posted once."""
    if fleet_repo():
        return False
    from consumer import escalate, waiting
    from consumer.decision import format_decision_comment

    ref = f"{item.repo}#{item.number}"
    evidence = f"\n\n```\n{detail.strip()[:3000]}\n```" if detail.strip() else ""
    key = f"Fleet fault: {cause}"
    lead = f"The fleet hit a fault it cannot get past on this item: {cause}\n\n"
    body = (
        f"{lead.rstrip()}{evidence}\n\n"
        "No `[repos] fleet` is set, so no fleet fault issue is filed.\n\n"
        f"{format_decision_comment(escalate.failure_decision(key))}\n\n(via {PRODUCT_NAME})"
    )

    def failed(why: str) -> bool:
        log(f"reports: could not park {ref} ({cause}): {why}")
        return False

    try:
        comment_id, record = waiting.find_record(item)
        if comment_id is waiting.COULD_NOT_READ:
            return failed("its fleet record could not be read")
        known = record is not waiting.RECORD_UNKNOWN
        # Recorded first: a later startup leaves a parked fault alone (precondition.reroute_item()).
        if known and not waiting.update_record(
            item,
            failure={
                "agent": "fleet",
                "outcome": "parked",
                "cause": cause[:200],
                "at": escalate._now(),
                "no_fleet_repo": True,
            },
        ):
            return failed("its fleet record could not be written")

        def post(_repo, _number, text) -> bool:
            if not known and _already_posted(item, lead):
                return True
            return escalate._post(item, text)

        # The fixed question, no decider: decide() posts it and writes the label.
        if not escalate.decide(item, reserved=key, fallback_comment=body, propose=False, post_comment=post):
            return failed("its comment or its `needs-human` label could not be written")
        return True
    except Exception as e:  # noqa: BLE001 -- a failure path must not raise over its own bookkeeping
        return failed(repr(e))
