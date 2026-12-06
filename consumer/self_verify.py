"""Self-verification mode of post-merge verification, for issues in biffo-fleet itself.

Instead of dispatching a verifier agent (or asking a human), search the fleet's own
*subsequent* real dispatches -- prosecutor verdict comments posted after the fix merged --
for the evidence each done-when item names, e.g. a `### Confidence` block on an UNVERIFIED
verdict or a `### Remaining scope` block on a SURVIVES-INCOMPLETE verdict.

"The poller runs the merged commit" needs no search: the fleet's own code asks whether the running poller's commit
contains the merge (self_deploy.running_includes()).

Each item becomes `pass` (observed, quoted as evidence), `unverifiable` with an explicit "not yet observed"
(judged, not observed so far) or `unjudgeable` (this code has no way to judge it: the closer may meet it with its own
quoted evidence) -- never `fail`, since absence so far is not a regression.
Pure search/format logic takes comments as data; only fetch_* touch gh.
"""
from __future__ import annotations

import json
import re
import subprocess

from consumer.credentials import env_for
from consumer.live_done_when import (ItemResult, VerificationRecord, PASS, UNVERIFIABLE, UNJUDGEABLE,
                                     classify_issue_body, format_record)
from consumer.owner_comments import trusted_comments
from consumer.reads import COULD_NOT_READ
from consumer.self_deploy import FLEET_REPO, running_includes

NOT_YET_OBSERVED = "not yet observed"
NO_HEADING = "item names no `### Heading` evidence block to search for"

# The clause saying the poller runs the merged commit. Alone it is the whole item; with more after it, the rest is
# something this code cannot judge.
_RUNNING_RE = re.compile(
    r"^\W*(?:after (?:the )?merge,?\s+)?(?:the\s+)?(?:running\s+)?(?:fleet(?:'s)?\s+)?poller\s+"
    r"(?:runs|is running|restarts on|has restarted on|is on)\s+(?:the\s+)?merged?\s+(?:commit|change|code)\b", re.I)

# Parentheses holding only a PR/issue number or a commit sha add no requirement. Any other parenthesised text is part
# of what the item asks.
_REFERENCE_RE = re.compile(
    r"\(\s*(?:(?:PR|issue|commit)\s+)?(?:(?:[\w.-]+/[\w.-]+)?#\d+|`?(?=[a-f]*\d)[0-9a-f]{7,40}`?)\s*\)", re.I)

_HEADING_RE = re.compile(r"`(###\s+[A-Za-z][^`\n]*?)\s*`")
_TOKEN_RE = re.compile(r"\b(SURVIVES-INCOMPLETE|SURVIVES|UNVERIFIED|BROKEN|REFUTED)\b")
_VERDICT_LINE_RE = re.compile(r"^VERDICT:\s*(\S+)\s*$", re.MULTILINE)


def is_fleet_repo(repo_full_name: str) -> bool:
    return repo_full_name == FLEET_REPO


def running_commit_item(item: str) -> str | None:
    """"whole" when the item only says the poller runs the merged commit, "part" when it says that and more, else
    None."""
    m = _RUNNING_RE.match(item or "")
    if not m:
        return None
    rest = _REFERENCE_RE.sub("", item[m.end():])
    return "part" if re.search(r"\w", rest) else "whole"


def needs_running_commit(items) -> bool:
    return any(running_commit_item(i) for i in items)


def evidence_spec(item: str):
    """(heading, verdict_token_or_None) the item names, or None if it names no
    `### Heading` block (then self-verification cannot judge it)."""
    m = _HEADING_RE.search(item or "")
    if not m:
        return None
    heading = " ".join(m.group(1).split())
    t = _TOKEN_RE.search(item[:m.start()] + " " + item[m.end():])
    return heading, (t.group(1) if t else None)


def _has_heading(text: str, heading: str) -> bool:
    return re.search(r"^" + re.escape(heading) + r"\s*$", text, re.MULTILINE) is not None


def find_matches(spec, comments) -> list[dict]:
    """comments: dicts with body/html_url. Matches carry the heading (and verdict token
    when the spec names one) in a real verdict comment (one ending in a VERDICT: line)."""
    heading, token = spec
    out = []
    for c in trusted_comments(comments):
        body = c.get("body") or ""
        v = _VERDICT_LINE_RE.findall(body)
        if not v or not _has_heading(body, heading):
            continue
        if token and v[-1].upper() != token:
            continue
        out.append(c)
    return out


def _judge_heading(item: str, spec, comments) -> ItemResult:
    matches = find_matches(spec, comments)
    if matches:
        urls = ", ".join(m.get("html_url") or "(no url)" for m in matches[:5])
        return ItemResult(item, PASS, f"{len(matches)} match(es): {urls}")
    what = f"`{spec[0]}`" + (f" on a {spec[1]} verdict" if spec[1] else "")
    return ItemResult(item, UNVERIFIABLE, f"{NOT_YET_OBSERVED}: no verdict comment with {what} since the merge")


def build_record(items, comments, merge_shas=()) -> VerificationRecord | None:
    """`merge_shas`: the merge commits the running poller must contain for a "poller runs the merged commit" item.
    None when `comments` is COULD_NOT_READ and an item needs them: a record would say "not yet observed" of what was
    never looked at."""
    if comments is COULD_NOT_READ and any(evidence_spec(i) for i in items):
        return None
    results = []
    shas = [s for s in merge_shas if s]
    answers = {s: running_includes(s) for s in shas} if needs_running_commit(items) else {}
    missing = [s for s, has in answers.items() if has is False]
    unread = [s for s, has in answers.items() if has is COULD_NOT_READ]
    merged = ", ".join(s[:10] for s in shas)
    for item in items:
        running, spec = running_commit_item(item), evidence_spec(item)
        if running and (not shas or missing or unread):
            why = (f"the running poller does not yet contain merge commit {', '.join(s[:10] for s in missing)}"
                   if missing else f"whether the running poller contains merge commit "
                   f"{', '.join(s[:10] for s in unread)} could not be read" if unread
                   else "the merge commit could not be read")
            results.append(ItemResult(item, UNVERIFIABLE, f"{NOT_YET_OBSERVED}: {why}"))
        elif running == "whole":
            results.append(ItemResult(item, PASS, f"the running poller's commit contains merge commit {merged} "
                                                  "(checked by the fleet's own code)"))
        elif spec is not None:
            results.append(_judge_heading(item, spec, comments))
        else:
            note = (f" (the running poller's commit does contain merge commit {merged}: judge the rest of the item)"
                    if running else "")  # reached for a running item only when every commit was read as contained
            results.append(ItemResult(item, UNJUDGEABLE, NO_HEADING + note))
    return VerificationRecord(tuple(results))


def _gh_json(args, env):
    r = subprocess.run(["gh", *args], env=env, capture_output=True, text=True)
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout or "null")
    except ValueError:
        return None


def _fetch_pr(repo_full_name: str, pr_number: int) -> dict:
    data = _gh_json(["api", f"repos/{repo_full_name}/pulls/{pr_number}"], env_for(repo_full_name))
    return data if isinstance(data, dict) else {}


def fetch_merged_at(repo_full_name: str, pr_number: int):
    return _fetch_pr(repo_full_name, pr_number).get("merged_at")


def fetch_merge_sha(repo_full_name: str, pr_number: int):
    return _fetch_pr(repo_full_name, pr_number).get("merge_commit_sha")


def fetch_closing_prs(repo_full_name: str, issue_number: int) -> list[dict]:
    """The merged PRs that reference the issue as theirs, oldest merge first: {number, mergedAt, sha}. [] when they
    cannot be read."""
    from consumer.waiting import _CLOSING_REF  # lazy: waiting is not needed to judge items

    try:
        rows = _gh_json(["pr", "list", "--repo", repo_full_name, "--state", "merged", "--search", f"#{issue_number}",
                         "--limit", "50", "--json", "number,title,body,mergeCommit,mergedAt"], env_for(repo_full_name))
    except RuntimeError:
        return []
    pattern = re.compile(_CLOSING_REF.format(n=issue_number), re.IGNORECASE)
    found = [{"number": p.get("number"), "mergedAt": p.get("mergedAt"), "sha": (p.get("mergeCommit") or {}).get("oid")}
             for p in (rows if isinstance(rows, list) else [])
             if isinstance(p, dict) and p.get("mergedAt")
             and pattern.search(f"{p.get('title') or ''}\n{p.get('body') or ''}")]
    return sorted(found, key=lambda p: p["mergedAt"])


def fetch_comments_since(repos, since: str):
    """Issue/PR comments across the given repos created after `since`. COULD_NOT_READ when any repo's could not be
    read: never a shorter list, which would read as "not yet observed"."""
    out = []
    for repo in sorted(repos):
        try:
            data = _gh_json(["api", "--paginate", "--slurp",
                             f"repos/{repo}/issues/comments?since={since}&per_page=100"], env_for(repo))
        except RuntimeError:  # no token for the owner
            return COULD_NOT_READ
        if not isinstance(data, list):
            return COULD_NOT_READ
        for page in data:
            out += [c for c in (page if isinstance(page, list) else [page])
                    if isinstance(c, dict) and (c.get("created_at") or "") > since]
    return out


def self_verify(items, repo_full_name: str, pr_number: int, repos):
    """Record text for the issue, or None if the merge time can't be determined. COULD_NOT_READ when the comments it
    judges by could not be read: no record is made (verify_from_merged_pr defers)."""
    merged_at = fetch_merged_at(repo_full_name, pr_number)
    if not merged_at:
        return None
    shas = [fetch_merge_sha(repo_full_name, pr_number)] if needs_running_commit(items) else []
    return _record_since(items, repos, merged_at, shas)


def _record_since(items, repos, merged_at: str, shas):
    """The record text; COULD_NOT_READ when the comments it judges by could not be read."""
    comments = fetch_comments_since(repos, merged_at) if any(evidence_spec(i) for i in items) else []
    record = build_record(items, comments, shas)
    return COULD_NOT_READ if record is None else format_record(record)


def current_record(repo_full_name: str, issue_number: int, issue_body: str, repos=None) -> tuple[int, str] | None:
    """(newest merged PR number, record text) judging the issue's live items as things stand now. None when the
    issue has no live items or no merged PR of its own can be read, or the comments it judges by could not be read (no
    record: never a "not yet observed" one)."""
    cls = classify_issue_body(issue_body)
    items = list(cls.live_items) + list(cls.post_merge_items)
    if not items:
        return None
    prs = fetch_closing_prs(repo_full_name, issue_number)
    if not prs:
        return None
    if repos is None:
        from consumer.repos import load_enabled_repos

        repos = load_enabled_repos() | {repo_full_name}
    newest = prs[-1]
    record = _record_since(items, repos, newest["mergedAt"], [p["sha"] for p in prs])
    return None if record is COULD_NOT_READ else (newest["number"], record)
