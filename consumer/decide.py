"""Decides what to actually DO with a verdict: merge, or hand the PR on (work, wait, decide). The one place
in this pipeline that takes an action with real, hard-to-reverse consequences -- kept small
and separate on purpose, so a change to merge behaviour touches exactly one file.
"""
from __future__ import annotations

import json
import re
import subprocess
import time
from typing import NamedTuple

from consumer import fences, owner_comments
from consumer.approval_trailers import collect_trailers, format_trailers
from consumer import config, fleet_events, pool, reads
from consumer.credentials import env_for
from consumer import reads
from consumer.reads import COULD_NOT_READ
from consumer.dispatch import post_comment, prosecute_pr
from consumer.issue_ref import find_referenced_issue
from consumer.prosecutor_remaining_scope import filed_issue_links
from consumer.routes import KEEP, route_for


def log(msg: str) -> None:
    print(msg, flush=True)


class Decision(NamedTuple):
    """decide()'s result. `action` is the real, structured value a caller branches on -- what
    happens to the PR next (ADR-0020 path 6: a PR is in the issue states):
    FIX (WORKING: the builder runs under the PR's lease), REBASE (WORKING: the rebaser does),
    WAIT (`waiting` on its head sha's check suite), `needs-human` (a person clears it: escalate.fail), or None
    (merged, or nothing to do). `reason` is free text for logging/comments only and must never be parsed
    for meaning.
    """
    merged: bool
    action: str | None
    reason: str
    text: str = ""  # the reasoning work_on() posted: the builder's brief when action is FIX
    review_ids: tuple[str, ...] = ()  # ADDRESS_REVIEW: the reviews in that brief, recorded once the builder has run
    # WAIT: the re-check only looks for something the verdict does not depend on (a review, another go at the merge,
    # a readable diff, the CodeQL results), so it reuses the verdict of this head, an UNVERIFIED one too
    # (poll.cached_verdict()).
    keep_verdict: bool = False

ACTION_NEEDS_HUMAN = "needs-human"

# What a failed merge (and a verdict) asks the fleet to do next. Not labels: only `waiting` and `needs-human`
# are ever written to a PR, and only through transition()/waiting.wait_on()/escalate.fail().
ACTION_FIX = "fix"
ACTION_REBASE = "rebase"
ACTION_WAIT = "wait"
ACTION_BEHIND = "behind"
ACTION_REVIEW = "review"
ACTION_ADDRESS_REVIEW = "address-review"  # a reviewer requested changes: the builder reworks them
ACTION_RERUN = "rerun"  # a required check whose runner died: re-run the job, not a code defect
ACTION_RETRY_MERGE = "retry-merge"  # mergeStateStatus was UNKNOWN and settled to CLEAN: merge again now
ACTION_BLOCKED = "blocked"  # GitHub refuses the merge with no check left to finish: a person decides

# GitHub reports mergeStateStatus=UNKNOWN until it recomputes mergeability after the base moved, usually
# within seconds: re-read it this many times, this far apart (about 30 seconds), before deciding anything.
UNKNOWN_RETRIES = 6
UNKNOWN_RETRY_SECONDS = 5.0

# CodeQL severity levels this pipeline refuses to merge past automatically. Below this
# (medium/low/warning/note) stays visible on GitHub but does not stall the pipeline --
# the bar matches "genuinely dangerous, don't auto-ship", not "the scanner said anything
# at all", or CodeQL's own routine noise would stall the whole fleet.
CODEQL_BLOCKING_SEVERITIES = frozenset({"critical", "high"})

# open_high_severity_codeql_alerts(): the repo runs CodeQL and the head's analysis is not (all) in. Compared with `is`.
NOT_ANALYSED = object()
# GitHub's own answers for a repo with no code scanning to read, as gh prints them: the only failed reads that mean
# "no alerts". Every other failure (a missing App permission is also a 403) holds the merge.
_NOT_ENABLED_403 = re.compile(
    r"(?:Code scanning is not enabled|(?:Advanced Security|Code Security) must be enabled)[^\n]*\(HTTP 403\)",
    re.IGNORECASE)
_NO_ANALYSIS_404 = re.compile(r"no analysis found[^\n]*\(HTTP 404\)", re.IGNORECASE)
_NOT_ENABLED, _NO_ANALYSIS = object(), object()
_ANALYSIS_RUN_OK = frozenset({"success", "neutral", "skipped"})
_MERGE_COMMITS_READ = 5  # of the PR's newest analysed merge commits, at most this many are matched to the head


def _run(args: list[str], env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, env=env, capture_output=True, text=True)


# Paths whose change is the owner's call, never the fleet's: the bounds manifest, the
# CODEOWNERS that protects it, and the guard (test + scanner) that enforces it.
BOUNDS_OWNED_PATHS = frozenset({
    "fleet-bounds.yml",
    "CODEOWNERS",
    "consumer/test_bounds.py",
    "consumer/bounds.py",
    "scripts/check_bounds.py",
})
BOUNDS_MANIFEST_PATH = "fleet-bounds.yml"


FILES_API_CAP = 3000  # GitHub lists at most 3,000 files of a PR; at the cap the list may be incomplete
DIFF_RETRY_DELAYS = (2.0, 5.0)  # a failed diff read is tried again after each of these before giving up


def _too_large(stderr: str) -> bool:
    return "too_large" in stderr or "406" in stderr


def _diff_read(repo_full_name: str, pr_number: int, args: list[str]) -> subprocess.CompletedProcess:
    """One of pr_diff()'s `gh` reads: every failure is logged with its exit code and stderr, and retried after a
    short backoff. A diff GitHub refuses as too large is not retried: it stays too large."""
    for delay in (*DIFF_RETRY_DELAYS, None):
        result = _run(args, env=env_for(repo_full_name))
        if result.returncode == 0:
            break
        stderr = (result.stderr or "").strip()
        log(f"decide: could not read the diff of {repo_full_name}#{pr_number}: `{' '.join(args[:3])}` "
            f"exit {result.returncode}: {stderr}")
        if delay is None or (args[1] == "pr" and _too_large(stderr)):
            break
        time.sleep(delay)
    return result


# (repo, PR) -> why GitHub can never serve its diff, set by the last pr_diff() of it that found so.
_unservable: dict[tuple[str, int], str] = {}


def take_unservable_diff(repo_full_name: str, pr_number: int) -> str | None:
    """Why the PR's last diff read can never succeed (as opposed to a read that failed and may work later), else
    None. Consumed by the call."""
    return _unservable.pop((repo_full_name, pr_number), None)


def pr_diff(repo_full_name: str, pr_number: int) -> str | None:
    """The PR's unified diff, or None when it cannot be read. GitHub refuses a diff over 20,000 lines (HTTP 406; e.g. a PR of vendored files): it is then rebuilt from the files API, which carries every path and,
    below its own size limit, each patch -- all the bounds check reads. A failed read is logged and retried
    (_diff_read()). A too-large diff whose files list is empty or at the cap can never be served: that is also
    recorded, for take_unservable_diff()."""
    _unservable.pop((repo_full_name, pr_number), None)
    result = _diff_read(repo_full_name, pr_number, ["gh", "pr", "diff", str(pr_number), "--repo", repo_full_name])
    if result.returncode == 0:
        return result.stdout
    if not _too_large(result.stderr or ""):
        return None
    listed = _diff_read(repo_full_name, pr_number,
                        ["gh", "api", "--paginate", f"repos/{repo_full_name}/pulls/{pr_number}/files?per_page=100",
                         "--jq", ".[] | {filename, previous_filename, patch}"])
    if listed.returncode != 0:
        return None
    try:
        files = [json.loads(line) for line in listed.stdout.splitlines() if line.strip()]
    except json.JSONDecodeError:
        log(f"decide: the files list of {repo_full_name}#{pr_number} is unparseable")
        return None
    if not files or len(files) >= FILES_API_CAP:
        log(f"decide: the files list of {repo_full_name}#{pr_number} has {len(files)} entries: empty, or at the "
            f"{FILES_API_CAP} cap, so not trusted")
        _unservable[(repo_full_name, pr_number)] = (
            f"the diff is too large for GitHub to serve, and its files list is "
            f"{'empty' if not files else f'at the {FILES_API_CAP}-file cap'}")
        return None
    out = []
    for f in files:
        out.append(f"diff --git a/{f.get('previous_filename') or f['filename']} b/{f['filename']}")
        if f.get("patch"):
            out.append(f["patch"])
    return "\n".join(out) + "\n"


def parse_diff(diff: str) -> dict[str, list[str]]:
    """{path: [added/removed content lines, each prefixed '+' or '-']} from a unified diff.
    Both sides of a rename are recorded, so a rename away from an owned path is still seen."""
    files: dict[str, list[str]] = {}
    current: list[str] | None = None
    in_hunk = False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            in_hunk = False
            current = None
            parts = line[len("diff --git "):].split(" b/")
            old = parts[0][2:] if parts[0].startswith("a/") else parts[0]
            new = parts[-1]
            files.setdefault(old, [])
            current = files.setdefault(new, [])
            if old != new:
                files[old] = current
        elif line.startswith("@@"):
            in_hunk = True
        elif in_hunk and current is not None and line[:1] in ("+", "-"):
            current.append(line)
    return files


def bounds_touched(diff: str) -> tuple[list[str], bool]:
    """(owned paths this diff touches, whether it is a pure net shrink: it touches only
    the manifest and adds no line to it)."""
    files = parse_diff(diff)
    touched = sorted(p for p in files if p in BOUNDS_OWNED_PATHS)
    shrink = touched == [BOUNDS_MANIFEST_PATH] and set(files) == {BOUNDS_MANIFEST_PATH} and not any(
        line.startswith("+") for line in files[BOUNDS_MANIFEST_PATH]
    ) and any(line.startswith("-") for line in files[BOUNDS_MANIFEST_PATH])
    return touched, shrink


def bounds_change_section(pr_body: str | None) -> str | None:
    """The PR body's '### Bounds change' section text, or None when absent/empty."""
    if not pr_body:
        return None
    lines = pr_body.splitlines()
    for i, line in enumerate(lines):
        if line.strip().lower().rstrip(":") == "### bounds change":
            out = []
            for nxt, seen in fences.lines_after(pr_body, i):
                if seen.startswith("#"):
                    break
                out.append(nxt)
            text = "\n".join(out).strip()
            return text or None
    return None


BOUNDS_APPROVAL_ASK = (
    "**Approving this PR is the sign-off**: submit an approving review on its current head and the fleet merges it. "
    "An approval of an earlier head does not count."
)


def format_bounds_ask(touched: list[str], shrink: bool, pr_body: str | None) -> str:
    if shrink:
        return ("**DECISION for the owner: approve shrink** -- this PR only removes entries from `fleet-bounds.yml`. "
                + BOUNDS_APPROVAL_ASK)
    paths = ", ".join(f"`{p}`" for p in touched) or "(unreadable)"
    section = bounds_change_section(pr_body)
    head = (f"**DECISION for the owner: bounds change.** This PR touches {paths}, which the fleet merges only with "
            f"your approval.\n\n{BOUNDS_APPROVAL_ASK}\n\n")
    if section is None:
        return head + (
            "The PR has no `### Bounds change` section. It must state what is added, why existing "
            "members can't express it, the live items that need it, and the expected cost."
        )
    return head + "### Bounds change\n" + section


def current_head_sha(repo_full_name: str, pr_number: int) -> str | None:
    result = _run(
        ["gh", "pr", "view", str(pr_number), "--repo", repo_full_name, "--json", "headRefOid", "--jq", ".headRefOid"],
        env=env_for(repo_full_name),
    )
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def current_labels(repo_full_name: str, pr_number: int) -> set[str] | None:
    result = _run(
        ["gh", "pr", "view", str(pr_number), "--repo", repo_full_name, "--json", "labels", "--jq", "[.labels[].name]"],
        env=env_for(repo_full_name),
    )
    if result.returncode != 0:
        return None
    try:
        return set(json.loads(result.stdout))
    except json.JSONDecodeError:
        return None


def default_squash_body(repo_full_name: str, pr_number: int) -> str | None:
    """The PR's commit messages as GitHub's COMMIT_MESSAGES squash body would list them,
    or None if they can't be read."""
    result = _run(
        ["gh", "pr", "view", str(pr_number), "--repo", repo_full_name, "--json", "commits", "--jq", ".commits"],
        env=env_for(repo_full_name),
    )
    if result.returncode != 0:
        return None
    try:
        commits = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(commits, list):
        return None
    parts = []
    for c in commits:
        if not isinstance(c, dict):
            continue
        part = f"* {c.get('messageHeadline') or ''}"
        if (c.get("messageBody") or "").strip():
            part += f"\n\n{c['messageBody'].strip()}"
        parts.append(part)
    return "\n\n".join(parts)


def owner_approval(repo_full_name: str, pr_number: int, head_sha: str):
    """The id of the owner's approving review of exactly `head_sha`, "" when there is none, COULD_NOT_READ when the
    reviews cannot be read. The owner is a configured owner login, never the fleet. Each owner's newest review that
    approves, requests changes or was dismissed is the one that counts (a comment changes nothing), and an owner
    whose newest one requests changes withholds the merge."""
    def parse(result):
        if result.returncode != 0:
            return COULD_NOT_READ
        try:
            reviews = [json.loads(line) for line in result.stdout.split("\n") if line.strip()]
            return sorted(reviews, key=lambda r: r.get("submitted_at") or "")
        except (json.JSONDecodeError, TypeError, AttributeError):
            return COULD_NOT_READ

    reviews = reads.read(
        "decide.owner_approval", f"{repo_full_name}#{pr_number}",
        lambda: _run(["gh", "api", "--paginate", f"repos/{repo_full_name}/pulls/{pr_number}/reviews?per_page=100",
                      "--jq", ".[]"], env=env_for(repo_full_name)),
        parse)
    if reviews is COULD_NOT_READ:
        return COULD_NOT_READ
    owners = {o.lower() for o in owner_comments.OWNER_LOGINS}
    newest: dict[str, dict] = {}
    for review in reviews:
        user = review.get("user") or {}
        login = (user.get("login") or "").lower()
        if (login in owners and not owner_comments.is_fleet_actor(user)
                and review.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED")):
            newest[login] = review
    if any(r["state"] == "CHANGES_REQUESTED" for r in newest.values()):
        return ""
    return next((str(r.get("id")) for r in newest.values()
                 if r["state"] == "APPROVED" and str(r.get("commit_id") or "").lower() == head_sha.lower()), "")


# Who besides a bot may put words in the builder's brief: anyone can submit a "request changes" review on a public repo.
_REVIEWER_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
REVIEW_TEXT_CHARS = 4000
REVIEW_COMMENTS = 30


def _listing(reader: str, repo_full_name: str, pr_number: int, what: str):
    """The objects of the PR's `reviews` or `comments` listing; COULD_NOT_READ when it cannot be read."""
    return reads.read(
        f"decide.{reader}", f"{repo_full_name}#{pr_number}",
        lambda: _run(["gh", "api", "--paginate", f"repos/{repo_full_name}/pulls/{pr_number}/{what}?per_page=100",
                      "--jq", ".[]"], env=env_for(repo_full_name)),
        _json_rows)


def standing_rejections(repo_full_name: str, pr_number: int):
    """Each trusted reviewer's standing request for changes (their newest review that approves, requests changes or was
    dismissed). COULD_NOT_READ when the reviews cannot be read."""
    reviews = _listing("standing_rejections", repo_full_name, pr_number, "reviews")
    if reviews is COULD_NOT_READ:
        return COULD_NOT_READ
    newest: dict[str, dict] = {}
    for review in sorted(reviews, key=lambda r: r.get("submitted_at") or ""):
        user = review.get("user") or {}
        trusted = user.get("type") == "Bot" or review.get("author_association") in _REVIEWER_ASSOCIATIONS
        if trusted and review.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            newest[(user.get("login") or "").lower()] = review
    return [r for r in newest.values() if r["state"] == "CHANGES_REQUESTED"]


def review_feedback(repo_full_name: str, pr_number: int, standing: list):
    """The "Review feedback" section of the builder's brief: each standing request for changes (standing_rejections()),
    its body and its line comments. COULD_NOT_READ when the comments cannot be read."""
    comments = _listing("review_comments", repo_full_name, pr_number, "comments")
    if comments is COULD_NOT_READ:
        return COULD_NOT_READ
    parts = ["## Review feedback",
             "A reviewer requested changes. Fix what the review names and nothing else."]
    for review in standing:
        parts += ["", f"### {(review.get('user') or {}).get('login')} on commit "
                      f"{str(review.get('commit_id') or '')[:8]}",
                  str(review.get("body") or "").strip()[:REVIEW_TEXT_CHARS]]
        # Every comment by this reviewer's standing review and the ones before it that are still attached to a line.
        login = (review.get("user") or {}).get("login")
        mine = [c for c in comments if (c.get("user") or {}).get("login") == login
                and (c.get("pull_request_review_id") == review.get("id") or c.get("line"))]
        for c in mine[-REVIEW_COMMENTS:]:
            parts += ["", f"* `{c.get('path')}` line {c.get('line') or c.get('original_line')}:",
                      str(c.get("body") or "").strip()[:REVIEW_TEXT_CHARS]]
    if not standing:
        parts += ["", f"Read the review with `gh pr view {pr_number} --repo {repo_full_name} --comments`."]
    return "\n".join(parts)


REVIEW_RECHECK_SECONDS = 30 * 60  # a review older than the head is looked at again after this long
REVIEW_WAIT_SECONDS = 24 * 60 * 60  # and after this long with no new review, the owner is asked to resolve it


def record_review_sent(repo_full_name: str, pr_number: int, review_ids) -> None:
    """Records in the PR's fleet record that the builder has run with these reviews in its brief, and starts the wait
    for the reviewer (REVIEW_WAIT_SECONDS). A write that fails is logged: the builder is then sent with them again."""
    from consumer import waiting  # lazy: waiting imports transition, which imports this module
    from consumer.transition import Item

    if not waiting.update_record(Item(repo_full_name, pr_number, "pr"),
                                 review_sent={"reviews": list(review_ids), "at": time.time()}):
        log(f"decide: {repo_full_name}#{pr_number}: could not record the reviews the builder was sent")


def _review_sent(repo_full_name: str, pr_number: int):
    """record_review_sent()'s entry, {} when the builder has not been sent; COULD_NOT_READ when the PR's record
    cannot be read."""
    from consumer import waiting  # lazy, as above
    from consumer.transition import Item

    _, rec = waiting.find_record(Item(repo_full_name, pr_number, "pr"))
    if waiting.unknown(rec):
        return COULD_NOT_READ
    return (rec or {}).get("review_sent") or {}


def rework_review(repo_full_name: str, pr_number: int, head_sha: str, token: str, situation: str) -> Decision:
    """The builder is sent with the review's findings (CI still running comes first, as for any builder run), whatever
    commit the review is on: a push that did not address it (a base update, a CI fix, a rebase) does not answer it.
    Only when the builder has already been sent with every standing review, and they are all on an older commit than
    the head, does the PR wait for the reviewer to look again, for REVIEW_WAIT_SECONDS at most: then the owner is
    asked to resolve the review."""
    def unread(what: str):  # not "never sent" or "no review": nothing is decided on an unread answer
        pool.defer(f"{repo_full_name}#{pr_number}: its {what} could not be read", pool.RecordUnread)

    standing = standing_rejections(repo_full_name, pr_number)
    if standing is COULD_NOT_READ:
        unread("reviews")
    ids = tuple(str(r.get("id")) for r in standing)
    overdue = False
    if standing and all(str(r.get("commit_id") or "").lower() != head_sha.lower() for r in standing):
        sent = _review_sent(repo_full_name, pr_number)
        if sent is COULD_NOT_READ:
            unread("record")
        if set(ids) <= {str(i) for i in sent.get("reviews") or []}:  # a record may hold them as numbers
            if time.time() - (sent.get("at") or 0) < REVIEW_WAIT_SECONDS:
                return wait_for_reviewer(repo_full_name, pr_number, head_sha, situation)
            overdue = True
    feedback = review_feedback(repo_full_name, pr_number, standing)
    if feedback is COULD_NOT_READ:  # the builder is never sent without the review it is to address
        unread("review comments")
    if overdue:
        cause = f"the reviewer has not looked again in {REVIEW_WAIT_SECONDS // 3600} hours"
        ok = review_unresolved(repo_full_name, pr_number, cause,
                               f"The builder was sent with this review, and {cause}.\n\n{feedback}")
        # A push or an answer after the ask gives the reviewer the same time again, not an immediate second ask.
        record_review_sent(repo_full_name, pr_number, ids)
        return Decision(merged=False, action=ACTION_NEEDS_HUMAN,
                        reason=f"{situation}: {cause}: {'needs-human' if ok else 'label FAILED'}, not merged")
    comment = f"Prosecutor verdict **{token}**, but changes requested, sent for rework: not ready to merge."
    decision = work_on(repo_full_name, pr_number, ACTION_ADDRESS_REVIEW, situation, comment=comment)
    if decision.action != ACTION_ADDRESS_REVIEW:
        return decision
    return decision._replace(text=f"{comment}\n\n{feedback}", review_ids=ids)


def review_rejected(repo_full_name: str, pr_number: int) -> bool:
    """A request for changes is open on the PR, by GitHub's reviewDecision or a trusted reviewer's standing one (a
    repository that requires no review reports no decision). Read before a PR is merged or put to a person. Defers
    when either cannot be read."""
    state = read_merge_state(repo_full_name, pr_number)
    standing = standing_rejections(repo_full_name, pr_number)
    if state is COULD_NOT_READ or standing is COULD_NOT_READ:
        pool.defer(f"{repo_full_name}#{pr_number}: its reviews could not be read", pool.RecordUnread)
    return state[1] == "CHANGES_REQUESTED" or bool(standing)


def rework_if_rejected(repo_full_name: str, pr_number: int, token: str) -> Decision | None:
    """rework_review() in place of putting a rejected PR to a person; None when no request for changes is open."""
    if not review_rejected(repo_full_name, pr_number):
        return None
    head = current_head_sha(repo_full_name, pr_number)
    if head is None:
        pool.defer(f"{repo_full_name}#{pr_number}: its head could not be read", pool.RecordUnread)
    return rework_review(repo_full_name, pr_number, head, token, f"{token}: {REVIEW_REJECTED}")


def wait_for_reviewer(repo_full_name: str, pr_number: int, head_sha: str, situation: str) -> Decision:
    """`waiting` on a timed re-check (waiting.wait_for_timer()): a review is not an event the fleet handles, so the
    check pass re-dispatches the PR and decide() reads the reviews again."""
    from consumer import waiting  # lazy: waiting imports transition, which imports this module
    from consumer.transition import Item

    situation = f"{situation}: the requested changes are on an older commit than {head_sha[:8]}"
    waited = waiting.wait_for_timer(Item(repo_full_name, pr_number, "pr"),
                                    f"{situation}, waiting for the reviewer to look again", REVIEW_RECHECK_SECONDS)
    state = "waiting for the reviewer to look again" if waited else "wait FAILED"
    return Decision(merged=False, action=ACTION_WAIT, reason=f"{situation}: {state}, not merged", keep_verdict=True)


LATE_REVIEW_RECHECK_SECONDS = 5 * 60  # under the check pass's interval, so each pass reads the reviews again


def _approved_on_head(repo_full_name: str, pr_number: int, head_sha: str):
    """A trusted reviewer has approved `head_sha` (and the approval was not dismissed). COULD_NOT_READ when the
    reviews cannot be read."""
    reviews = _listing("approved_on_head", repo_full_name, pr_number, "reviews")
    if reviews is COULD_NOT_READ:
        return COULD_NOT_READ
    return any(r.get("state") == "APPROVED" and str(r.get("commit_id") or "").lower() == head_sha.lower()
               and ((r.get("user") or {}).get("type") == "Bot"
                    or r.get("author_association") in _REVIEWER_ASSOCIATIONS)
               for r in reviews)


def await_review(repo_full_name: str, pr_number: int, head_sha: str, token: str, situation: str,
                 reason: str) -> Decision:
    """A required review is missing. While the head has no approval, the review is only late: the PR is `waiting` on
    a timed re-check (a review is not an event the fleet handles) for `[pr.review_wait_minutes]` from the first time
    it was found missing on this head, and only then is a person asked. A person is asked at once when that is 0 (no
    reviewer is expected) or the head is approved and GitHub still requires a review."""
    from consumer import waiting  # lazy: waiting imports transition, which imports this module
    from consumer.transition import Item

    def unread(what: str):  # not "no review" or "not waited yet": nothing is decided on an unread answer
        pool.defer(f"{repo_full_name}#{pr_number}: its {what} could not be read", pool.RecordUnread)

    def ask(why: str) -> Decision:
        return needs_human(repo_full_name, pr_number, situation, "merge", "REVIEW_REQUIRED", why,
                           f"Prosecutor verdict **{token}**, but could not merge: {why}.")

    def recheck(seconds: float, note: str) -> Decision:
        waited = waiting.wait_for_timer(item, f"{situation}: {note}", seconds)
        state = note if waited else "wait FAILED"
        return Decision(merged=False, action=ACTION_WAIT, reason=f"{situation}: {state}, not merged",
                        keep_verdict=True)

    minutes = config.get().review_wait_minutes_for(repo_full_name)
    if not minutes:
        return ask(reason)
    item = Item(repo_full_name, pr_number, "pr")
    approved = _approved_on_head(repo_full_name, pr_number, head_sha)
    if approved is COULD_NOT_READ:
        unread("reviews")
    if approved:
        state = read_merge_state(repo_full_name, pr_number)
        if state is COULD_NOT_READ:
            unread("merge state")
        if state[1] in REVIEW_MISSING:  # approved, and it is not enough: waiting for the same review will not help
            return ask(reason)
        return recheck(0, "the review arrived while it was being read, merging on the re-check")
    _, rec = waiting.find_record(item)
    if waiting.unknown(rec):
        unread("record")
    entry = (rec or {}).get("review_wait") or {}
    since = entry.get("since") if entry.get("head") == head_sha else None
    now = time.time()
    left = minutes * 60 - (now - (since or now))
    if left <= 0:
        cause = f"no reviewer has responded: no approving review has arrived in {minutes} minutes"
        decision = ask(cause)
        # A reply or a dismissed review after the ask gives the reviewer the same time again.
        waiting.update_record(item, review_wait=None)
        return decision
    if not since and not waiting.update_record(item, review_wait={"head": head_sha, "since": now}):
        unread("record")  # without the start time the wait would never time out
    return recheck(min(LATE_REVIEW_RECHECK_SECONDS, left), "waiting for a review")


REVIEW_UNRESOLVED = "CHANGES_REQUESTED"
REVIEW_REJECTED = "a reviewer requested changes"


def review_unresolved(repo_full_name: str, pr_number: int, cause: str, detail: str) -> bool:
    """The rework of a requested change is over without success: the owner is asked to resolve the review
    (escalate.APPROVAL_ASKS), never to approve."""
    from consumer.escalate import fail
    from consumer.transition import Item

    return fail(Item(repo_full_name, pr_number, "pr"), "merge", REVIEW_UNRESOLVED, cause, detail)


def merge(repo_full_name: str, pr_number: int, head_sha: str, body: str | None = None, title: str = "") -> bool:
    """Squash-merges the PR only while its head is still `head_sha`, the commit the verdict and checks were read for:
    GitHub refuses the merge of a head that moved since. `title`, the PR's, is the squash commit's subject: GitHub's
    default takes a one-commit PR's commit subject instead."""
    args = ["gh", "pr", "merge", str(pr_number), "--repo", repo_full_name, "--squash", "--delete-branch",
            "--match-head-commit", head_sha]
    if title:
        args += ["--subject", f"{title} (#{pr_number})"]
    if body is not None:
        args += ["--body", body]
    result = _run(args, env=env_for(repo_full_name))
    return result.returncode == 0


def squash_body_with_trailers(repo_full_name: str, pr_number: int, pr_body: str | None) -> str | None:
    """Default squash body plus owner-written approval trailers from the PR's and its linked
    issue's owner comments; None (merge with GitHub's default) when there are none, or the
    default body can't be read (never merge with a body that would drop the commit messages). Defers when the
    comments cannot be read."""
    numbers = [pr_number]
    issue = find_referenced_issue(pr_body)
    if issue is not None and issue != pr_number:
        numbers.append(issue)
    trailers = collect_trailers(repo_full_name, numbers)
    if trailers is COULD_NOT_READ:  # not "no trailers": merging now would drop the owner's approval from the commit
        pool.defer(f"{repo_full_name}#{pr_number}: the owner's approval comments could not be read", pool.RecordUnread)
    if not trailers:
        return None
    default = default_squash_body(repo_full_name, pr_number)
    if default is None:
        return None
    return f"{default}\n\n{format_trailers(trailers)}" if default else format_trailers(trailers)


def update_branch(repo_full_name: str, pr_number: int) -> bool:
    """Merges the base branch into the PR's branch via GitHub's own update-branch API --
    purely mechanical (no conflicts possible or this wouldn't be the BEHIND case), no
    agent needed. Pushing the merge commit changes the PR's head SHA, which the existing
    webhook already reacts to as an ordinary `synchronize` event -- a fresh prosecution
    and merge decision follow automatically, nothing further to do here.
    """
    result = _run(
        ["gh", "api", "-X", "PUT", f"repos/{repo_full_name}/pulls/{pr_number}/update-branch"],
        env=env_for(repo_full_name),
    )
    return result.returncode == 0


UPDATE_POLL_SECONDS = 1.0


def head_after_update(repo_full_name: str, pr_number: int, old_sha: str, tries: int = 5) -> str | None:
    """The PR's head sha after update_branch() (GitHub moves it a moment after the call returns);
    the old one if it has not moved yet -- the `synchronize` event then re-dispatches the PR."""
    sha = old_sha
    for _ in range(tries):
        sha = current_head_sha(repo_full_name, pr_number) or sha
        if sha != old_sha:
            break
        time.sleep(UPDATE_POLL_SECONDS)
    return sha


_FAILED_CONCLUSIONS = frozenset({"FAILURE", "TIMED_OUT", "CANCELLED", "STARTUP_FAILURE", "ACTION_REQUIRED"})
_FAILED_STATES = frozenset({"FAILURE", "ERROR"})


_JOB_ID = re.compile(r"/job/(\d+)")
_RUN_ID = re.compile(r"/actions/runs/(\d+)")
# A checkout that cannot clear the runner's workspace (files an earlier job left owned by another user): the host,
# not the change.
_WORKSPACE_MESSAGES = ("eacces", "file was unable to be removed")
_RUNNER_MESSAGES = ("lost communication with the server", "was not acquired by runner") + _WORKSPACE_MESSAGES
# The job was never started: the account's GitHub billing (payments or spending limit), not the change. Re-running
# on the same workflow fails the same way; a branch updated from a base whose workflow runs self-hosted does not.
_BILLING_MESSAGES = ("recent account payments have failed", "spending limit needs to be increased")
_JOB_FAILED = frozenset({"failure", "timed_out", "startup_failure"})
# A cancelled job is stopped from outside its steps (a newer request in its concurrency group, a person, a runner
# shutdown), not failed by the change -- except when it ran past its own timeout-minutes, which reports `cancelled`.
_TIME_LIMIT_MESSAGES = ("exceeded the maximum execution time",)


def job_id_of(url: str | None) -> int | None:
    """The job id: the `/job/<id>` tail of a check's detailsUrl."""
    m = _JOB_ID.search(url or "")
    return int(m.group(1)) if m else None


def _api_json(repo_full_name: str, path: str):
    result = _run(["gh", "api", f"repos/{repo_full_name}/{path}"], env=env_for(repo_full_name))
    if result.returncode != 0:
        return None
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return None


def run_id_of(url: str | None) -> int | None:
    """The workflow run id: the `/actions/runs/<id>` part of a check's detailsUrl."""
    m = _RUN_ID.search(url or "")
    return int(m.group(1)) if m else None


def job_failure_cause(repo_full_name: str, job_id: int | str | None, job: dict | None = None,
                      unread: list | None = None) -> tuple[str, int] | None:
    """Why the job failed when the cause is not the change: ("billing", attempt) when GitHub never started it for the
    account's billing, ("runner", attempt) when its runner died (a failure-level runner annotation, or no steps at
    all), ("cancelled", attempt) when it was cancelled other than by its own time limit, else None. Only those
    messages count: any other annotation ("Node.js 20 is deprecated") is not a cause. `job`: the job, when the
    caller already read it. `unread`: a list that gets "job" or "annotations" appended when that read failed, which
    is why the answer is None then (a cause that could not be told, not "no cause")."""
    if job_id is None:
        return None
    if job is None:
        job = _api_json(repo_full_name, f"actions/jobs/{job_id}")
    if not isinstance(job, dict):
        if unread is not None:
            unread.append("job")
        return None
    if job.get("conclusion") not in _JOB_FAILED | {"cancelled"}:
        return None
    attempt = int(job.get("run_attempt") or 1)
    annotations = _api_json(repo_full_name, f"check-runs/{job_id}/annotations")
    if not isinstance(annotations, list):  # not "no annotation": every cause below depends on what they say
        if unread is not None:
            unread.append("annotations")
        return None
    failures = [(a.get("message") or "").lower() for a in annotations
                if isinstance(a, dict) and a.get("annotation_level") == "failure"]
    if job.get("conclusion") == "cancelled":
        return None if any(m in text for text in failures for m in _TIME_LIMIT_MESSAGES) else ("cancelled", attempt)
    if any(m in text for text in failures for m in _BILLING_MESSAGES):
        return "billing", attempt
    if not job.get("steps") or any(m in text for text in failures for m in _RUNNER_MESSAGES):
        return "runner", attempt
    # A runner shut down mid-step: the running step is `cancelled`, no step `failure`, no annotation. A step
    # cancelled for exceeding its own timeout-minutes stays a real failure.
    conclusions = [(st.get("conclusion") or "") for st in job["steps"] if isinstance(st, dict)]
    if (job.get("conclusion") == "failure" and "failure" not in conclusions and "cancelled" in conclusions
            and not any(m in text for text in failures for m in _TIME_LIMIT_MESSAGES)):
        return "runner", attempt
    return None


def runner_lost(repo_full_name: str, job_id: int | str | None) -> int | None:
    """The job's `run_attempt` when it failed for an infrastructure reason (job_failure_cause), else None."""
    cause = job_failure_cause(repo_full_name, job_id)
    return cause[1] if cause else None


def behind_base(repo_full_name: str, pr_number: int):
    """True when the PR's head is behind its base branch: updating it restarts CI on the base's workflows. COULD_NOT_READ
    when the PR or the comparison could not be read: never "not behind", which would send the builder at a branch
    that only needs updating."""
    view = _run(["gh", "pr", "view", str(pr_number), "--repo", repo_full_name, "--json", "baseRefName,headRefOid"],
                env=env_for(repo_full_name))
    try:
        pr = json.loads(view.stdout) if view.returncode == 0 else None
    except json.JSONDecodeError:
        pr = None
    if not isinstance(pr, dict) or not pr.get("baseRefName") or not pr.get("headRefOid"):
        log(f"decide: could not read the base and head of {repo_full_name}#{pr_number}")
        return COULD_NOT_READ
    compare = _api_json(repo_full_name, f"compare/{pr.get('baseRefName')}...{pr.get('headRefOid')}")
    if not isinstance(compare, dict) or compare.get("behind_by") is None:
        log(f"decide: could not compare the head of {repo_full_name}#{pr_number} with its base")
        return COULD_NOT_READ
    return int(compare.get("behind_by") or 0) > 0


def rerun_job(repo_full_name: str, job_id: int | str) -> bool:
    result = _run(["gh", "api", "-X", "POST", f"repos/{repo_full_name}/actions/jobs/{job_id}/rerun"],
                  env=env_for(repo_full_name))
    return result.returncode == 0


def rerun_jobs(repo_full_name: str, jobs: list[tuple[int | None, int | str]]) -> bool:
    """Re-runs (run_id, job_id) pairs: one rerun-failed-jobs call for a run with several of them (re-running one job
    starts the run's next attempt, so its other jobs can no longer be re-run one by one), one job re-run otherwise.
    True only if every call succeeded."""
    by_run: dict = {}
    for run_id, job_id in jobs:
        by_run.setdefault(run_id if run_id is not None else ("job", job_id), []).append(job_id)
    ok = True
    for run_id, job_ids in by_run.items():
        if isinstance(run_id, tuple) or len(job_ids) == 1:
            ok = rerun_job(repo_full_name, job_ids[0]) and ok
        else:
            result = _run(["gh", "api", "-X", "POST", f"repos/{repo_full_name}/actions/runs/{run_id}/rerun-failed-jobs"],
                          env=env_for(repo_full_name))
            ok = result.returncode == 0 and ok
    return ok


def failed_check_details(repo_full_name: str, pr_number: int):
    """Checks on the PR that have already COMPLETED unsuccessfully, as dicts with `name`,
    `detail` (conclusion/state plus any URL the rollup carries). Empty if none; COULD_NOT_READ if the rollup can't
    be read (never "none failed"). Only genuinely COMPLETED checks count; one still running produces no entry.
    An entry whose job or annotations could not be read, so that a lost runner cannot be told from a code failure,
    carries `unknown: True`: it is not a code failure to act on.
    """
    result = _run(
        ["gh", "pr", "view", str(pr_number), "--repo", repo_full_name, "--json", "statusCheckRollup", "--jq", ".statusCheckRollup"],
        env=env_for(repo_full_name),
    )
    if result.returncode != 0:
        # Never "none failed", and never silently: an App missing checks:read hid every red PR this way for hours.
        log(f"decide: could not read the check rollup of {repo_full_name}#{pr_number}: "
            f"{(result.stderr or '').strip()[:200]}")
        return COULD_NOT_READ
    try:
        rollup = json.loads(result.stdout)
    except json.JSONDecodeError:
        log(f"decide: could not parse the check rollup of {repo_full_name}#{pr_number}")
        return COULD_NOT_READ
    if not isinstance(rollup, list):
        log(f"decide: the check rollup of {repo_full_name}#{pr_number} is not a list")
        return COULD_NOT_READ
    found = []
    spans = {}
    for c in _newest_runs(rollup):
        if not isinstance(c, dict):
            continue
        if c.get("status") == "COMPLETED" and c.get("conclusion") in _FAILED_CONCLUSIONS:
            name = c.get("name") or c.get("workflowName") or "unnamed check"
            detail = f"conclusion: {c.get('conclusion')}"
            if c.get("workflowName"):
                detail += f", workflow: {c.get('workflowName')}"
            if c.get("detailsUrl"):
                detail += f", details: {c.get('detailsUrl')}"
            job_id = job_id_of(c.get("detailsUrl"))
            job = _api_json(repo_full_name, f"actions/jobs/{job_id}") if job_id is not None else None
            unread: list = []
            cause = job_failure_cause(repo_full_name, job_id, job, unread=unread)
            if isinstance(job, dict):
                spans[job_id] = (job.get("started_at") or "", job.get("completed_at") or "")
            entry = {"name": name, "detail": detail, "job_id": job_id, "run_id": run_id_of(c.get("detailsUrl")),
                     "runner_lost": cause[1] if cause else None, "billing": bool(cause and cause[0] == "billing"),
                     "cancelled": bool(cause and cause[0] == "cancelled"),
                     "attempt": int(job.get("run_attempt") or 1) if isinstance(job, dict) else None}
            if job_id is not None and cause is None and (unread or not isinstance(job, dict)):
                # Its job (or annotations) could not be read: a lost runner cannot be told from a code failure.
                log(f"decide: could not read the {'/'.join(unread) or 'job'} of {name} on {repo_full_name}#{pr_number}")
                entry["unknown"] = True
            found.append(entry)
        elif c.get("state") in _FAILED_STATES:  # legacy commit-status contexts
            name = c.get("context") or "unnamed check"
            detail = f"state: {c.get('state')}"
            if c.get("targetUrl"):
                detail += f", details: {c.get('targetUrl')}"
            found.append({"name": name, "detail": detail, "job_id": None, "runner_lost": None})
    _excuse_downstream_of_lost_runners(found, spans)
    return found


def _excuse_downstream_of_lost_runners(found: list[dict], spans: dict) -> None:
    """A gate that `needs:` a job whose runner was lost fails with a real failed step, and re-running the gate alone
    reads the same lost result. A failed job of the same run that started once a lost job had completed (as every job
    that `needs:` it does) is therefore not the change's: it takes the loss's attempt as `runner_lost`, and names the
    lost jobs in `after_lost` so they are re-run with it. A failure that was already running then still counts, as
    does everything once no lost job is left in the run. Cancellations and billing are not lost runners: a fail-fast
    matrix cancels the siblings of a real failure. `spans`: job id -> the job's (started_at, completed_at)."""
    lost = [d for d in found if d.get("runner_lost") is not None and not d.get("cancelled") and not d.get("billing")]
    for d in found:
        if d.get("runner_lost") is not None:
            continue
        started = spans.get(d.get("job_id"), ("", ""))[0]
        upstream = [x for x in lost if started and d.get("run_id") is not None and x.get("run_id") == d["run_id"]
                    and "" < spans.get(x["job_id"], ("", ""))[1] <= started]
        if upstream:
            d["runner_lost"] = max(x["runner_lost"] for x in upstream)
            d["after_lost"] = [x["job_id"] for x in upstream]


def _newest_runs(rollup: list) -> list:
    """The rollup with each check run reduced to its newest run per (workflow, name): a re-run supersedes the run
    before it, as it does for GitHub's own mergeability. A PR can carry a cancelled
    run superseded minutes later by a successful re-run; counting the cancelled one made a
    green PR read as failed. Commit-status contexts and entries without a time pass through unchanged."""
    newest: dict = {}
    rest = []
    for c in rollup:
        if not isinstance(c, dict) or not c.get("name") or not (c.get("completedAt") or c.get("startedAt")):
            rest.append(c)
            continue
        key = (c.get("workflowName") or "", c["name"])
        when = c.get("completedAt") or c.get("startedAt") or ""
        if key not in newest or when >= (newest[key].get("completedAt") or newest[key].get("startedAt") or ""):
            newest[key] = c
    return rest + list(newest.values())


def split_failed_checks(failed: list[str], required: set[str] | frozenset[str]) -> tuple[list[str], list[str]]:
    """The one definition of required vs. non-required failures: (required_failed,
    non_required_failed), preserving order."""
    return [n for n in failed if n in required], [n for n in failed if n not in required]


def required_check_contexts(repo_full_name: str, base_branch: str) -> set[str] | None:
    """The base branch's real required_status_checks.contexts, or None if it can't be
    read (no protection, no permission, API error) -- callers must not assume "empty".
    """
    result = _run(
        ["gh", "api", f"repos/{repo_full_name}/branches/{base_branch}/protection", "--jq", ".required_status_checks.contexts"],
        env=env_for(repo_full_name),
    )
    if result.returncode != 0:
        return None
    try:
        contexts = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(contexts, list):
        return None
    return {c for c in contexts if isinstance(c, str)}


def base_branch_name(repo_full_name: str, pr_number: int) -> str | None:
    result = _run(
        ["gh", "pr", "view", str(pr_number), "--repo", repo_full_name, "--json", "baseRefName", "--jq", ".baseRefName"],
        env=env_for(repo_full_name),
    )
    name = result.stdout.strip() if result.returncode == 0 else ""
    return name or None


REVIEW_MISSING = frozenset({"REVIEW_REQUIRED"})  # no review yet: await_review(); CHANGES_REQUESTED is rework


def read_merge_state(repo_full_name: str, pr_number: int):
    """(mergeStateStatus, reviewDecision) of the PR; COULD_NOT_READ when it cannot be read (not ("", ""), which is a
    PR GitHub reports no state for)."""
    result = _run(
        ["gh", "pr", "view", str(pr_number), "--repo", repo_full_name, "--json", "mergeStateStatus,reviewDecision"],
        env=env_for(repo_full_name),
    )
    if result.returncode != 0:
        log(f"decide: could not read the merge state of {repo_full_name}#{pr_number}")
        return COULD_NOT_READ
    try:
        data = json.loads(result.stdout)
        return str(data.get("mergeStateStatus") or ""), str(data.get("reviewDecision") or "")
    except (json.JSONDecodeError, AttributeError):
        log(f"decide: could not parse the merge state of {repo_full_name}#{pr_number}")
        return COULD_NOT_READ


def settle_merge_state(repo_full_name: str, pr_number: int):
    """mergeStateStatus, re-read while GitHub still reports UNKNOWN (about 30 seconds at most). COULD_NOT_READ when a
    read fails."""
    state = read_merge_state(repo_full_name, pr_number)
    if state is COULD_NOT_READ:
        return COULD_NOT_READ
    status = state[0]
    for _ in range(UNKNOWN_RETRIES if status == "UNKNOWN" else 0):
        time.sleep(UNKNOWN_RETRY_SECONDS)
        state = read_merge_state(repo_full_name, pr_number)
        if state is COULD_NOT_READ:
            return COULD_NOT_READ
        status = state[0]
        if status != "UNKNOWN":
            break
    return status


def first_run_failures(details: list[dict], names: list[str]) -> list[str]:
    """Of the failed checks `names`, those whose every failed job is still on its first run: a failure is re-run once
    on the same head before it counts as the change's (a check can fail on a transient registry 404 that hits other
    PRs in the same minute, and the PR would go to the builder as a code defect).
    A check with no readable job (a commit status) is never re-run."""
    fresh = []
    for name in dict.fromkeys(names):
        jobs = [d for d in details if d["name"] == name and d.get("runner_lost") is None]
        if jobs and all(d.get("job_id") and d.get("attempt") == 1 for d in jobs):
            fresh.append(name)
    return fresh


CI_BRIEF_JOBS = 3
CI_BRIEF_LINES = 40
CI_BRIEF_CHARS = 3000
# The log's `##[error]` lines and the lines around them, shown when the tail does not hold them all: steps that run
# after the failed one (an artifact upload, cleanup) push the failure out of the tail.
CI_BRIEF_ERROR_MARKER = "##[error]"
CI_BRIEF_ERRORS = 10
CI_BRIEF_ERROR_BEFORE = 20
CI_BRIEF_ERROR_AFTER = 5
CI_BRIEF_ERROR_CHARS = 4000
CI_BRIEF_LINE_CHARS = 300


def ci_failure_brief(repo_full_name: str, pr_number: int) -> str:
    """The builder's view of its PR's failed CI: each failed job (at most CI_BRIEF_JOBS), how to read its whole log,
    its error lines (_error_excerpt()) and the tail of that log. Empty when nothing failed. The builder used to get the
    failed checks' names only, never the test or error that failed; then the tail only, which after later steps held no
    error, so it "fixed" the warnings it found and the same check failed until its budget was spent."""
    try:
        return _ci_failure_brief(repo_full_name, pr_number)
    except Exception as e:  # noqa: BLE001 -- the brief is context; never the reason a builder does not run
        log(f"decide: could not read the failed CI of {repo_full_name}#{pr_number}: {e!r}")
        return ""


def _ci_failure_brief(repo_full_name: str, pr_number: int) -> str:
    details = failed_check_details(repo_full_name, pr_number)
    if details is COULD_NOT_READ:  # the brief is context: the builder reads the logs itself (the cause is logged)
        return ""
    failed = [d for d in details if d.get("runner_lost") is None and d.get("job_id")]
    if not failed:
        return ""
    parts = ["", "", "## Failed CI on this head (read these logs first)"]
    for d in failed[:CI_BRIEF_JOBS]:
        cmd = f"gh run view {d.get('run_id')} --repo {repo_full_name} --job {d['job_id']} --log-failed"
        parts += ["", f"### {d['name']}", f"Whole log: `{cmd}`"]
        log_run = _run(["gh", "run", "view", "--repo", repo_full_name, "--job", str(d["job_id"]), "--log-failed"],
                       env=env_for(repo_full_name))
        lines = [line.split("\t", 2)[-1] for line in (log_run.stdout or "").splitlines() if line.strip()]
        tail = "\n".join(lines[-CI_BRIEF_LINES:])[-CI_BRIEF_CHARS:]
        if log_run.returncode == 0 and tail:
            errors = _error_excerpt(lines, tail)
            if errors:
                parts += [f"Its `{CI_BRIEF_ERROR_MARKER}` lines, with the lines around them:", "```", errors, "```",
                          "The end of the log:"]
            parts += ["```", tail, "```"]
    if len(failed) > CI_BRIEF_JOBS:
        parts += ["", f"{len(failed) - CI_BRIEF_JOBS} more failed job(s): `gh pr checks {pr_number} --repo {repo_full_name}`"]
    return "\n".join(parts)


def _error_excerpt(lines: list[str], tail: str) -> str:
    """The log's first CI_BRIEF_ERRORS error lines and their nearest neighbours, within CI_BRIEF_ERROR_CHARS: the error
    lines are taken first, then the lines closest to them; "..." marks a gap. Empty when the log has no error line or
    `tail` already shows every one of them."""
    errors = [i for i, line in enumerate(lines) if CI_BRIEF_ERROR_MARKER in line][:CI_BRIEF_ERRORS]
    if all(lines[i] in tail for i in errors):
        return ""
    near = [(0, i) for i in errors]
    near += [(d, i - d) for i in errors for d in range(1, CI_BRIEF_ERROR_BEFORE + 1)]
    near += [(d, i + d) for i in errors for d in range(1, CI_BRIEF_ERROR_AFTER + 1)]
    kept: set[int] = set()
    size = 0
    for _, i in sorted(near):
        if 0 <= i < len(lines) and i not in kept:
            size += len(lines[i][:CI_BRIEF_LINE_CHARS]) + 1
            if size > CI_BRIEF_ERROR_CHARS:
                break
            kept.add(i)
    shown: list[str] = []
    previous = None
    for i in sorted(kept):
        if previous is not None and i > previous + 1:
            shown.append("...")
        shown.append(lines[i][:CI_BRIEF_LINE_CHARS])
        previous = i
    return "\n".join(shown)


def never_reported_required_checks(repo_full_name: str, pr_number: int) -> list[str]:
    """Required status contexts that have no check run and no status on the PR's head at all, while every check
    suite on that head has already completed: nothing is still to report, so waiting cannot resolve it (e.g. a job became a matrix and its context no longer reported). Empty when anything
    is unreadable or a suite is still running -- the caller then waits, as it always did."""
    try:
        head = current_head_sha(repo_full_name, pr_number)
        base = base_branch_name(repo_full_name, pr_number) if head else None
        required = required_check_contexts(repo_full_name, base) if base else None
        if not head or not required:
            return []
        data = _api_json(repo_full_name, f"commits/{head}/check-suites")
        suites = data.get("check_suites") if isinstance(data, dict) else None
        if not isinstance(suites, list):
            return []
        # A suite with no check runs is not counted (a runner app leaves one `queued` on every commit: waiting.py).
        counted = [x for x in suites if isinstance(x, dict) and x.get("latest_check_runs_count") != 0]
        if not counted or any(str(x.get("status") or "").lower() != "completed" for x in counted):
            return []
        runs = _api_json(repo_full_name, f"commits/{head}/check-runs?per_page=100")
        statuses = _api_json(repo_full_name, f"commits/{head}/status")
        if not isinstance(runs, dict) or not isinstance(runs.get("check_runs"), list) or not isinstance(statuses, dict):
            return []
        if int(runs.get("total_count") or 0) > len(runs["check_runs"]):
            return []  # paged: cannot say a context is absent
        reported = {r.get("name") for r in runs["check_runs"] if isinstance(r, dict)}
        reported |= {s.get("context") for s in statuses.get("statuses") or [] if isinstance(s, dict)}
        return sorted(required - reported)
    except Exception as e:  # noqa: BLE001 -- unreadable is "may still resolve"
        log(f"decide: could not look for never-reported checks of {repo_full_name}#{pr_number}: {e!r}")
        return []


_PASSED_CONCLUSIONS = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})  # what satisfies a required check


def _nothing_pending(repo_full_name: str, pr_number: int, status: str) -> bool:
    """True only when the head's checks are read and none is left to wait for. BLOCKED with named required checks:
    each has reported and succeeded. Otherwise (another status, or no required list to go by) no check or check
    suite is still running either, and the required checks (all of them, when the list is unreadable) succeeded.
    Anything unreadable is False: the PR then waits."""
    try:
        result = _run(
            ["gh", "pr", "view", str(pr_number), "--repo", repo_full_name, "--json", "statusCheckRollup",
             "--jq", ".statusCheckRollup"],
            env=env_for(repo_full_name),
        )
        rollup = json.loads(result.stdout) if result.returncode == 0 else None
        base = base_branch_name(repo_full_name, pr_number) if isinstance(rollup, list) else None
        if base is None:
            return False
        required = required_check_contexts(repo_full_name, base)

        def name(c: dict) -> str:
            return c.get("name") or c.get("context") or ""

        def pending(c: dict) -> bool:  # a check run, or a legacy commit status
            return c["status"] != "COMPLETED" if "status" in c else c.get("state") in ("PENDING", "EXPECTED")

        def passed(c: dict) -> bool:
            return c.get("conclusion") in _PASSED_CONCLUSIONS or c.get("state") == "SUCCESS"

        judged = [c for c in rollup if required is None or name(c) in required]
        # Pending is read from every run: an unfinished run's zero completedAt sorts it older than the run it re-runs.
        if any(pending(c) for c in judged) or not all(passed(c) for c in _newest_runs(judged)):
            return False
        if required and not required <= {name(c) for c in judged}:
            return False
        if status == "BLOCKED" and required:
            return True
        if (required is None and not rollup) or any(pending(c) for c in rollup):
            return False
        head = current_head_sha(repo_full_name, pr_number)
        data = _api_json(repo_full_name, f"commits/{head}/check-suites") if head else None
        suites = data.get("check_suites") if isinstance(data, dict) else None
        return isinstance(suites, list) and all(
            str(x.get("status") or "").lower() == "completed"
            for x in suites if x.get("latest_check_runs_count") != 0)
    except Exception as e:  # noqa: BLE001 -- unreadable is "may still resolve"
        log(f"decide: could not tell whether {repo_full_name}#{pr_number} has checks pending: {e!r}")
        return False


def _block_with_nothing_pending(repo_full_name: str, pr_number: int, status: str) -> tuple[str, str] | None:
    """merge_block_reason()'s answer for a block no check suite will lift, else None. A wait on a suite that has
    already completed is met at once, so the PR would loop."""
    if not _nothing_pending(repo_full_name, pr_number, status):
        return None
    state = read_merge_state(repo_full_name, pr_number)
    if state is COULD_NOT_READ:  # not "still blocked": no ACTION_BLOCKED (a DECISION) and no wait on a read that failed
        pool.defer(f"{repo_full_name}#{pr_number}: its merge state could not be read", pool.RecordUnread)
    again = state[0]
    if again == status:
        return ACTION_BLOCKED, (
            f"GitHub reports mergeStateStatus={status} although no check is left to finish and every required "
            "check that could be read succeeded -- waiting will not resolve it"
        )
    if again in ("CLEAN", "UNSTABLE", "HAS_HOOKS"):  # the last check finished between the two reads
        return ACTION_RETRY_MERGE, f"GitHub's mergeability changed from {status} to {again} -- merging again"
    return None


def merge_block_reason(repo_full_name: str, pr_number: int, owner_sign_off: bool = False) -> tuple[str, str]:
    """Diagnoses why a SURVIVES PR failed to actually merge, from GitHub's own
    mergeStateStatus (and reviewDecision), as (action, reason): what the fleet does next.
    ACTION_REBASE for a real conflict, ACTION_FIX for required checks that already failed or never reported,
    ACTION_BEHIND for a branch behind its base (the caller updates it), ACTION_ADDRESS_REVIEW when a
    reviewer requested changes (the builder's work), ACTION_REVIEW when a required review is missing (await_review()),
    ACTION_BLOCKED when GitHub still refuses with no check left to finish (a DECISION),
    ACTION_WAIT for everything else (a check that may
    still complete, or an unreadable block): the PR waits on its head sha's check suite.
    `owner_sign_off`: a bounds PR, whose missing (not rejecting) review is the sign-off decide() asks for, so it is not
    reported as the block and the checks are judged as if it were not missing.
    """
    def unread(what: str):  # an unreadable block is not "may resolve": the PR is not left waiting on it
        pool.defer(f"{repo_full_name}#{pr_number}: its {what} could not be read", pool.RecordUnread)

    state = read_merge_state(repo_full_name, pr_number)
    if state is COULD_NOT_READ:
        unread("merge state")
    status, review = state
    if status == "UNKNOWN":
        # Not a failure: GitHub is still computing. Wait it out; never decide on UNKNOWN while tries remain.
        for _ in range(UNKNOWN_RETRIES):
            time.sleep(UNKNOWN_RETRY_SECONDS)
            state = read_merge_state(repo_full_name, pr_number)
            if state is COULD_NOT_READ:
                unread("merge state")
            status, review = state
            if status != "UNKNOWN":
                break
        if status == "CLEAN":
            return ACTION_RETRY_MERGE, "GitHub's mergeability was still being computed and is now CLEAN -- merging again"
    review_msg = f"a required review is missing (reviewDecision={review}) -- a person has to review this PR"

    rework_msg = "a reviewer requested changes (reviewDecision=CHANGES_REQUESTED)"

    if status == "DIRTY":
        return ACTION_REBASE, "real git merge conflicts -- needs a rebase or merge from the base branch"
    if status in ("BEHIND", "BLOCKED"):
        # Failed checks win over BEHIND: in a busy strict-protection repo a red PR is almost
        # always also behind, and only updating the branch restarts CI, so it never reaches the
        # builder.
        details = failed_check_details(repo_full_name, pr_number)
        if details is COULD_NOT_READ:
            unread("check rollup")
        if any(d.get("unknown") for d in details):  # a lost runner cannot be told from a code failure
            unread("failed jobs")
        # A runner loss or a cancellation is not a code failure: only the real failures can need a fix.
        real = {d["name"] for d in details if d.get("runner_lost") is None}
        failed = [d["name"] for d in details if d["name"] in real]
        lost = [d["name"] for d in details if d["name"] not in real]
        if failed or lost:
            base = base_branch_name(repo_full_name, pr_number)
            required = required_check_contexts(repo_full_name, base) if base else None
            blocking = failed if required is None else [n for n in failed if n in required]
            is_behind = False
            if blocking and (required is not None or status == "BLOCKED"):
                is_behind = status == "BEHIND" or behind_base(repo_full_name, pr_number)
                if is_behind is COULD_NOT_READ:
                    unread("distance from its base")
            if is_behind:
                # The failure may be the base's own: update first, wait on the new head's checks, and send the
                # builder only if they fail again. An update is progress, not a builder attempt
                # (e.g. a dependency audit failing for want of a pin the base has).
                return ACTION_BEHIND, (
                    f"check(s) failed on a head that is behind its base: {', '.join(blocking)} -- updating the "
                    "branch from its base first, the builder is sent only if they fail again on the new head"
                )
            fresh = first_run_failures(details, failed if required is None else
                                       [n for n in failed if n in required])
            if fresh and (required is not None or status == "BLOCKED"):
                return ACTION_RERUN, (
                    f"check(s) failed on their first run: {', '.join(fresh)} -- re-run once before the builder is "
                    "sent (a registry or network blip is not a code failure)"
                )
            if required is None:
                if status == "BLOCKED" and failed:
                    # Can't tell which are required: don't claim they are.
                    return ACTION_FIX, (
                        f"check(s) already completed and failed: {', '.join(failed)} "
                        "(could not determine which are required) -- will not resolve on its own, needs a fix"
                    )
            else:
                required_failed, other_failed = split_failed_checks(failed, required)
                if required_failed:
                    msg = (
                        f"required check(s) already completed and failed: {', '.join(required_failed)} -- "
                        "will not resolve on its own, needs a fix"
                    )
                    if other_failed:
                        msg += f". Other check(s) also failed (not blocking): {', '.join(other_failed)}"
                    return ACTION_FIX, msg
                lost_required = [n for n in dict.fromkeys(lost) if n in required]
                if lost_required and status != "BEHIND":
                    behind = behind_base(repo_full_name, pr_number)
                    if behind is COULD_NOT_READ:
                        unread("distance from its base")
                    if behind:  # GitHub reports BLOCKED, not BEHIND, while a check is red
                        return ACTION_BEHIND, (
                            f"required check(s) failed for an infrastructure reason: {', '.join(lost_required)}, and the "
                            "branch is behind its base -- updating it restarts CI"
                        )
                    cancelled = {d["name"] for d in details if d.get("cancelled")}
                    why = ("were cancelled" if cancelled >= set(lost_required) else "lost their runner"
                           if not cancelled & set(lost_required) else "lost their runner or were cancelled")
                    return ACTION_RERUN, (
                        f"required check(s) {why}: {', '.join(lost_required)} -- not a code failure, the job is re-run"
                    )
            # Only non-required checks failed: they are not the cause of the block.
        if status == "BEHIND":
            return ACTION_BEHIND, "branch protection requires this PR to be up to date with its base branch first"
        if review == "CHANGES_REQUESTED":
            return ACTION_ADDRESS_REVIEW, rework_msg
        if review in REVIEW_MISSING and not owner_sign_off:
            return ACTION_REVIEW, review_msg
        if status == "BLOCKED" and (missing := never_reported_required_checks(repo_full_name, pr_number)):
            return ACTION_FIX, (
                f"required check(s) never reported on this head: {', '.join(missing)} -- every check suite has "
                "completed, so it will not resolve on its own; the fix is usually in the PR's own CI config"
            )
        if settled := _block_with_nothing_pending(repo_full_name, pr_number, status):
            return settled
        return ACTION_WAIT, "a required status check is not yet satisfied -- may resolve once checks complete"
    if review == "CHANGES_REQUESTED":
        return ACTION_ADDRESS_REVIEW, rework_msg
    if review in REVIEW_MISSING and not owner_sign_off:
        return ACTION_REVIEW, review_msg
    # CLEAN and UNKNOWN are retried after a delay instead (retry_clean_merge()).
    if status in ("UNSTABLE", "HAS_HOOKS", "DRAFT") and (
            settled := _block_with_nothing_pending(repo_full_name, pr_number, status)):
        return settled
    return ACTION_WAIT, f"could not merge (GitHub reports mergeStateStatus={status or 'UNKNOWN'})"


def _gate_read(reader: str, repo_full_name: str, pr_number: int, args: list[str], parse):
    """reads.read() for one `gh api` call of the CodeQL gate."""
    def run():
        try:
            env = env_for(repo_full_name)
        except RuntimeError:
            return None
        return _run(["gh", "api", *args], env=env)

    return reads.read(f"decide.{reader}", f"{repo_full_name}#{pr_number}", run, parse, lambda: "no token for its owner")


def _json_rows(result: subprocess.CompletedProcess):
    """The objects of a `--jq` listing, one per line; COULD_NOT_READ for a failed call or anything else."""
    if result.returncode != 0:
        return COULD_NOT_READ
    try:
        rows = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    except json.JSONDecodeError:
        return COULD_NOT_READ
    return rows if all(isinstance(row, dict) for row in rows) else COULD_NOT_READ


def _code_scanning(reader: str, repo_full_name: str, pr_number: int, query: str, *flags: str):
    """The rows of a code-scanning listing; _NOT_ENABLED or _NO_ANALYSIS when GitHub says there is none to read;
    COULD_NOT_READ for every other failure."""
    def parse(result):
        if result.returncode != 0:
            if _NOT_ENABLED_403.search(result.stderr or ""):
                return _NOT_ENABLED
            if _NO_ANALYSIS_404.search(result.stderr or ""):
                return _NO_ANALYSIS
        return _json_rows(result)

    return _gate_read(reader, repo_full_name, pr_number,
                      [*flags, f"repos/{repo_full_name}/code-scanning/{query}", "--jq", ".[]"], parse)


def _analyses_of_head(repo_full_name: str, pr_number: int, head_sha: str, analyses: list[dict]):
    """Those of the PR's analyses that are of `head_sha`: recorded against it, or against the PR's merge commit of it
    (a `pull_request` workflow analyses refs/pull/N/merge). COULD_NOT_READ when a merge commit could not be read."""
    exact = [a for a in analyses if a.get("commit_sha") == head_sha]
    if exact:
        return exact
    merged = [a.get("commit_sha") for a in analyses
              if a.get("ref") == f"refs/pull/{pr_number}/merge" and a.get("commit_sha")]
    for sha in list(dict.fromkeys(merged))[:_MERGE_COMMITS_READ]:
        parents = _gate_read("merge_commit", repo_full_name, pr_number,
                             [f"repos/{repo_full_name}/commits/{sha}", "--jq", ".parents[] | {sha}"], _json_rows)
        if parents is COULD_NOT_READ:
            return COULD_NOT_READ
        if head_sha in [p.get("sha") for p in parents[1:]]:  # the first parent is the base
            return [a for a in analyses if a.get("commit_sha") == sha]
    return []


def _analysis_runs_succeeded(repo_full_name: str, pr_number: int, head_sha: str, analyses: list[dict]):
    """True when every workflow that uploaded one of the head's analyses has finished successfully on the head: a
    matrix uploads one analysis per language, so the first one in does not make the head analysed. COULD_NOT_READ when
    the head's runs could not be read."""
    workflows = {str(a.get("analysis_key") or "").split(":")[0] for a in analyses}
    runs = _gate_read(
        "analysis_runs", repo_full_name, pr_number,
        ["--paginate", f"repos/{repo_full_name}/actions/runs?head_sha={head_sha}&per_page=100",
         "--jq", ".workflow_runs[] | {path, event, status, conclusion, run_number}"], _json_rows)
    if runs is COULD_NOT_READ:
        return COULD_NOT_READ
    newest: dict = {}
    for run in sorted(runs, key=lambda r: r.get("run_number") or 0):
        newest[(str(run.get("path") or "").split("@")[0], run.get("event"))] = run
    return all(run.get("status") == "completed" and run.get("conclusion") in _ANALYSIS_RUN_OK
               for (path, _), run in newest.items() if path in workflows)


def open_high_severity_codeql_alerts(repo_full_name: str, pr_number: int, head_sha: str):
    """Open code-scanning alerts introduced by this PR, at CODEQL_BLOCKING_SEVERITIES or above. GitHub's own
    mergeStateStatus -- the only thing merge_block_reason() reads -- does NOT reflect CodeQL unless it is configured
    as a required status check, and it usually is not: a PR can carry open high-severity alerts and would merge
    regardless, since every REQUIRED check was green.

    [] means there is nothing to block on, including a repo GitHub says has no code scanning to read. NOT_ANALYSED:
    the repo runs CodeQL and the head's analysis is not all in, so an empty alerts list would say nothing.
    COULD_NOT_READ: any other failed read. Neither of the two merges.
    """
    analyses = _code_scanning("pr_analyses", repo_full_name, pr_number,
                              f"analyses?pr={pr_number}&tool_name=CodeQL&per_page=100")
    if analyses is COULD_NOT_READ:
        return COULD_NOT_READ
    if analyses is _NOT_ENABLED:
        return []
    if analyses is _NO_ANALYSIS:
        analyses = []
    # The analysis is checked before the alerts are read: one that lands in between is then in the alerts.
    if analyses:
        of_head = _analyses_of_head(repo_full_name, pr_number, head_sha, analyses)
        if of_head is COULD_NOT_READ:
            return COULD_NOT_READ
        if not of_head:
            return NOT_ANALYSED
        succeeded = _analysis_runs_succeeded(repo_full_name, pr_number, head_sha, of_head)
        if succeeded is COULD_NOT_READ:
            return COULD_NOT_READ
        if not succeeded:
            return NOT_ANALYSED
    else:
        anywhere = _code_scanning("repo_analyses", repo_full_name, pr_number, "analyses?tool_name=CodeQL&per_page=1")
        if anywhere is COULD_NOT_READ:
            return COULD_NOT_READ
        if anywhere is _NOT_ENABLED:
            return []
        if anywhere is not _NO_ANALYSIS and anywhere:
            return NOT_ANALYSED  # the repo runs CodeQL, and has nothing for this PR yet
    alerts = _code_scanning("alerts", repo_full_name, pr_number,
                            f"alerts?pr={pr_number}&state=open&per_page=100", "--paginate")
    if alerts is COULD_NOT_READ:
        return COULD_NOT_READ
    if alerts is _NOT_ENABLED or alerts is _NO_ANALYSIS:
        return []
    return [a for a in alerts if (a.get("rule") or {}).get("security_severity_level") in CODEQL_BLOCKING_SEVERITIES]


def code_scanning_hold(result) -> str | None:
    """Why this result of open_high_severity_codeql_alerts() holds the merge unjudged, else None."""
    if result is COULD_NOT_READ:
        return "its code-scanning results could not be read"
    if result is NOT_ANALYSED:
        return "its head has no complete CodeQL analysis"
    return None


def format_codeql_comment(alerts: list[dict]) -> str:
    lines = []
    for alert in alerts:
        rule = alert.get("rule", {})
        location = alert.get("most_recent_instance", {}).get("location", {})
        severity = rule.get("security_severity_level", "unknown").upper()
        description = rule.get("description") or rule.get("id") or "unknown rule"
        path = location.get("path", "?")
        line = location.get("start_line", "?")
        lines.append(f"- **{severity}**: {description} ({path}:{line})")
    return (
        f"Prosecutor verdict **SURVIVES** and all required checks passed, but "
        f"{len(alerts)} open CodeQL alert(s) at {'/'.join(sorted(CODEQL_BLOCKING_SEVERITIES))} "
        f"severity were found on this PR -- not merged automatically:\n\n" + "\n".join(lines)
    )


def needs_human(repo_full_name: str, pr_number: int, situation: str, agent: str, outcome: str, cause: str,
                detail: str = "", *, fleet_side: bool = False) -> Decision:
    """The PR goes to `needs-human` with what stopped it (escalate.fail()); a person clears it. Never merges.
    `fleet_side`: a step of the fleet's own or of its environment failed (escalate.step_fault()), so no options are
    offered and no decider runs."""
    from consumer import routes  # lazy: routes imports transition, which imports this module

    if fleet_side:
        from consumer.escalate import fail_on_fault, step_fault
        from consumer.transition import Item

        ok = fail_on_fault(Item(repo_full_name, pr_number, "pr"), agent, outcome, step_fault(cause, detail))
    elif (agent, outcome) in routes.ROUTES and routes.ROUTES[(agent, outcome)].human == routes.FAILURE:
        # A failure route resolves its precondition first (a named condition, a gap, a running suite): only
        # when none applies is it `needs-human` (consumer/precondition.py).
        ok = routes.apply_route(agent, outcome, repo_full_name, pr_number, item_kind="pr", cause=cause,
                                detail=detail or cause)
    else:
        from consumer.escalate import fail

        from consumer.transition import Item

        ok = fail(Item(repo_full_name, pr_number, "pr"), agent, outcome, cause, detail or cause)
    return Decision(merged=False, action=ACTION_NEEDS_HUMAN,
                    reason=f"{situation}: {'needs-human' if ok else 'label FAILED'}, not merged")


def _head_with_ci_running(repo_full_name: str, pr_number: int):
    """The PR's head while a check suite on it is still running, else None. COULD_NOT_READ when the head or its
    check suites could not be read: never "no CI running" (the builder would be sent over a running suite); callers
    defer."""
    try:
        head = current_head_sha(repo_full_name, pr_number)
        data = _api_json(repo_full_name, f"commits/{head}/check-suites") if head else None
        suites = data.get("check_suites") if isinstance(data, dict) else None
        if not isinstance(suites, list):
            log(f"decide: could not read the CI of {repo_full_name}#{pr_number}'s head")
            return COULD_NOT_READ
        # A suite with no check runs is not counted (a runner app leaves one `queued` on every commit: waiting.py).
        running = any(str(x.get("status") or "").lower() != "completed"
                      for x in suites if x.get("latest_check_runs_count") != 0)
        return head if running else None
    except Exception as e:  # noqa: BLE001
        log(f"decide: could not read the CI of {repo_full_name}#{pr_number}'s head: {e!r}")
        return COULD_NOT_READ


def _defer_unread_ci(repo_full_name: str, pr_number: int) -> None:
    pool.defer(f"{repo_full_name}#{pr_number}: the CI on its head could not be read", pool.RecordUnread)


def work_on(repo_full_name: str, pr_number: int, action: str, situation: str, comment: str | None = None) -> Decision:
    """WORKING: the builder (ACTION_FIX) or rebaser (ACTION_REBASE) runs on this PR under its
    lease. Writes no label; `comment` (the reasoning the builder reads as its brief) is posted
    first. The caller (poll.py) dispatches the agent through budget.allow().

    The builder runs only on the finished CI of the head it would change: while a check suite on that head is still
    running, the PR waits on it instead, and its completion re-dispatches the PR (otherwise several builder runs in minutes, each push cancelling the CI of the one before, so no builder saw the test the
    second run broke)."""
    head = _head_with_ci_running(repo_full_name, pr_number) if action in (ACTION_FIX, ACTION_ADDRESS_REVIEW) else None
    if head is COULD_NOT_READ:  # not "no CI running": the builder is not sent over a suite that may still be running
        _defer_unread_ci(repo_full_name, pr_number)
    if head:
        return wait_for_checks(repo_full_name, pr_number, head,
                               f"{situation}: CI on {head[:8]} is still running, the builder waits for its result")
    if comment:
        post_comment(repo_full_name, pr_number, comment)
    return Decision(merged=False, action=action, reason=f"{situation}: {action} under the PR's lease, not merged",
                    text=comment or "")


def wait_for_checks(repo_full_name: str, pr_number: int, head_sha: str, situation: str) -> Decision:
    """`waiting` on event(check_suite, <head sha>), recorded by waiting.wait_on(); a completed
    check suite for that sha re-dispatches the PR."""
    from consumer import waiting  # lazy: waiting imports transition, which imports this module
    from consumer.transition import Item

    waited = waiting.wait_on(Item(repo_full_name, pr_number, "pr"), [], situation,
                             events=[("check_suite", head_sha)])
    state = "waiting on its check suite" if waited else "wait FAILED"
    return Decision(merged=False, action=ACTION_WAIT, reason=f"{situation}: {state}, not merged")


def wait_for_diff(repo_full_name: str, pr_number: int, situation: str) -> Decision:
    """`waiting` on a timed re-check (waiting.wait_for_diff_retry()), which re-dispatches the PR to read its diff
    again. Nothing here needs a person's decision."""
    from consumer import waiting  # lazy: waiting imports transition, which imports this module
    from consumer.transition import Item

    waited = waiting.wait_for_diff_retry(Item(repo_full_name, pr_number, "pr"), situation)
    state = "waiting to read it again" if waited else "wait FAILED"
    return Decision(merged=False, action=ACTION_WAIT, reason=f"{situation}: {state}, not merged", keep_verdict=True)


def wait_for_code_scanning(repo_full_name: str, pr_number: int, situation: str) -> Decision:
    """`waiting` on a timed re-check (waiting.wait_for_code_scanning_retry()), which re-dispatches the PR once the
    CodeQL gate can judge its head. Re-reads that keep failing end on the retry path's fleet gap. The gate is the
    fleet's own, not the prosecutor's, so the re-check reuses the verdict."""
    from consumer import waiting  # lazy: waiting imports transition, which imports this module
    from consumer.transition import Item

    waited = waiting.wait_for_code_scanning_retry(Item(repo_full_name, pr_number, "pr"), situation)
    state = "waiting to read them again" if waited else "wait FAILED"
    return Decision(merged=False, action=ACTION_WAIT, reason=f"{situation}: {state}, not merged", keep_verdict=True)


def unreadable_diff(repo_full_name: str, pr_number: int, situation: str) -> Decision:
    """The step for a PR whose diff pr_diff() just failed to read: wait_for_diff(), or `needs-human` when no later
    read can succeed (take_unservable_diff()). Never merges, and runs no prosecutor."""
    why = take_unservable_diff(repo_full_name, pr_number)
    if why is None:
        return wait_for_diff(repo_full_name, pr_number, situation)
    return needs_human(
        repo_full_name, pr_number, f"{situation}: {why}", "merge", "DIFF_UNSERVABLE",
        f"the PR's diff can never be read: {why}",
        f"{why[0].upper()}{why[1:]}. The fleet never merges a diff it has not read (the bounds check), and reading "
        "it again cannot succeed while the PR is this size: it has to be split into smaller PRs, or closed.")


def route_verdict(repo_full_name: str, pr_number: int, route, token: str, prosecutor_text: str = "",
                  pr_title: str = "") -> Decision:
    """The next step a verdict's route names. A KEEP route (BROKEN, INERT) is WORKING. UNVERIFIED below HIGH
    confidence (the prosecutor could not verify the claim, or lacks an ability) goes to `needs-human`, unless a
    reviewer requested changes: that is the builder's work first."""
    if route.state == KEEP:
        return work_on(repo_full_name, pr_number, ACTION_FIX, token)
    if reworked := rework_if_rejected(repo_full_name, pr_number, token):
        return reworked
    from consumer.abilities import parse_missing
    from consumer.escalate import item_cause
    from consumer.prosecutor_confidence import parse_confidence_block

    missing = parse_missing(prosecutor_text)
    confidence = (parse_confidence_block(prosecutor_text) or ("none stated", ""))[0]
    named = f", names missing ability `{missing.name}`" if missing is not None else ""
    return needs_human(repo_full_name, pr_number, f"{token}: the claim could not be verified", "prosecutor", token,
                       item_cause(f"the prosecutor could not verify the claim (confidence {confidence}){named}", pr_title),
                       prosecutor_text or f"Prosecutor verdict {token}, with no reasoning recorded.")


def decide(
    repo_full_name: str,
    pr_number: int,
    token: str | None,
    verdict_head_sha: str,
    confidence: str | None = None,
    pr_title: str = "",
    pr_body: str | None = None,
    prosecutor_text: str = "",
    no_verdict_cause: str | None = None,
) -> Decision:
    """Acts on a verdict. Returns a Decision naming what happened, for the caller to log
    and to branch on (`.merged`, `.action`) -- never by parsing `.reason`'s free text.

    The one real safety check: re-reads the PR's CURRENT head SHA immediately before
    merging and refuses unless it still matches the SHA the verdict was actually recorded
    against. A verdict about commit A must never authorize merging commit B -- a
    `synchronize` event landing between the verdict being recorded and this decision
    running is exactly the race this closes, fail closed (no merge) if the check itself
    cannot be read.

    An UNVERIFIED verdict with confidence == "HIGH" on a PR that references its issue takes that exact same path
    below (no separate check): the issue's post-merge step checks what the prosecutor could not
    (closure.unverified_at_merge()). LOW, missing, no linked issue or anything else goes to `needs-human`
    (route_verdict(), with `prosecutor_text`, the prosecutor's full output).

    SURVIVES-INCOMPLETE takes the same merge path as SURVIVES, but only once its remaining
    scope has been forked (the PR carries the remaining-scope `filed` marker). Without the
    marker the prosecutor is re-dispatched ONCE to produce the block; if the scope still
    can't be forked, the PR goes to `needs-human`. A re-dispatch that ends without a verdict
    is counted apart from the prosecutor's other runs (no_verdict.SCOPE_RERUN).

    No token (`no_verdict_cause` says why) is not a result: _no_progress() routes it, and it never merges.
    """
    if token is None:
        return _no_progress(repo_full_name, pr_number, verdict_head_sha, no_verdict_cause)

    confidence_merge = token == "UNVERIFIED" and confidence == "HIGH" and find_referenced_issue(pr_body) is not None

    # Ratchet: a PR touching the bounds manifest, CODEOWNERS or the guard is never
    # merged without the owner's approval of its current head, whatever the verdict. Without
    # one it becomes a DECISION for the owner. Fails
    # closed: with an unreadable diff nothing is merged (unreadable_diff()).
    diff = pr_diff(repo_full_name, pr_number)
    if diff is None:
        return unreadable_diff(
            repo_full_name, pr_number,
            f"{token}: could not read the PR diff to check for bounds changes (fail closed)")
    # Verdict and checks are routed first, as for any PR: a bounds PR is held for the owner only once they
    # would let it merge (see bounds_hold below).
    touched, shrink = bounds_touched(diff)
    approval = ""  # owner_approval() of the current head; read only for a bounds PR that could merge

    def bounds_hold() -> Decision:
        return needs_human(
            repo_full_name, pr_number, f"{token}: touches bounds-owned path(s), owner sign-off required",
            "merge", "BOUNDS_SIGN_OFF",
            f"owner sign-off required, approve the PR to give it: touches bounds-owned path(s) {', '.join(touched)}",
            format_bounds_ask(touched, shrink, pr_body),
        )

    route = route_for("prosecutor", token)
    # A KEEP route (BROKEN, INERT: the builder works on the PR) is unconditional: a confidence
    # merge can only ever override `needs-human`, never a defect verdict.
    if route.state == KEEP or (route.state is not None and not confidence_merge):
        return route_verdict(repo_full_name, pr_number, route, token, prosecutor_text, pr_title)

    fork_links: list[str] | None = None
    if token == "SURVIVES-INCOMPLETE":
        fork_links = filed_issue_links(repo_full_name, pr_number)
        if fork_links is COULD_NOT_READ:  # not "nothing filed": the prosecutor would run again and fork it again
            pool.defer(f"{repo_full_name}#{pr_number}: its filed-scope comment could not be read", pool.RecordUnread)
        if fork_links is None:
            reprosecution: dict = {}
            new_token = prosecute_pr(
                repo_full_name, pr_number, verdict_head_sha, pr_title, pr_body, result=reprosecution,
                scope_rerun=True,
            )
            if reprosecution.get("waiting"):  # the PR already waits (consumer/no_verdict.py): nothing to decide
                return Decision(merged=False, action=ACTION_WAIT, reason=reprosecution["waiting"])
            if new_token is None:
                return _no_progress(repo_full_name, pr_number, verdict_head_sha, reprosecution.get("cause"),
                                    scope_rerun=True)
            new_route = route_for("prosecutor", new_token)
            if new_route.state == KEEP:
                return route_verdict(repo_full_name, pr_number, new_route, new_token, reprosecution.get("full_text") or "", pr_title)
            if new_token == "SURVIVES-INCOMPLETE":
                fork_links = filed_issue_links(repo_full_name, pr_number)
                if fork_links is COULD_NOT_READ:
                    pool.defer(f"{repo_full_name}#{pr_number}: its filed-scope comment could not be read",
                               pool.RecordUnread)
                if fork_links is None:
                    if reworked := rework_if_rejected(repo_full_name, pr_number, token):
                        return reworked
                    reason = "the re-prosecution produced no fileable '### Remaining scope' block, or filing it failed"
                    return needs_human(
                        repo_full_name, pr_number, f"{token}: remaining scope could not be forked",
                        "prosecutor", "SCOPE_NOT_FORKED", f"remaining scope could not be forked: {reason}",
                        fleet_side=True,
                    )
            else:
                token = new_token  # re-prosecution changed the verdict: judge it on its own terms
                if new_route.state is not None:
                    return route_verdict(repo_full_name, pr_number, new_route, token, reprosecution.get("full_text") or "", pr_title)

    # Only remaining cases: SURVIVES, SURVIVES-INCOMPLETE (scope forked), or UNVERIFIED with HIGH confidence -- mergeable.
    label_token = "UNVERIFIED (HIGH confidence)" if confidence_merge else token
    live_sha = current_head_sha(repo_full_name, pr_number)
    if live_sha is None:
        # Never left stateless: re-dispatched once after a short delay (a second failure is a DECISION).
        return retry_clean_merge(
            repo_full_name, pr_number, verdict_head_sha, token,
            f"{label_token}: could not read current head sha, not merged (fail closed)",
            "the PR's current head sha could not be read")

    def stale(new_sha: str) -> Decision:
        # The new head has its own check suite: wait on it.
        return wait_for_checks(
            repo_full_name, pr_number, new_sha,
            f"{label_token}: stale verdict (was for {verdict_head_sha}, PR is now at {new_sha}), not merged")

    if live_sha != verdict_head_sha:
        return stale(live_sha)

    codeql_alerts = open_high_severity_codeql_alerts(repo_full_name, pr_number, live_sha)
    hold = code_scanning_hold(codeql_alerts)
    if hold:
        return wait_for_code_scanning(repo_full_name, pr_number, f"{label_token}: {hold} (fail closed)")
    if codeql_alerts:
        # Same comment-then-auto-fix flow a prosecutor's own blocking verdict already uses -- a
        # real, fixable-sounding defect, whatever found it: the next new check this pipeline
        # gates on reuses this path with zero changes here.
        return work_on(
            repo_full_name, pr_number, ACTION_FIX,
            f"{label_token}: {len(codeql_alerts)} open high/critical CodeQL alert(s)",
            comment=format_codeql_comment(codeql_alerts),
        )

    squash_body = squash_body_with_trailers(repo_full_name, pr_number, pr_body)
    if touched:
        approval = owner_approval(repo_full_name, pr_number, live_sha)
        if approval is COULD_NOT_READ:  # not "not approved": never merged, and never asked for again
            pool.defer(f"{repo_full_name}#{pr_number}: its reviews could not be read", pool.RecordUnread)
    held = bool(touched) and not approval  # an approved bounds PR is merged, and routed, as any other
    # Before the merge, not only after a failed one: a review the branch protection does not require blocks nothing.
    rejected = review_rejected(repo_full_name, pr_number)

    if held:
        held_state = read_merge_state(repo_full_name, pr_number)
        if held_state is COULD_NOT_READ:  # not "not mergeable": the bounds hold decides on it
            pool.defer(f"{repo_full_name}#{pr_number}: its merge state could not be read", pool.RecordUnread)
        if held_state[0] in ("CLEAN", "UNSTABLE", "HAS_HOOKS") and not rejected:
            return bounds_hold()

    def try_merge() -> bool:
        if held or rejected:
            return False  # the ratchet (a bounds PR without the owner's approval), or changes requested
        extra = {"title": pr_title} if pr_title else {}
        if squash_body is not None:
            extra["body"] = squash_body
        return merge(repo_full_name, pr_number, verdict_head_sha, **extra)

    if try_merge():
        return _merged(repo_full_name, pr_number, label_token, fork_links)
    moved_to = None if held else current_head_sha(repo_full_name, pr_number)
    if moved_to and moved_to != verdict_head_sha:  # pushed to since the check above: not a block on this head
        return stale(moved_to)

    action, reason = merge_block_reason(repo_full_name, pr_number, owner_sign_off=held)
    # A conflict, a failed check or a branch behind its base comes first; anything else is the review's rework.
    if rejected and action not in (ACTION_REBASE, ACTION_FIX, ACTION_RERUN, ACTION_BEHIND, ACTION_ADDRESS_REVIEW):
        action, reason = ACTION_ADDRESS_REVIEW, REVIEW_REJECTED
    situation = f"{label_token}: merge failed ({reason})"
    # A bounds PR is BLOCKED until the code owner approves it, so mergeStateStatus cannot gate the hold: only a
    # conflict, a failed required check, a branch behind its base or CI still running comes before it.
    if held and action not in (ACTION_REBASE, ACTION_FIX, ACTION_RERUN, ACTION_BEHIND, ACTION_ADDRESS_REVIEW):
        ci_head = _head_with_ci_running(repo_full_name, pr_number) if action == ACTION_WAIT else None
        if ci_head is COULD_NOT_READ:
            _defer_unread_ci(repo_full_name, pr_number)
        if ci_head:
            return wait_for_checks(repo_full_name, pr_number, live_sha, situation)
        return bounds_hold()
    comment = f"Prosecutor verdict **{token}**, but could not merge: {reason}."

    if action == ACTION_RETRY_MERGE:
        if try_merge():
            return _merged(repo_full_name, pr_number, label_token, fork_links)
        action, reason = ACTION_WAIT, CLEAN_MERGE_FAILED + " after its mergeability settled"
        situation = f"{label_token}: merge failed ({reason})"

    if action == ACTION_BEHIND:
        from consumer import merge_order  # lazy: merge_order imports this module

        ahead = merge_order.ahead_of(repo_full_name, pr_number)
        if ahead is COULD_NOT_READ:  # not "first in the order": the branch is never updated out of turn
            pool.defer(f"{repo_full_name}#{pr_number}: the merge order could not be read", pool.RecordUnread)
        if ahead is not None:
            return merge_order.wait_for_turn(repo_full_name, pr_number, ahead, f"{label_token}: behind base")
        if update_branch(repo_full_name, pr_number):
            # A mechanical fix, not a hold: the PR waits on the check suite of the head the
            # update produces.
            new_sha = head_after_update(repo_full_name, pr_number, live_sha)
            from consumer import budget  # lazy
            from consumer import poll  # lazy: poll imports this module

            # Progress, not a builder attempt: if the checks fail again on the new head, the builder is sent
            # even with the budget spent (the merge commit is a fleet push, so GitHub shows no human progress).
            budget.record_progress(repo_full_name, pr_number, "updated from base after a failed check")

            poll.carry_verdict(repo_full_name, pr_number, new_sha)
            return wait_for_checks(
                repo_full_name, pr_number, new_sha or live_sha,
                f"{label_token}: was behind base, updated from it -- a fresh check will follow",
            )
        return needs_human(repo_full_name, pr_number, situation, "merge", "UPDATE_FAILED",
                        "updating the branch from its base failed", f"{comment} Updating the branch from its base failed.",
                        fleet_side=True)
    if action == ACTION_RERUN:
        return rerun_lost_runners(repo_full_name, pr_number, live_sha, situation, comment)
    if action in (ACTION_FIX, ACTION_REBASE):
        return work_on(repo_full_name, pr_number, action, situation, comment=comment)
    if action == ACTION_ADDRESS_REVIEW:
        return rework_review(repo_full_name, pr_number, live_sha, token, situation)
    if action == ACTION_REVIEW:
        return await_review(repo_full_name, pr_number, live_sha, token, situation, reason)
    if action == ACTION_BLOCKED:
        return needs_human(repo_full_name, pr_number, situation, "merge", "MERGE_FAILED", reason, comment)
    if reason.startswith((UNKNOWN_MERGE_FAILED, CLEAN_MERGE_FAILED)):
        # CLEAN, or still UNKNOWN after the re-reads: the check suite at this head has already completed, so
        # waiting on it would never be released. Retry the merge once after a delay instead.
        return retry_clean_merge(repo_full_name, pr_number, live_sha, token, situation, reason)
    return wait_for_checks(repo_full_name, pr_number, live_sha, situation)


CLEAN_MERGE_FAILED = "could not merge (GitHub reports mergeStateStatus=CLEAN)"
UNKNOWN_MERGE_FAILED = "could not merge (GitHub reports mergeStateStatus=UNKNOWN)"


def _merged(repo_full_name: str, pr_number: int, label_token: str, fork_links: list[str] | None) -> Decision:
    """After a successful merge: clear the state, link forked scope."""
    fleet_events.stage(repo_full_name, pr_number, fleet_events.MERGED, item_kind="pr")
    # A merged PR keeps no state label (state labels left on merged PRs are stale).
    from consumer.transition import Item, transition
    try:
        transition(Item(repo_full_name, pr_number, "pr"), None)
    except Exception as e:  # noqa: BLE001 -- the merge happened; clearing is best-effort
        log(f"decide: {repo_full_name}#{pr_number} merged but state clear failed: {e}")
    if fork_links is not None:
        post_comment(
            repo_full_name, pr_number,
            "Merged on a **SURVIVES-INCOMPLETE** verdict; the remaining scope was forked into follow-up issue(s):\n\n"
            + "\n".join(f"- {link}" for link in fork_links),
        )
    return Decision(merged=True, action=None, reason=f"{label_token}: merged")


def retry_clean_merge(repo_full_name: str, pr_number: int, live_sha: str, token: str, situation: str,
                      reason: str) -> Decision:
    """A merge failed on a CLEAN, passing PR with a SURVIVES verdict: never left stateless. The first
    failure records `waiting` on the head's next check_suite and re-dispatches the PR once after a
    short delay through the pool; a second consecutive failure puts the PR at `needs-human` with the error."""
    from consumer import waiting  # lazy: waiting imports transition, which imports this module
    from consumer.pool import submit_background
    from consumer.transition import Item

    item = Item(repo_full_name, pr_number, "pr")
    _, rec = waiting.find_record(item)
    if rec is COULD_NOT_READ:  # not "no earlier failure": the "failed twice" cap must not reset
        pool.defer(f"{repo_full_name}#{pr_number}: its fleet record could not be read", pool.RecordUnread)
    if waiting.MERGE_RETRY_MARK in (waiting.as_unknown(rec) or {}).get("reason", ""):
        return needs_human(
            repo_full_name, pr_number, situation, "merge", "MERGE_FAILED",
            f"the merge failed twice in a row although GitHub reports the PR CLEAN: {reason}",
            f"Prosecutor verdict **{token}**, but the merge failed twice in a row while GitHub reports "
            f"the PR CLEAN: {reason}.",
            fleet_side=True,
        )
    if not waiting.wait_for_merge_retry(item, live_sha, situation):
        return Decision(merged=False, action=ACTION_WAIT, reason=f"{situation}: wait FAILED, not merged",
                        keep_verdict=True)
    submit_background(waiting.release_merge_retry, repo_full_name, pr_number)
    return Decision(merged=False, action=ACTION_WAIT, keep_verdict=True,
                    reason=f"{situation}: waiting, re-dispatched once after a short delay, not merged")


def rerun_lost_runners(repo_full_name: str, pr_number: int, live_sha: str, situation: str, comment: str) -> Decision:
    """Required checks that failed for an infrastructure reason, on a branch up to date with its base. A lost runner
    (spot instances are reclaimed as a matter of course) is re-run on every attempt and the PR waits on the head's
    check suite: never terminal. A cancelled job is re-run once; cancelled again on its re-run, it is not a one-off
    and the PR goes to `needs-human` under that cause. A job GitHub would not start for the account's billing goes to the owner,
    the only one who can fix billing. A required check that failed on its first run (first_run_failures()) is re-run
    once the same way; failing again on the same head, it goes to the builder, as does a re-run that cannot be
    started."""
    base = base_branch_name(repo_full_name, pr_number)
    required = required_check_contexts(repo_full_name, base) if base else None
    every = failed_check_details(repo_full_name, pr_number)
    if every is COULD_NOT_READ or any(d.get("unknown") for d in every):
        # Not "nothing to re-run": the builder is not sent over a rollup or a job that could not be read.
        pool.defer(f"{repo_full_name}#{pr_number}: its failed checks could not be read", pool.RecordUnread)
    details = [d for d in every if required is None or d["name"] in required]
    lost = [d for d in details if d.get("runner_lost") is not None]
    fresh = first_run_failures(details, [d["name"] for d in details])
    billing = [d["name"] for d in lost if d.get("billing")]
    if billing:
        return needs_human(repo_full_name, pr_number, situation, "merge", "BILLING",
                           "GitHub did not start required checks because of the account's billing", (
            f"{comment} GitHub did not start {', '.join(billing)} because of the account's billing (payments or "
            "spending limit), and the branch is up to date with its base. Only you can fix billing: reply here once "
            "it is fixed and the fleet re-runs it."), fleet_side=True)
    again = [d["name"] for d in lost if d.get("cancelled") and d["runner_lost"] > 1]
    if again:
        return needs_human(repo_full_name, pr_number, situation, "merge", "CANCELLED_AGAIN",
                        f"required check(s) cancelled again after a re-run: {', '.join(again)}",
                        f"{comment} {', '.join(again)} was cancelled again after the fleet re-ran it.")
    rerun = lost + [d for d in details if d["name"] in fresh and d.get("runner_lost") is None]
    # A required gate cannot pass until the lost job it follows is re-run too, required or not.
    needed = {job_id for d in rerun for job_id in d.get("after_lost", ())}
    rerun += [d for d in every if d.get("job_id") in needed and d not in rerun]
    jobs = list(dict.fromkeys((d.get("run_id"), d["job_id"]) for d in rerun if d.get("job_id")))
    if not jobs or not rerun_jobs(repo_full_name, jobs):
        # The one re-run could not be started (a run too old to re-run, a job with no id): the failure is not
        # a decision, so the builder reads the failed logs as it would after a second failure. It used to go to
        # needs-human.
        return work_on(repo_full_name, pr_number, ACTION_FIX, situation,
                       comment=f"{comment} The fleet could not re-run the failed job(s), so the builder reads "
                               "the failed logs instead.")
    attempts = ", ".join(f"{d['name']} attempt {d['runner_lost'] or d.get('attempt')}"
                         f"{' (cancelled)' if d.get('cancelled') else ''}{'' if d.get('runner_lost') else ' (first run)'}"
                         for d in rerun)
    return wait_for_checks(repo_full_name, pr_number, live_sha, f"{situation}: re-ran {len(jobs)} failed job(s) ({attempts})")


def _no_progress(repo_full_name: str, pr_number: int, head_sha: str, cause: str | None = None,
                 scope_rerun: bool = False) -> Decision:
    """The prosecutor's run ended without a verdict: routed by the shared rule (consumer/no_verdict.py), one
    retry at this head and then a wait on a fleet gap, never `needs-human`. An unnamed `cause` counts as a run
    with no verdict line. `scope_rerun`: the run was decide()'s remaining-scope re-prosecution, counted apart."""
    from consumer import no_verdict, poll  # lazy: both import this module
    from consumer.transition import Item

    cause = cause or no_verdict.NO_VERDICT_LINE

    def rerun():
        if poll.redispatch_pr(repo_full_name, pr_number, poll.NO_VERDICT_RETRY, force_prosecute=True) is COULD_NOT_READ:
            # Not "retried": the PR could not be read, so nothing ran. The message is redelivered.
            pool.defer(f"{repo_full_name}#{pr_number}: the PR could not be read, so its retry did not run",
                       pool.RecordUnread)

    routed = no_verdict.after_no_verdict(
        Item(repo_full_name, pr_number, "pr"), no_verdict.SCOPE_RERUN if scope_rerun else "prosecutor",
        cause, head_sha, retry=rerun)
    return Decision(merged=False, action=ACTION_WAIT,
                    reason=f"NONE: the prosecutor produced no verdict ({cause}): {routed.detail}, not merged")
