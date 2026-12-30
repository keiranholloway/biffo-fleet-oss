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


def park_without_fleet_repo(item, cause: str, detail: str = "") -> bool:
    """With no fleet repo, puts `item` at `needs-human` with the fault's cause in its own comment. True when both
    are written; False (nothing to do here) when a fleet repo is set, or when a write failed."""
    if fleet_repo():
        return False
    from consumer import escalate, waiting
    from consumer.decision import format_decision_comment

    ref = f"{item.repo}#{item.number}"
    evidence = f"\n\n```\n{detail.strip()[:3000]}\n```" if detail.strip() else ""
    key = f"Fleet fault: {cause}"
    body = (
        f"The fleet hit a fault it cannot get past on this item: {cause}{evidence}\n\n"
        "No `[repos] fleet` is set, so no fleet fault issue is filed.\n\n"
        f"{format_decision_comment(escalate.failure_decision(key))}\n\n(via {PRODUCT_NAME})"
    )
    try:
        # Recorded first: a later startup leaves a parked fault alone (precondition.reroute_item()).
        if not waiting.update_record(
            item,
            failure={
                "agent": "fleet",
                "outcome": "parked",
                "cause": cause[:200],
                "at": escalate._now(),
                "no_fleet_repo": True,
            },
        ):
            return False
        # The fixed question, no decider: decide() posts it and writes the label.
        return bool(
            escalate.decide(
                item,
                reserved=key,
                fallback_comment=body,
                propose=False,
                post_comment=lambda _repo, _number, text: escalate._post(item, text),
            )
        )
    except Exception as e:  # noqa: BLE001 -- a failure path must not raise over its own bookkeeping
        log(f"reports: could not park {ref} ({cause}): {e!r}")
        return False
