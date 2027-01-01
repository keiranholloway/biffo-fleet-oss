"""The held list (ADR-0021): one issue naming every held review finding and fleet fault, approved in bulk.

`update()` runs from the poller's check pass. It files or edits in place one issue titled "Fleet held items" in the
fleet repo, listing the held items of every enabled repo by severity, each with its link, title and age. With no
`[repos] fleet`, each enabled repo gets the list of its own items. It is not work: nothing is dispatched for it, and
it closes itself when nothing is held. What is held is read from each issue as created
(capability_gap.is_fault_row()), never from a label.

`reply()` is an owner's comment on it: the items it names are approved through poll.release_finding(), the step an
approval on the issue itself takes. A name that is unknown, ambiguous or no longer held approves nothing, and a fleet
fault is only linked to.
"""

from __future__ import annotations

import re
import subprocess
import time
from datetime import datetime

from consumer import (
    capability_gap,
    intake,
    liveness,
    owner_answer,
    pool,
    reports,
    waiting,
)
from consumer.branding import PRODUCT_NAME
from consumer.credentials import env_for
from consumer.issue_state import STATE_NEEDS_HUMAN
from consumer.owner_comments import fleet_bot_login, is_owner_comment
from consumer.repos import load_enabled_repos

TITLE = "Fleet held items"
MAX_BODY = 60000
_FAULT_SEVERITY_RE = re.compile(r"^FLEET FAULT \((\w+)\): ")
_NAME_RE = re.compile(
    r"https?://github\.com/(?P<url>[\w.-]+/[\w.-]+)/issues/(?P<unum>\d+)/?"
    r"|(?<![\w./-])(?P<repo>[\w.-]+(?:/[\w.-]+)?)?#(?P<num>\d+)"
)


def log(msg: str) -> None:
    print(msg, flush=True)


def is_held_list(repo_full_name: str, title: str | None) -> bool:
    return reports.holds_reports(repo_full_name) and (title or "").strip() == TITLE


def is_report(repo_full_name: str, title: str | None) -> bool:
    """One of the fleet's own report issues (liveness, the held list): every route skips it."""
    return liveness.is_liveness_issue(repo_full_name, title) or is_held_list(
        repo_full_name, title
    )


def _severity(repo: str, row: dict) -> str:
    title, body = row.get("title") or "", row.get("body") or ""
    if capability_gap.is_fleet_capability_issue(repo, title, body):
        m = _FAULT_SEVERITY_RE.match(title)
        found = [m.group(1)] if m else []
    else:
        found = [level for _, level in capability_gap.HELD_FINDING_RE.findall(body)]
    return capability_gap.highest_severity(found)  # none given: Standard


def collect(repos) -> tuple[list[dict], list[str]]:
    """(the held items of `repos`, highest severity then oldest first; the repos that could not be read)."""
    items: list[dict] = []
    unread: list[str] = []
    for repo in sorted(repos):
        try:
            rows = capability_gap.list_open_issues(repo)
        except Exception as e:  # noqa: BLE001
            log(f"held list: could not list {repo}: {e!r}")
            rows = None
        if rows is None:  # not "nothing held"
            unread.append(repo)
            continue
        for row in rows:
            if (
                is_report(repo, row.get("title"))
                or not capability_gap.is_fault_row(repo, row)
                or intake.may_reuse(repo, int(row["number"]), row.get("labels") or [])
                is not True
            ):
                continue
            items.append(
                {
                    "repo": repo,
                    "number": int(row["number"]),
                    "title": row.get("title") or "",
                    "url": row.get("html_url")
                    or f"https://github.com/{repo}/issues/{row['number']}",
                    "created": row.get("created_at"),
                    "severity": _severity(repo, row),
                    "fault": capability_gap.is_fleet_capability_issue(
                        repo, row.get("title"), row.get("body")
                    ),
                }
            )
    items.sort(
        key=lambda i: (
            capability_gap.SEVERITIES.index(i["severity"]),
            str(i["created"] or "~"),
            i["repo"],
            i["number"],
        )
    )
    return items, unread


def _age(created, now: float) -> str:
    try:
        seconds = now - datetime.fromisoformat(str(created)).timestamp()
    except ValueError:
        return "age unknown"
    return (
        f"{int(seconds // 86400)}d"
        if seconds >= 86400
        else f"{int(max(seconds, 0) // 3600)}h"
    )


def format_list(items: list[dict], unread: list[str], now: float) -> str:
    head = (
        "Everything held for the owner, highest severity first. This is a list, not work: nothing is dispatched "
        "for it, and it is edited in place on every check pass.\n\nTo approve review findings, an owner replies "
        "with their names, for example `Approve owner/repo#1, owner/repo#2`. A fleet fault is listed to link to "
        "it: approving it here changes nothing.\n\n"
    )
    tail = (
        f"\n\nUnread (could not be read, so these may hold more than is listed): {', '.join(unread)}"
        if unread
        else ""
    ) + f"\n\n(via {PRODUCT_NAME})"
    lines: list[str] = []
    size = len(head) + len(tail) + 100
    for i in items:
        title = (
            i["title"].replace("@", "@\u200b").replace("<!--", "<! --")
        )  # no mention, no marker
        line = (
            f"- **{i['severity']}** [{i['repo']}#{i['number']}]({i['url']}) "
            f"({'fleet fault' if i['fault'] else 'review finding'}, {_age(i['created'], now)}): {title}"
        )
        size += len(line) + 1
        if size > MAX_BODY:
            lines.append(
                f"- {len(items) - len(lines)} more, lower in the order, do not fit"
            )
            break
        lines.append(line)
    return head + ("\n".join(lines) or "Nothing held in what could be read.") + tail


def _publish(repo: str, items: list[dict], unread: list[str], now: float) -> str:
    """Files, edits or closes the one list in `repo`."""
    listing = capability_gap.list_open_issues(repo)
    if listing is None:  # not "no list open"
        return "the open issues could not be read: the list is left as it is"
    existing = None
    for issue in listing:
        if (
            issue.get("title") == TITLE
            and intake.may_reuse(repo, int(issue["number"]), issue.get("labels") or [])
            is True
        ):
            existing = int(issue["number"])
    if not items and not unread:
        if existing is None:
            return "nothing held"
        closed = liveness._edit(
            repo,
            existing,
            ["close", "--comment", f"Nothing is held.\n\n(via {PRODUCT_NAME})"],
        )
        return f"nothing held, {'closed' if closed else 'could not close'} #{existing}"
    body = format_list(items, unread, now)
    number = capability_gap.file_capability_gap(
        TITLE, body, comment_existing=False, repo=repo
    )
    if number is None or (
        existing is not None
        and not liveness._edit(repo, number, ["edit", "--body", body])
    ):
        return "the list could not be written"
    return f"{len(items)} held, listed in #{number}" + (
        f"; unread: {', '.join(unread)}" if unread else ""
    )


def update(repos=None, now: float | None = None) -> str:
    """Brings the list up to date (with no fleet repo, each enabled repo's own). Returns an outcome; never raises."""
    try:
        now = time.time() if now is None else now
        repos = sorted(load_enabled_repos()) if repos is None else list(repos)
        fleet = capability_gap.FLEET_REPO
        groups = (
            [(fleet, set(repos) | {fleet})]
            if fleet
            else [(repo, {repo}) for repo in repos]
        )
        outcomes = []
        for where, listed in groups:
            try:
                outcomes.append(f"{where}: {_publish(where, *collect(listed), now)}")
            except Exception as e:  # noqa: BLE001 -- one repo's failure never costs another its list
                outcomes.append(f"{where}: failed: {e!r}")
        return "; ".join(outcomes) or "no repo is enabled"
    except Exception as e:  # noqa: BLE001
        log(f"held list: update failed: {e!r}")
        return f"update failed: {e!r}"


def named_items(text: str) -> tuple[list[tuple[str, int]], str]:
    """(the items `text` names as (repo, repo name or "", number), in order and once each; the rest of the text)."""
    names = [
        ((m["url"] or m["repo"] or ""), int(m["unum"] or m["num"]))
        for m in _NAME_RE.finditer(text or "")
    ]
    return list(dict.fromkeys(names)), _NAME_RE.sub(" ", text or "")


def _approves(rest: str) -> bool:
    """True when what is left beside the names is nothing but list punctuation, or an approval. A question, a
    rejection or a condition approves nothing."""
    rest = re.sub(r"[\[\]()]", " ", rest)  # a name copied from the list is a link
    if not re.sub(r"\band\b|[\s,;&.:*`_>-]+", "", rest, flags=re.IGNORECASE):
        return True
    return owner_answer.states_approval(re.sub(r"[:&]", ",", rest))


def _fits(name: str, repo: str) -> bool:
    name, repo = name.casefold(), repo.casefold()
    return not name or name == repo or ("/" not in name and repo.split("/")[-1] == name)


def reply(repo: str, number: int, comment: dict, context: str) -> str | None:
    """An owner's comment on the list issue `repo`#`number`: approves the findings it names and answers each name."""
    if not is_owner_comment(comment, fleet_bot_login(repo)):
        log(
            f"held list: {context} -- comment on {repo}#{number} is not an owner's, ignoring"
        )
        return None
    names, rest = named_items(comment.get("body") or "")
    if not names:
        if not owner_answer.states_approval(rest):
            return None
        return _answer(
            repo, number, ["Nothing approved: the reply names no item."], context
        )
    if not _approves(rest):
        return _answer(
            repo,
            number,
            [
                (
                    "Nothing approved: the reply is not only an approval and the names of items. "
                    "Reply for example `Approve owner/repo#1, owner/repo#2`."
                )
            ],
            context,
        )
    fleet = capability_gap.FLEET_REPO
    repos = set(load_enabled_repos()) | {fleet} if fleet else {repo}
    items, unread = collect(repos)
    note = f"Approved in a reply on the held list (comment {comment.get('id')})."
    answers = [
        f"- `{name}#{n}`: {_approve(name, n, repos, items, unread, note, context)}"
        for name, n in names
    ]
    return _answer(repo, number, answers, context)


def _approve(
    name: str,
    number: int,
    repos: set,
    items: list[dict],
    unread: list[str],
    note: str,
    context: str,
) -> str:
    """What became of one name."""
    from consumer import poll  # lazy: poll imports this module
    from consumer.transition import Item

    matches = [i for i in items if i["number"] == number and _fits(name, i["repo"])]
    hidden = [r for r in unread if _fits(name, r)]
    if len(matches) > 1:
        return "ambiguous, nothing approved. It could be " + " or ".join(
            f"`{i['repo']}#{number}`" for i in matches
        )
    if hidden and (
        "/" not in name or not matches
    ):  # an unread repo may hold another item of this name
        return f"nothing approved: {', '.join(hidden)} could not be read. Name it as `owner/repo#N`, or reply again"
    if matches and matches[0]["fault"]:
        return f"a fleet fault: approval here changes nothing and dispatches nothing. See {matches[0]['url']}"
    released = None
    for target in (
        [matches[0]["repo"]] if matches else sorted(r for r in repos if _fits(name, r))
    ):
        row = waiting._gh_json(target, ["api", f"repos/{target}/issues/{number}"])
        if not isinstance(row, dict):
            if matches:
                return "nothing approved: the issue could not be read, reply again"
            continue
        body, is_open = (
            row.get("body") or "",
            str(row.get("state") or "").lower() == "open",
        )
        labels = {l.get("name") for l in row.get("labels") or []}
        # This same comment approved it, and its delivery was cut off before triage ran.
        again = is_open and note in body and STATE_NEEDS_HUMAN in labels
        held = is_open and capability_gap.is_held_finding(target, body)
        if again or (matches and held):
            item = Item(target, number)
            try:
                if again:
                    branch = poll._default_branch(target)
                    if not branch:
                        pool.defer(
                            f"{target}#{number}: its default branch could not be read",
                            pool.RecordUnread,
                        )
                    poll.retriage_parked_issue(
                        target, number, row.get("title") or "", body, branch, context
                    )
                else:
                    poll.release_finding(
                        item,
                        {"title": row.get("title") or "", "body": body},
                        None,
                        context,
                        note,
                    )
            except pool.AgentDeferred:
                raise
            except Exception as e:  # noqa: BLE001 -- one item's failure never costs the others their approval
                log(f"held list: {context} -- {target}#{number}: {e!r}")
                return f"failed for `{target}#{number}`: {type(e).__name__}. Reply `Approve` on the issue itself"
            return f"approved `{target}#{number}`"
        if (
            note in body
        ):  # this same comment released it, on a delivery that was cut off later
            return f"approved `{target}#{number}`"
        if "Approved by the owner: " in body or (
            not is_open and capability_gap.is_fault_row(target, row)
        ):
            released = target
    if released or matches:
        return "already released or closed, nothing to approve"
    return "unknown, no held item has this name"


def _answer(repo: str, number: int, lines: list[str], context: str) -> str:
    text = "\n".join(lines)
    log(f"held list: {context} -- reply on {repo}#{number}:\n{text}")
    posted = subprocess.run(
        [
            "gh",
            "issue",
            "comment",
            str(number),
            "--repo",
            repo,
            "--body",
            f"{text}\n\n(via {PRODUCT_NAME})",
        ],
        env=env_for(repo),
        check=False,
        capture_output=True,
        text=True,
    )
    if posted.returncode != 0:
        log(
            f"held list: {context} -- the answer on {repo}#{number} could not be posted"
        )
    return text
