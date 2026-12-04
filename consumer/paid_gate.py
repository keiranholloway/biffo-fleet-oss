"""No paid LLM run while the path is known to be broken. A live check that starts an agent run or calls a model
(a founder scout on dev) is paid; one that only reads (API reads, ledgers, logs, computed styles) is not and runs at any
time. Before a paid check starts, all of these must hold, else the item waits naming the unmet condition and nothing
paid starts: (1) the change under test is delivered (verify.delivery_gate, run first); (2) if this item's previous paid
check failed, something new was delivered since (a newer deployed commit or reconcile); (3) no open item this item
waits on, or that the last failure named as its cause, is still open.

The previous paid check is read from a marker the verifier's evidence comment carries (paid_marker()): the delivery
fingerprint at that run and whether it failed. Classification is by the check's own text, in code (is_paid()), never
from the verifier agent's prose."""
from __future__ import annotations

import hashlib
import re

from consumer.transition import Item

MARKER_RE = re.compile(r"<!-- biffo-verifier: paid-run delivered=([0-9a-f]*) failed=([01]) -->")
RECHECK_SECONDS = 60 * 60
NO_NEW_DELIVERY = "nothing new delivered since the last failure"

# A check that starts an agent run or calls a model.
_PAID_RE = re.compile(r"\b(scouts?|agent[- ]runs?|llms?|model calls?|openrouter|founder runs?|ranking|synthesis|"
                      r"generations?|prompts?)\b", re.I)
_REF_RE = re.compile(r"(?<![\w/.-])((?:[\w.-]+/[\w.-]+)?#\d+)\b")


def is_paid(item_text: str) -> bool:
    text = str(item_text or "")
    # Any paid keyword makes it paid: mentioning a ledger or log alongside a scout does not make it read-only.
    return bool(_PAID_RE.search(text))


def fingerprint(repo: str, issue_number: int) -> str:
    """What is delivered for the item now: the merged changes that close it, each with its delivery evidence (which
    names the deployed commit and the plugin's reconcile). A new fix, deploy or reconcile changes it."""
    from consumer import checks, waiting

    parts = []
    for sha in sorted(waiting._merged_referencing_pr_commits(repo, issue_number)):
        res = checks.delivered(repo, sha)
        parts.append(f"{sha}:{res.get('evidence', '')}")
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]


def paid_marker(fp: str, failed: bool) -> str:
    return f"<!-- biffo-verifier: paid-run delivered={fp} failed={int(failed)} -->"


def _last_paid_run(repo: str, issue_number: int):
    """(fingerprint, failed, comment body) of the latest paid run marker on the issue, or None."""
    from consumer.owner_comments import fetch_raw_comments, trusted_comments

    last = None
    for c in trusted_comments(fetch_raw_comments(repo, issue_number)):
        body = c.get("body") or ""
        m = MARKER_RE.search(body)
        if m:
            last = (m.group(1), m.group(2) == "1", body)
    return last


def _open_blockers(item: Item, failure_body: str | None) -> list[str]:
    from consumer import waiting

    out = list(waiting.open_waits(item))
    if failure_body:
        for ref in _REF_RE.findall(failure_body):
            target = waiting.resolve_target(item.repo, ref)
            if target is None or target == (item.repo, item.number):
                continue
            label = waiting._fmt(target)
            if label not in out and not waiting.is_met(target, item.repo):
                out.append(label)
    return out


UNREADABLE = "the delivery or blocker state could not be read"


def hold_reason(repo: str, issue_number: int, fail_closed: bool = False) -> str | None:
    """Why a paid live check may not start now, or None. Never raises. An unreadable state does not hold, unless
    `fail_closed` (a dispatched dev workflow cannot be taken back once started)."""
    try:
        item = Item(repo, issue_number)
        last = _last_paid_run(repo, issue_number)
        failed = bool(last and last[1])
        blockers = _open_blockers(item, last[2] if failed else None)
        if blockers:
            return f"blocked by open {', '.join(blockers)}"
        if failed and fingerprint(repo, issue_number) == last[0]:
            return NO_NEW_DELIVERY
    except Exception:  # noqa: BLE001
        return UNREADABLE if fail_closed else None
    return None


def gate_dispatch(repo: str, issue_number: int, paid: bool) -> str | None:
    """None when a dev workflow dispatch may start; otherwise the "WAITING: ..." outcome (the item now waits naming
    the unmet condition, nothing dispatched). A dispatch that is not paid is never held. Fails closed: an unreadable
    delivery or blocker state holds a paid dispatch."""
    if not paid:
        return None
    from consumer import verify, waiting

    undelivered = verify.delivery_gate(repo, issue_number)
    if undelivered is not None:
        return undelivered
    why = hold_reason(repo, issue_number, fail_closed=True)
    if why is None:
        return None
    ok = waiting.wait_until(Item(repo, issue_number), f"Waiting to dispatch a paid dev workflow: {why}", RECHECK_SECONDS)
    return (f"WAITING: no paid dev workflow dispatched: {why}" if ok
            else f"NONE: no paid dev workflow dispatched: {why}")


def gate(repo: str, issue_number: int, items: list[str]) -> tuple[list[str], str | None, str]:
    """(items to run, outcome, note). Read-only items always run. When paid items are held, `outcome` is the
    "WAITING: ..." string when nothing is left to run (the item now waits), else None and `note` tells the verifier
    which items were held (to record unverifiable). Returns (items, None, "") when none is held."""
    paid = [i for i in items if is_paid(i)]
    if not paid:
        return items, None, ""
    why = hold_reason(repo, issue_number)
    if why is None:
        return items, None, ""
    from consumer import waiting

    rest = [i for i in items if i not in paid]
    if rest:
        note = ("\n\nPaid items HELD, not run (they start LLM runs and the path is known to be broken: "
                f"{why}); record each as unverifiable and start no agent run or model call:\n"
                + "\n".join(f"- {i}" for i in paid))
        return rest, None, note
    reason = f"Waiting to start a paid live check: {why}"
    item = Item(repo, issue_number)
    ok = waiting.wait_until(item, reason, RECHECK_SECONDS)
    return [], (f"WAITING: no paid live check started: {why}" if ok else f"NONE: no paid live check started: {why}"), ""


def fingerprint_safe(repo: str, issue_number: int) -> str:
    try:
        return fingerprint(repo, issue_number)
    except Exception:  # noqa: BLE001
        return ""


def run_marker(fp: str | None, record_text: str) -> str:
    """The marker line to append to the evidence comment of a run that included paid items ("" otherwise)."""
    if fp is None:
        return ""
    from consumer.live_done_when import FAIL, parse_record

    rec = parse_record(record_text)
    return "\n" + paid_marker(fp, rec is not None and rec.overall == FAIL)
