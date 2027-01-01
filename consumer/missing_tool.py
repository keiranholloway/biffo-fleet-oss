"""A command the fleet must run for an item is not installed where the fleet runs (#1403): the fault is named in a
comment on the item (and, with `[repos] fleet` set, in a fleet fault issue), and the work is deferred, so its message
is redelivered and runs once the tool is there. The item gets no state label: one would stop that redelivery.
"""
from __future__ import annotations

from typing import NoReturn

from consumer import pool, run_item
from consumer.branding import PRODUCT_NAME


class ToolMissing(pool.RecordUnread):
    """A RecordUnread, so every existing handler treats it as work to run again: a claim goes back to `ready`, a loop
    over many items goes on to the next, and repeated deliveries are spaced out."""


def log(msg: str) -> None:
    print(msg, flush=True)


def is_missing(exc: OSError, command: list[str]) -> bool:
    """True when `exc` says the executable itself was not found (not its working directory or another file)."""
    return isinstance(exc, FileNotFoundError) and exc.filename == command[0]


def stop(command: list[str], repo: str | None, number: int | None) -> NoReturn:
    """Reports that `command[0]` is not installed, on `repo`#`number` when known, and defers the work."""
    tool = command[0]
    current = run_item.current()
    if number is None and current and current[0] == repo:
        number = current[1]
    cause = f"`{tool}` is not installed where the fleet runs"
    ref = f"{repo}#{number}" if repo and number else repo or "an item"
    log(f"missing tool: {ref}: {cause} (needed to run `{' '.join(command)}`)")
    try:
        _report(cause, command, repo, number)
    except Exception as e:  # noqa: BLE001 -- a report that fails must not lose the message
        log(f"missing tool: {ref}: could not be reported: {e!r}")
    pool.defer(f"{ref}: {cause}", ToolMissing)


def _report(cause: str, command: list[str], repo: str | None, number: int | None) -> None:
    from consumer import escalate
    from consumer.dispatch import post_comment
    from consumer.owner_comments import fetch_raw_comments, fleet_bodies

    lead = f"Fleet fault: {cause}."
    detail = (
        f"The fleet needs it to run `{' '.join(command)}` for this repo. Install it where the fleet runs; for the "
        'container image, see "What the image does not include" in docs/operating/container.md.'
    )
    if repo and number and not any(lead in body for body in fleet_bodies(fetch_raw_comments(repo, number))):
        post_comment(
            repo,
            number,
            f"{lead}\n\n{detail}\n\nThe work is kept and tried again later, so there is no label to remove or add."
            f"\n\n(via {PRODUCT_NAME})",
        )
    if escalate.FLEET_REPO:
        escalate.file_fault_gap(escalate.step_fault(cause, detail), instance=f"{repo}#{number}" if number else None)
