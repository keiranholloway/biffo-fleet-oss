"""Reads the owner/maintainer's own comments on an issue -- the mechanism half of the fix for
a real, recurring trap: a human posting a correction as an issue COMMENT (the natural way to
reply on GitHub, the same way this pipeline's own prosecutor/decide.py conversations happen)
was invisible to every automated re-check, because triage/implementer/closer briefs only ever
carried the issue's title and body, never its comments. A real, recurring cost: issues that
got a human correction posted as a comment kept
re-producing the identical stale needs-human/failure reasoning on every subsequent pass.

Triage, the implementer, and the closer all
read the issue's comments written by a human repo owner/maintainer, excluding the fleet's own
comments -- kept bounded by author, not by a sliding time window. The process half of this
fix (the DOCUMENTED, enforced way to actually resolve a needs-human issue is "edit the issue
body", never a comment alone) lives in the clear-blocked skill, not here.
"""
from __future__ import annotations

import json
import re
import subprocess
from typing import NamedTuple

from consumer import config, gh_app, reads
from consumer.credentials import env_for

# GitHub's own authorAssociation vocabulary for "this commenter has real standing on this
# repo": OWNER covers a personal-repo owner and an org's own owner
# account (the configured owner logins are matched by login too); MEMBER/
# COLLABORATOR cover anyone else with real write access. CONTRIBUTOR/FIRST_TIME_CONTRIBUTOR/
# NONE are deliberately excluded -- an issue filer (or anyone else) with no real standing on
# the repo is not the "owner/maintainer" the fix's own decision text names.
OWNER_LOGINS = config.get().owner_logins  # [owners] logins
OWNER_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})


def log(msg: str) -> None:
    print(msg, flush=True)


def _run(args: list[str], env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, env=env, capture_output=True, text=True)


# Every login the fleet has ever written as: the App bot, and the old PAT accounts (real user accounts, kept so
# history written before the App switch is still recognised as the fleet's own). Never the bare App slug: a user
# could register it.
LEGACY_FLEET_LOGINS = config.get().legacy_fleet_logins  # [owners] legacy_fleet_logins
KNOWN_FLEET_LOGINS = frozenset({gh_app.BOT_LOGIN, *LEGACY_FLEET_LOGINS})


def fleet_bot_login(repo_full_name: str) -> str | None:
    """The login the fleet posts as: always the GitHub App bot. (Not derived via `gh api
    user`: an installation token has no user, so that call is refused.) Authorship checks
    should use is_fleet_login(), which also recognises the legacy PAT logins for history."""
    return gh_app.BOT_LOGIN


def is_fleet_login(
    login: str | None, bot_login: str | None = None, *, account_type: str | None = None, account_id: int | None = None
) -> bool:
    """Whether an account is the fleet's own: the App bot (`<slug>[bot]`, of type `Bot` where the payload says;
    or the configured bot user id) or a configured legacy user account. The bare `<slug>` is the App only when
    the payload types it `Bot` (GraphQL): on its own it can be a user account anyone registered."""
    if gh_app.BOT_USER_ID and account_id == gh_app.BOT_USER_ID:
        return True
    if not login:
        return False
    slug = gh_app.BOT_LOGIN.removesuffix("[bot]")
    if login.startswith("app/"):  # `gh pr list --json author` for an App; no user login can hold a "/"
        return login == f"app/{slug}"
    if login == slug:
        return account_type == "Bot"
    if login == gh_app.BOT_LOGIN:
        return account_type in (None, "Bot")
    return login in LEGACY_FLEET_LOGINS or login == bot_login


def is_fleet_actor(who: dict | None, bot_login: str | None = None) -> bool:
    """is_fleet_login() of an account object: REST/webhook (`login`, `type`, `id`), GraphQL (`login`,
    `__typename`, `databaseId`) or `gh pr list --json author` (`login`)."""
    if not isinstance(who, dict):
        return False
    login = who.get("login")
    account_id = next((who[k] for k in ("id", "databaseId") if isinstance(who.get(k), int)), None)
    return is_fleet_login(
        login if isinstance(login, str) else None,
        bot_login,
        account_type=who.get("type") or who.get("__typename"),
        account_id=account_id,
    )


def comment_author(comment: dict) -> dict | None:
    """The author object of a comment: `author` (fetch_raw_comments()) or `user` (the REST API). None when no
    login can be read."""
    for key in ("author", "user"):
        who = comment.get(key)
        if isinstance(who, dict) and isinstance(who.get("login"), str) and who["login"]:
            return who
    return None


def comment_login(comment: dict) -> str | None:
    """The author's login of a comment, None when it cannot be read."""
    who = comment_author(comment)
    return who["login"] if who else None


def is_fleet_comment(comment: dict, bot_login: str | None = None) -> bool:
    return is_fleet_actor(comment_author(comment), bot_login)


def trusted_comments(comments, *, owners: bool = False, bot_login: str | None = None) -> list[dict]:
    """THE author filter for every reader that takes state, a plan, a verdict or a de-duplication marker from a
    comment: on a public repo anyone can post a comment carrying a marker. Keeps, in order, the comments the
    fleet wrote and, with `owners=True`, those of an owner/maintainer too. A comment with no readable author is
    dropped."""
    return [c for c in comments or [] if isinstance(c, dict)
            and (is_fleet_comment(c, bot_login) or (owners and is_owner_comment(c, bot_login)))]


def trusted_issues(issues, *, owners: bool = False) -> list[dict]:
    """The same author filter for every lookup that takes a de-duplication marker or title from a list of issues:
    on a public repo anyone can open an issue carrying either. A row needs its `author` (`gh ... --json author`,
    which carries no association, so only a configured owner login counts as an owner there) or its `user` and
    `author_association` (the REST API). Markers are the fleet's: pass `owners=True` only where an owner-filed
    issue is meant to count."""
    return trusted_comments(issues, owners=owners)


def fleet_bodies(comments: list[dict] | None) -> list[str]:
    """The bodies of the fleet's own comments among fetch_raw_comments() output, oldest first; [] when it could
    not be read."""
    return [c.get("body") or "" for c in trusted_comments(comments)]


def is_owner_comment(comment: dict, bot_login: str | None) -> bool:
    """True if `comment` (either shape: fetch_raw_comments()'s {"author": {...}, "authorAssociation": ...} or
    the REST API's {"user": {...}, "author_association": ...}) was written by a
    human repo owner/maintainer -- never the fleet's own comment, whatever its association happens to read as.
    """
    login = comment_login(comment)
    if not login:
        return False
    if is_fleet_comment(comment, bot_login):
        return False
    # By login too: a private org membership reads back as CONTRIBUTOR under the App's token.
    if login.lower() in {o.lower() for o in OWNER_LOGINS}:
        return True
    return (comment.get("authorAssociation") or comment.get("author_association")) in OWNER_ASSOCIATIONS


_STALLED_ANSWER = re.compile(
    r"^\W*(?:#+\s*)?option:\s*(?:keep waiting 48h|close as not needed|re-run)\b", re.I)


def is_stalled_answer(comment: dict) -> bool:
    """True for an owner's answer to a Stalled escalation (`Keep waiting 48h`, `Close as not needed`, `Re-run`):
    a decision about the wait, never a scope for the implementer."""
    body = (comment.get("body") or "").strip()
    return bool(_STALLED_ANSWER.match(body))


def filter_owner_comments(comments: list[dict], bot_login: str | None) -> list[dict]:
    """Pure filtering step, kept separate from the live gh calls below so it's testable
    without a real GitHub credential or network access -- this is what a unit test proves a
    bot-authored comment is excluded from and an owner comment is included in.
    """
    return [c for c in comments if is_owner_comment(c, bot_login) and not is_stalled_answer(c)]


def _normalised(comment: dict) -> dict:
    """A REST comment, also carrying the `author`/`authorAssociation`/`createdAt`/`url` names readers use."""
    user = comment.get("user")
    return {
        **comment,
        "author": {k: user.get(k) for k in ("login", "type", "id")} if isinstance(user, dict) else None,
        "authorAssociation": comment.get("author_association"),
        "createdAt": comment.get("created_at"),
        "url": comment.get("html_url"),
    }


def fetch_raw_comments(repo_full_name: str, issue_number: int) -> list[dict] | None:
    """Every comment on an issue or PR, oldest first, from the REST API: `gh ... --json comments` gives the App's
    login bare and no account type, so its author cannot be identified. None when it cannot be read. A re-read of
    unchanged comments is a 304 (reads.conditional_get()), which costs no rate limit."""
    result = reads.conditional_get(
        _run, ["gh", "api", "--paginate", f"repos/{repo_full_name}/issues/{issue_number}/comments?per_page=100"],
        env_for(repo_full_name),
    )
    if result.returncode != 0:
        return None
    rows = reads.json_rows(result.stdout)
    if rows is reads.COULD_NOT_READ:
        return None
    try:
        return [_normalised(row) for row in rows]
    except (TypeError, AttributeError):
        return None


def with_comments(repo_full_name: str, rows) -> list[dict]:
    """The rows of a `gh issue|pr list`, each with `comments` from fetch_raw_comments() (None when that item's
    could not be read). [] when `rows` is not a list."""
    out = []
    if not isinstance(rows, list):  # a listing that failed is not "no items": logged, and read again next pass
        log(f"owner_comments: the listing of {repo_full_name} could not be read: no items this pass")
    for row in rows if isinstance(rows, list) else []:
        try:
            comments = fetch_raw_comments(repo_full_name, int(row["number"]))
        except (RuntimeError, OSError) as e:  # no token for the owner, gh not runnable
            log(f"owner_comments: comments of {repo_full_name}#{row['number']} could not be read: {e!r}")
            comments = None
        out.append({**row, "comments": comments})
    return out


def fetch_owner_comments(repo_full_name: str, issue_number: int, *, strict: bool = False):
    """The whole live pipeline: fetch every comment on the issue, keep only the ones a
    human repo owner/maintainer actually wrote, in GitHub's own chronological order --
    oldest first, "newest last", matching format_owner_comments_section()'s own section
    label. Never raises: a gh failure or malformed response degrades to "no owner comments
    found" (empty list), the same shape as genuinely having none -- a missing correction is
    a worse failure than a silently absent one, but this must never crash triage/implement/
    closure over it. With `strict`, a failed read is COULD_NOT_READ instead, for a caller that defers.
    """
    from consumer.reads import COULD_NOT_READ

    comments = fetch_raw_comments(repo_full_name, issue_number)
    if comments is None:
        return COULD_NOT_READ if strict else []
    bot_login = fleet_bot_login(repo_full_name)
    return filter_owner_comments(comments, bot_login)


def format_owner_comments_section(comments: list[dict]) -> str:
    """The brief's own separate, clearly labelled section -- "Owner decisions /
    corrections (newest last)" -- plus the precedence rule every one of the three agent
    briefs (triage.md, implementer.md, closer.md) now also states in words: an owner
    comment overrides the body where they conflict. Empty string (no section at all) when
    there are no owner comments, so an issue with none reads exactly as it did before this
    existed.
    """
    if not comments:
        return ""
    lines = []
    for c in comments:
        login = (c.get("author") or {}).get("login") or "unknown"
        created = c.get("createdAt") or ""
        body = (c.get("body") or "").strip()
        when = f"{created} " if created else ""
        lines.append(f"- {when}@{login}: {body}")
    return (
        "\n\nOwner decisions / corrections (newest last):\n\n"
        + "\n".join(lines)
        + "\n\nAn owner comment overrides the body where they conflict."
    )


class OwnerInput(NamedTuple):
    """What the owner has said about an item: their comments (oldest first) on the issue and on
    its linked PR(s), the reason recorded on the item's fleet-record (why it is held), and their answers
    to the fleet's decision proposals (decision_reply.answers()) on the item and on the item it was
    `Filed from` (each with `source`: "" for the item itself, else the source's `repo#N`)."""

    comments: list
    reason: str
    answers: tuple = ()

    def section(self) -> str:
        """The brief section: the owner comments (see format_owner_comments_section), their answers to
        decisions, then the record reason. Empty when there is none of them."""
        from consumer.decision_reply import format_answer

        text = format_owner_comments_section(self.comments)
        if self.answers:
            lines = [format_answer(a) + (f"\n  (given on {a['source']}, the issue this was filed from)"
                                         if a.get("source") else "") for a in self.answers]
            text += (
                "\n\nThe owner's answers to the fleet's decision proposals (newest last; a chosen option's "
                "full text follows its answer):\n" + "\n".join(lines)
                + "\n\nTreat each answer as the settled decision: do not ask about it again, and proceed with it. "
                  "Raise only what is genuinely new."
            )
        if self.reason:
            text += f"\n\nWhy the fleet is holding this item (its record): {self.reason}"
        return text

    def inputs(self) -> str:
        """section() without the record's reason, for a run's fingerprint (no_verdict.input_key()): the fleet
        writes that reason, so a wait it records would otherwise read as a changed input."""
        return self._replace(reason="").section()

    def newest_answer(self) -> dict | None:
        own = [a for a in self.answers if not a.get("source")]
        return max(own, key=lambda a: a["at"], default=None)


_FILED_FROM = re.compile(r"^Filed from ([\w.-]+/[\w.-]+)#(\d+)\b", re.MULTILINE)


def _filed_from(repo_full_name: str, number: int):
    """(repo, number) the issue says it was `Filed from`; None when it says none; COULD_NOT_READ when its body could
    not be read."""
    from consumer.reads import COULD_NOT_READ

    result = _run(["gh", "issue", "view", str(number), "--repo", repo_full_name, "--json", "body", "--jq", ".body"],
                  env=env_for(repo_full_name))
    if result.returncode != 0:
        return COULD_NOT_READ
    m = _FILED_FROM.search(result.stdout or "")
    return (m.group(1), int(m.group(2))) if m else None


def item_answers(repo_full_name: str, number: int, *, strict: bool = False):
    """The owner's answers on one issue (decision_reply.answers() over its live comments). Never raises. A failed read
    is [] ("no answers"), unless `strict`: then it is COULD_NOT_READ, for a caller that would act on there being none
    (post a proposal, ask again) and defers instead."""
    from consumer.decision_reply import answers
    from consumer.reads import COULD_NOT_READ

    try:
        comments = fetch_raw_comments(repo_full_name, number)
        if strict and comments is None:
            return COULD_NOT_READ
        return answers(comments or [], fleet_bot_login(repo_full_name))
    except Exception:  # noqa: BLE001
        return COULD_NOT_READ if strict else []


def _linked_prs(repo_full_name: str, issue_number: int):
    """The PRs that reference the issue; COULD_NOT_READ when they cannot be listed (never "none")."""
    from consumer.issue_ref import find_referenced_issue
    from consumer.reads import COULD_NOT_READ

    result = _run(
        ["gh", "pr", "list", "--repo", repo_full_name, "--state", "all", "--search", f"#{issue_number}",
         "--limit", "50", "--json", "number,body,headRefName"],
        env=env_for(repo_full_name),
    )
    if result.returncode != 0:
        return COULD_NOT_READ
    try:
        rows = json.loads(result.stdout)
    except json.JSONDecodeError:
        return COULD_NOT_READ
    if not isinstance(rows, list):
        return COULD_NOT_READ
    return [int(r["number"]) for r in rows
            if isinstance(r, dict) and find_referenced_issue(r.get("body"), r.get("headRefName")) == issue_number]


def _issue_of_pr(repo_full_name: str, pr_number: int):
    """The issue the PR references; None when it references none; COULD_NOT_READ when the PR could not be read."""
    from consumer.issue_ref import find_referenced_issue
    from consumer.reads import COULD_NOT_READ

    result = _run(
        ["gh", "pr", "view", str(pr_number), "--repo", repo_full_name, "--json", "body,headRefName"],
        env=env_for(repo_full_name),
    )
    if result.returncode != 0:
        return COULD_NOT_READ
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        return COULD_NOT_READ
    if not isinstance(data, dict):
        return COULD_NOT_READ
    return find_referenced_issue(data.get("body"), data.get("headRefName"))


def owner_input(item) -> OwnerInput:
    """The one place every agent brief gets the owner's input from. `item` is a
    consumer.transition.Item (repo, number, kind). For an issue: the owner's comments on it and on
    each PR that references it. For a PR: its own and its referenced issue's. Plus the item's
    record reason. Nothing that cannot be read is "no owner input" (an agent would run without the owner's latest
    correction or answer): the item's own comments or record, the lookup of its linked PRs or issue, a linked item's
    comments, and an issue's own answers or body. The dispatch is then left for redelivery (pool.RecordUnread). Only
    the answers on the issue it was `Filed from`, which may be in a repo the fleet cannot read, are left out."""
    from consumer import pool
    from consumer.reads import COULD_NOT_READ
    repo, number = item.repo, item.number
    is_pr = getattr(item, "kind", "issue") == "pr"
    link_unread = False
    try:
        if is_pr:
            linked = _issue_of_pr(repo, number)
            link_unread = linked is COULD_NOT_READ
            numbers = [number] + ([linked] if linked is not None and not link_unread else [])
        else:
            linked = _linked_prs(repo, number)
            link_unread = linked is COULD_NOT_READ
            numbers = [number] + ([] if link_unread else linked)
    except Exception:  # noqa: BLE001
        numbers = [number]
        link_unread = True
    if fetch_raw_comments(repo, number) is None:
        pool.defer(f"{repo}#{number}: its comments could not be read, so the owner's input is unknown",
                   pool.RecordUnread)
    if link_unread:  # not "nothing linked": the owner's comments there would be missing from the brief
        linked_what = "the issue it references" if is_pr else "its linked PRs"
        pool.defer(f"{repo}#{number}: {linked_what} could not be looked up, so the owner's input is unknown",
                   pool.RecordUnread)
    comments: list[dict] = []
    for n in dict.fromkeys(numbers):
        try:
            found = fetch_owner_comments(repo, n, strict=True)
        except Exception:  # noqa: BLE001
            found = COULD_NOT_READ
        if found is COULD_NOT_READ:
            pool.defer(f"{repo}#{number}: the comments of #{n} could not be read, so the owner's input is unknown",
                       pool.RecordUnread)
        comments += found
    comments.sort(key=lambda c: c.get("createdAt") or "")
    reason = ""
    try:
        from consumer import waiting

        _, rec = waiting.find_record(item)
        if waiting.unknown(rec):
            pool.defer(f"{repo}#{number}: its record could not be read, so the owner's decision is unknown",
                       pool.RecordUnread)
        reason = (rec or {}).get("reason") or ""
        choice = (rec or {}).get("choice")
        if isinstance(choice, dict) and choice.get("option"):
            reason += ("\n\n" if reason else "") + (
                f"The owner decided: {choice['option']}. Carry this decision out as this item's scope. "
                f"{choice.get('decision') or ''}").strip()
    except pool.AgentDeferred:
        raise
    except Exception:  # noqa: BLE001
        pass
    given: list[dict] = []
    if getattr(item, "kind", "issue") != "pr":
        given = item_answers(repo, number, strict=True)
        try:
            source = _filed_from(repo, number)
        except Exception:  # noqa: BLE001
            source = COULD_NOT_READ
        if given is COULD_NOT_READ or source is COULD_NOT_READ:
            pool.defer(f"{repo}#{number}: its owner answers or body could not be read, so the owner's input is unknown",
                       pool.RecordUnread)
        if source and source != (repo, number):
            given = [{**a, "source": f"{source[0]}#{source[1]}"} for a in item_answers(*source)] + given
    return OwnerInput(comments, reason, tuple(given))
