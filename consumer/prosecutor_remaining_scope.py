"""Remaining-scope filing: when the prosecutor returns SURVIVES-INCOMPLETE, it states
what is still missing in a `### Remaining scope` block; this module files that as its own
issue in the same repo, referencing the PR, so the gap is tracked instead of living only as
prose in the needs-human PR comment.

Sibling to consumer/prosecutor_defects.py -- same shape, different concern. Never reads or
acts on the verdict token and never touches the merge/hold decision.
"""
from __future__ import annotations
from consumer.branding import PRODUCT_NAME

import hashlib
import json
import re
import subprocess

from consumer import capability_gap, fences, intake, review_round
from consumer.credentials import env_for
from consumer.filing_failure import preserve_failed_filing
from consumer.owner_comments import fetch_raw_comments, fleet_bodies, trusted_issues
from consumer.reads import COULD_NOT_READ

SCOPE_HEADER = re.compile(r"^### Remaining scope\s*$", re.MULTILINE)
ANY_BLOCK_HEADER = re.compile(
    r"^### (?:Remaining scope|Unrelated defect found|Confidence|Could not run tests)\s*$", re.MULTILINE
)
FILED_MARKER = "<!-- prosecutor-remaining-scope:filed -->"
FORK_MARKER_RE = re.compile(r"<!-- remaining-scope-fork parent:(\S+) hash:([0-9a-f]+) -->")
PENDING_MARKER_RE = re.compile(r"<!-- remaining-scope-pending hash:([0-9a-f]+) -->")

KIND_CODE = "code"
KIND_OWNER = "owner-only"
KIND_LIVE = "live-only"

_OWNER_SIGNALS = re.compile(
    r"\b(owner|admin(?:istrator)?|credentials?|admin settings?|repo settings?|secrets?|"
    r"subscribe|webhooks?\b.*\b(?:add|subscribe)|permissions?|org(?:anization)? settings?)\b", re.I)
_LIVE_SIGNALS = re.compile(
    r"\b(live|post-merge|after merge|deployed?|deployment|confirm(?:ed|ation)?|verify|verified|"
    r"delivery|delivered|observe|in the logs?|poll logs?|release[d]?|run in production|"
    r"measure(?:ment)?s?|re-?measure|quote|busy period|df -h)\b", re.I)
_CODE_SIGNALS = re.compile(
    r"\b(implement|add (?:a |an |the )?(?:test|function|handler|check|flag|option)s?|fix the|refactor|"
    r"change the code|code change|update (?:the )?(?:code|tests?|readme|docs?|script)|"
    r"bug|defect|test(?:s)? (?:for|that)|patch the)\b", re.I)
_SUGGESTION = re.compile(r"\b(?:such as|e\.g\.|for example|for instance|or a reaper|if (?:agents|it|they|the)\b)", re.I)
_ORIGINAL_CLAIM = re.compile(r"^\s*Original claim:\s*$", re.I | re.M)


def own_scope_text(body: str) -> str:
    """The remainder's own words: drops the quoted original claim (`> ` lines and the
    `Original claim:` lead-in) and every sentence that is only a suggestion or contingency
    (`such as ...`, `e.g. ...`, `If agents still ...`), which is not scope to implement."""
    kept = [ln for ln in body.splitlines() if not ln.lstrip().startswith(">") and not _ORIGINAL_CLAIM.match(ln)]
    out: list[str] = []
    for ln in kept:
        for sentence in re.split(r"(?<=[.!?])\s+", ln):
            if not _SUGGESTION.search(sentence):
                out.append(sentence)
    return "\n".join(out)


def is_live_criterion(title: str, body: str) -> bool:
    """True when the remainder's own words only ask for a live measurement/observation."""
    text = f"{title}\n{own_scope_text(body)}"
    return bool(_LIVE_SIGNALS.search(text)) and not _CODE_SIGNALS.search(text)


def classify_remainder(title: str, body: str) -> str:
    """KIND_OWNER / KIND_LIVE when the remainder is only owner actions or only
    live/post-merge verification; KIND_CODE otherwise (including when unsure -- an
    unclassifiable remainder is forked as before). An explicit `Kind:` line in the body wins."""
    explicit = re.search(r"^\s*Kind:\s*(owner-only|live-only|code)\s*$", body, re.I | re.M)
    if explicit:
        return explicit.group(1).lower()
    text = f"{title}\n{own_scope_text(body)}"
    if _CODE_SIGNALS.search(text):
        return KIND_CODE
    if _OWNER_SIGNALS.search(text):
        return KIND_OWNER
    if _LIVE_SIGNALS.search(text):
        return KIND_LIVE
    return KIND_CODE


def normalise_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()


def normalise_text(text: str) -> str:
    text = re.sub(r"^\s*Kind:.*$", "", text, flags=re.I | re.M)
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def remainder_hash(title: str, body: str) -> str:
    return hashlib.sha256(normalise_text(f"{title}\n{body}").encode()).hexdigest()[:16]


def fork_marker(parent: int | None, digest: str) -> str:
    return f"<!-- remaining-scope-fork parent:{parent if parent is not None else 'none'} hash:{digest} -->"


def find_existing_fork(repo_full_name: str, title: str, digest: str):
    """An OPEN issue in the repo carrying the same remainder hash (any parent; the fleet's own issues
    only) or the same normalised title (the fleet's or an owner's). One without the intake label never matches
    (intake.may_work_issue()). None when nothing matches. COULD_NOT_READ when
    the search fails: never "no fork", which files the same remainder a second time. Callers file nothing."""
    try:
        result = _run(
            ["gh", "issue", "list", "--repo", repo_full_name, "--state", "open", "--limit", "200",
             "--json", "number,title,body,author,labels"],
            env=env_for(repo_full_name),
        )
    except (RuntimeError, OSError, subprocess.SubprocessError):  # no token for the owner, gh not runnable
        return COULD_NOT_READ
    if result.returncode != 0:
        return COULD_NOT_READ
    try:
        issues = json.loads(result.stdout or "[]")
    except ValueError:
        return COULD_NOT_READ
    if not isinstance(issues, list):
        return COULD_NOT_READ
    want = normalise_title(title)
    for issue in trusted_issues(issues, owners=True):
        m = FORK_MARKER_RE.search(issue.get("body") or "")
        marked = m is not None and m.group(2) == digest and bool(trusted_issues([issue]))
        if (marked or normalise_title(issue.get("title") or "") == want) \
                and intake.may_work_issue(repo_full_name, issue["number"], issue.get("labels") or []) is True:
            return issue["number"]
    return None


def _is_held(repo_full_name: str, number: int) -> bool:
    """True when the issue is held for the owner. False when it cannot be read: the caller then files its own."""
    from consumer.closure import fetch_issue

    issue = fetch_issue(repo_full_name, number)
    return issue is not None and capability_gap.is_fault_row(repo_full_name, issue)


def is_fork_of_fork(parent_body: str, title: str, body: str, digest: str) -> bool:
    """True when the parent issue is itself a remaining-scope fork already carrying this
    same remainder text."""
    if "Follow-up for the remaining scope the prosecutor found" not in parent_body \
            and not FORK_MARKER_RE.search(parent_body):
        return False
    m = FORK_MARKER_RE.search(parent_body)
    if m and m.group(2) == digest:
        return True
    normalised_parent = normalise_text(parent_body)
    normalised_body = normalise_text(body)
    return bool(normalised_body) and normalised_body in normalised_parent


def record_pending(repo_full_name: str, parent: int, kind: str, title: str, body: str, digest: str):
    """Records a non-code remainder as `### Pending` on the linked issue (once per hash). True when it is recorded,
    False when the comment failed. COULD_NOT_READ when the issue's comments could not be read: never "not recorded
    yet" (the Pending comment would be posted a second time); nothing is posted."""
    existing = fetch_raw_comments(repo_full_name, parent)
    if existing is None:
        return COULD_NOT_READ
    marker = f"<!-- remaining-scope-pending hash:{digest} -->"
    if any(marker in body for body in fleet_bodies(existing)):
        return True
    waits = "owner action" if kind == KIND_OWNER else "live/post-merge verification"
    comment = (
        f"<!-- remaining-scope-pending hash:{digest} -->\n"
        f"The prosecutor's remaining scope is {kind}, so no new issue was forked "
        "(it needs no code).\n\n### Pending\n"
        f"- {title} -- waits on: {waits}\n\n{body}"
    )
    result = _run(
        ["gh", "issue", "comment", str(parent), "--repo", repo_full_name, "--body", comment],
        env=env_for(repo_full_name),
    )
    return result.returncode == 0


def _run(args: list[str], env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, env=env, capture_output=True, text=True)


def parse_scope_blocks(text: str) -> list[tuple[str, str]]:
    """Parses '### Remaining scope' blocks into (title, body) pairs -- the exact
    format dispatch.build_brief() now asks for. The line immediately after the header is
    the new issue's title; everything after that (up to the next block, or a trailing
    'VERDICT: ...' line) is its body. A block missing a title or body is dropped, never
    turned into a real issue with a blank field.
    """
    matches = fences.headers(SCOPE_HEADER, text)
    all_headers = [m.start() for m in fences.headers(ANY_BLOCK_HEADER, text)]
    blocks: list[tuple[str, str]] = []
    for match in matches:
        start = match.end()
        # A block ends at the next header of EITHER kind, not just its own.
        end = next((p for p in all_headers if p >= start), len(text))
        block_text = text[start:end]
        block_text = re.sub(r"\n?VERDICT:\s*\S+\s*$", "", block_text).strip()
        lines = block_text.splitlines()
        if not lines:
            continue
        title = lines[0].strip()
        body = "\n".join(lines[1:]).strip()
        if title and body:
            blocks.append((title, body))
    return blocks


def filed_comment_body(repo_full_name: str, pr_number: int):
    """The body of the PR's fleet comment carrying FILED_MARKER (the one post_filed_comment()
    posted), or None if there is none. COULD_NOT_READ when the comments cannot be read: never "none"."""
    try:
        comments = fetch_raw_comments(repo_full_name, pr_number)
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return COULD_NOT_READ
    if comments is None:
        return COULD_NOT_READ
    return "\n".join(body for body in fleet_bodies(comments) if FILED_MARKER in body) or None


def already_filed(repo_full_name: str, pr_number: int):
    """Dedup guard: a PR re-prosecuted after a push (rebase, a fresh commit) would
    otherwise refile the same remaining scope every single time. Checks the PR's own
    comments for this module's own marker, posted by post_filed_comment() below. Named
    limitation, not silently assumed away: a genuinely NEW remaining scope found on a
    later prosecution of the same PR won't get filed once the marker exists -- acceptable
    for this scope, the same trade-off closure.py's own once-per-issue markers make.
    COULD_NOT_READ when the comments cannot be read: never "not filed yet" (it would refile). The pipeline files
    nothing then, as prosecutor_defects.already_filed() does.
    """
    body = filed_comment_body(repo_full_name, pr_number)
    return COULD_NOT_READ if body is COULD_NOT_READ else body is not None


def filed_issue_links(repo_full_name: str, pr_number: int):
    """The forked issues ('#N: title' lines) listed in the PR's filed-marker comment, or
    None if the marker is absent. COULD_NOT_READ when the comments cannot be read: never "absent"."""
    body = filed_comment_body(repo_full_name, pr_number)
    if body is COULD_NOT_READ:
        return COULD_NOT_READ
    if body is None:
        return None
    return re.findall(r"^- (#\d+: .*)$", body, re.MULTILINE)


def file_scope_issue(repo_full_name: str, pr_number: int, title: str, body: str, claim: str = "", parent_issue: int | None = None,
                     held_round: bool = False) -> int | None:
    """Opens one real issue in repo_full_name, body-prefixed with provenance back to the
    PR that surfaced it. Returns None (never raises) on a failed `gh issue create` call --
    the caller must never count a failed filing as a success. `held_round` says the reviewed work was itself
    review-filed: the issue is held for the owner, and says so as created.
    """
    prefix = (f"{review_round.REMAINING_SENTENCE}{pr_number} (verdict SURVIVES-INCOMPLETE: the PR covers part of its "
              "original claim, not all of it).\n"
              f"{review_round.LATER_ROUND if held_round else review_round.FIRST_ROUND}")
    if held_round:  # no severity is given for a remainder: Standard
        prefix = f"{capability_gap.HELD_ROUND}Standard\n\n{capability_gap.HOW_TO_APPROVE}\n\n{prefix}"
        title = capability_gap.fault_text(title)  # a `FLEET FAULT (...)` title could never be approved
    if claim.strip():
        quoted = "\n".join(f"> {line}" for line in claim.strip().splitlines())
        prefix += f"\n\nOriginal claim:\n\n{quoted}"
    full_body = f"{prefix}\n\n{body}\n\n{fork_marker(parent_issue, remainder_hash(title, body))}"
    result = _run(
        intake.create_args(repo_full_name, ["gh", "issue", "create", "--repo", repo_full_name, "--title", title,
                                            "--body", full_body]),
        env=env_for(repo_full_name),
    )
    if result.returncode != 0:
        preserve_failed_filing("prosecutor_remaining_scope", repo_full_name, title, full_body, result)
        return None
    match = re.search(r"/issues/(\d+)", result.stdout.strip())
    return int(match.group(1)) if match else None


def post_filed_comment(repo_full_name: str, pr_number: int, filed: list[tuple[str, int]],
                       pending: list[str] = (), parent_issue: int | None = None) -> bool:
    links = "\n".join(f"- #{number}: {title}" for title, number in filed)
    recorded = "".join(f"\n- Pending on the issue (#{parent_issue}), no code: {title}" for title in pending)
    body = (
        f"{FILED_MARKER}\n\n"
        f"The prosecutor found this PR only partly complete; the remaining scope is tracked as "
        f"{len(filed)} follow-up issue(s):\n\n{links}{recorded}\n\n"
        f"(via {PRODUCT_NAME}'s webhook-triggered pipeline)"
    )
    result = _run(
        ["gh", "pr", "comment", str(pr_number), "--repo", repo_full_name, "--body", body],
        env=env_for(repo_full_name),
    )
    return result.returncode == 0


def dispatch_prosecutor_remaining_scope(repo_full_name: str, pr_number: int, full_text: str, claim: str = "", parent_issue: int | None = None,
                                        sources: tuple[int, ...] = ()) -> str:
    """The whole pipeline: parse the prosecutor's own 'Remaining scope' blocks,
    file each as a real issue, comment once with links if at least one filing succeeded.
    Deliberately runs regardless of the PR's own verdict/merge decision -- a real
    remaining scope is worth recording whether the claim itself was SURVIVES, BROKEN, or
    anything else; this module never reads or acts on the verdict token at all.
    """
    blocks = parse_scope_blocks(full_text)
    if not blocks:
        return "no parseable 'Remaining scope' blocks: nothing to file"

    filed_before = already_filed(repo_full_name, pr_number)
    if filed_before is COULD_NOT_READ:  # as prosecutor_defects: nothing is filed over a read that failed
        print(f"prosecutor_remaining_scope: comments of {repo_full_name}#{pr_number} could not be read, filing nothing",
              flush=True)
        return "the PR's comments could not be read: nothing filed"
    if filed_before:
        return "already filed on an earlier prosecution of this PR: skipped"

    parent_body = ""
    if parent_issue is not None:
        from consumer.closure import fetch_issue
        parent = fetch_issue(repo_full_name, parent_issue, strict=True)
        if parent is COULD_NOT_READ:  # not "no parent text": a fork of a live-criterion fork would be filed as code
            print(f"prosecutor_remaining_scope: {repo_full_name}#{parent_issue} could not be read, filing nothing",
                  flush=True)
            return "the parent issue could not be read: nothing filed"
        parent_body = (parent or {}).get("body") or ""

    held_round = review_round.next_is_held(repo_full_name, sources or (parent_issue,))
    filed: list[tuple[str, int]] = []
    notes: list[str] = []
    pending: list[str] = []
    unread: list[str] = []
    for title, body in blocks:
        digest = remainder_hash(title, body)
        kind = classify_remainder(title, body)
        # A fork of a fork whose own remainder is the same live criterion waits on the parent.
        if kind == KIND_CODE and parent_body and FORK_MARKER_RE.search(parent_body) \
                and is_live_criterion(title, body) \
                and _LIVE_SIGNALS.search(own_scope_text(parent_body)):
            kind = KIND_LIVE
        if kind != KIND_CODE:
            allowed = intake.may_work_issue(repo_full_name, parent_issue) if parent_issue is not None else True
            if allowed is COULD_NOT_READ:
                notes.append(f"{kind} remainder {title!r}: not recorded, #{parent_issue}'s labels could not be read")
                unread.append(title)
                continue
            if allowed:  # a parent without the intake label is left alone: the remainder is filed as its own issue
                recorded = (record_pending(repo_full_name, parent_issue, kind, title, body, digest)
                            if parent_issue is not None else False)
                if recorded is COULD_NOT_READ:
                    notes.append(f"{kind} remainder {title!r}: not recorded, #{parent_issue}'s comments could not be read")
                    unread.append(title)
                elif recorded:
                    notes.append(f"{kind} remainder {title!r}: recorded as Pending on #{parent_issue}, not forked")
                    pending.append(title)
                else:
                    notes.append(f"{kind} remainder {title!r}: not forked (no parent issue to record on, or comment failed)")
                continue
        if parent_body and is_fork_of_fork(parent_body, title, body, digest):
            msg = f"LOOP refused: fork of fork #{parent_issue} would carry the same remainder {title!r}"
            print(msg, flush=True)
            notes.append(msg)
            continue
        existing = find_existing_fork(repo_full_name, title, digest)
        if existing is COULD_NOT_READ:  # nothing is filed over a search that failed
            notes.append(f"remainder {title!r}: not filed, the repo's open issues could not be read")
            unread.append(title)
            continue
        if existing is not None and held_round and not _is_held(repo_full_name, existing):
            existing = None  # linking to an issue free to be built would build this without approval
        if existing is not None:
            notes.append(f"remainder {title!r}: linked to existing #{existing}, not refiled")
            filed.append((title, existing))
            continue
        issue_number = file_scope_issue(repo_full_name, pr_number, title, body, claim, parent_issue,
                                        **({"held_round": True} if held_round else {}))
        if issue_number is not None:
            if held_round:
                capability_gap.hold_fault(issue_number, repo_full_name)
            filed.append((title, issue_number))

    if unread:  # no filed-marker comment: the next prosecution reads again and files only what is still missing
        return "; ".join(notes) + f" (nothing marked filed: {len(unread)} block(s) could not be checked)"

    # Every block forked or recorded as Pending: the remainder is tracked, so the PR carries the marker and the
    # SURVIVES-INCOMPLETE merge goes ahead (an owner-only remainder alone would hold the PR for good).
    if not filed and (not pending or len(pending) < len(blocks)):
        if notes:
            return "; ".join(notes)
        return "filing failed for every remaining-scope block: left unrecorded"

    commented = post_filed_comment(repo_full_name, pr_number, filed, pending, parent_issue)
    extra = f" ({'; '.join(notes)})" if notes else ""
    return f"filed {len(filed)} issue(s) {filed}, {'commented' if commented else 'comment FAILED'}{extra}"
