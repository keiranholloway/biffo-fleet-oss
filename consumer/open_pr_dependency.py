"""When an issue's fix (or the code it describes) lives in a still-open PR, the issue must
WAIT on that PR -- not be parked at needs-human as NOT_READY, and not be re-implemented
(a real recurring case).

Detection is mechanical and runs before triage and before the implementer:
  - an open PR whose body says `Refs/Fixes/Closes/Resolves #N`,
  - an open PR whose head branch looks like `*issue-N*` or `agent/N`.
Also a match: the issue names an open PR (`PR #N`, or `#N` resolving to one), or a symbol the
issue says is missing exists only on an open PR head (`symbol_only_in_pr`; triage's BLOCKED_ON).
A held (any hold label) PR is never linked, to avoid deadlock.
A PR that merely touches a file the issue mentions is NOT a match: an issue naming an existing
file as context got chained to an unrelated held PR and deadlocked (re-applied on every claim).
On a match the fleet records a wait on the PR (consumer/waiting.py); the issue is released
once the PR merges or closes.
"""
from __future__ import annotations
from consumer.branding import PRODUCT_NAME

import json
import re
import subprocess
from collections.abc import Callable

from consumer import intake, reads
from consumer.credentials import env_for, gh_env
from consumer.issue_state import STATE_NEEDS_HUMAN, STATE_WAITING
from consumer.owner_comments import trusted_issues
from consumer.plan_preamble import without_shared_preamble
from consumer.reads import COULD_NOT_READ


def log(msg: str) -> None:
    print(msg, flush=True)


def _run(args: list[str], env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, env=env, capture_output=True, text=True)




def _repo_slug_ok(slug: str | None, repo: str | None) -> bool:
    return not slug or (bool(repo) and slug.lower() == repo.lower())


def pr_references_issue(pr: dict, issue_number: int, repo: str | None = None) -> bool:
    """`Refs/Fixes/Closes/Resolves #N` in the PR body, tolerating a colon, markdown
    emphasis/backticks around the keyword or the reference, and an `owner/repo#N` form
    when it names this repo (references to other repos never match)."""
    n = issue_number
    body = pr.get("body") or ""
    pat = re.compile(
        rf"\b(?:refs?|fix(?:es|ed)?|close[sd]?|resolve[sd]?)\b[\s:*_`]*(?:([\w.-]+/[\w.-]+))?#{n}(?!\d)",
        re.IGNORECASE,
    )
    for m in pat.finditer(body):
        if _repo_slug_ok(m.group(1), repo):
            return True
    branch = pr.get("headRefName") or ""
    return bool(
        re.search(rf"(?<!\d)issue-{n}(?!\d)", branch)
        or re.fullmatch(rf"agent/{n}(?:[-/].*)?", branch)
    )


def issue_references_pr(issue_title: str, issue_body: str, pr_number: int, issue_number: int | None = None) -> bool:
    """The issue names the open PR: `PR #N` / `pull request #N`, or a bare `#N` (the caller
    only asks about numbers that resolve to open PRs)."""
    if issue_number is not None and pr_number == issue_number:
        return False
    text = f"{issue_title}\n{without_shared_preamble(issue_body)}"
    return bool(re.search(rf"(?<![\w/])#{pr_number}(?!\d)", text)
                or re.search(rf"\b(?:PR|pull request)\s*#{pr_number}(?!\d)", text, re.IGNORECASE))


def pr_is_held(pr: dict) -> bool:
    names = {(l.get("name") if isinstance(l, dict) else l) for l in (pr.get("labels") or [])}
    return bool(names & {STATE_WAITING, STATE_NEEDS_HUMAN})


def symbol_only_in_pr(workdir: str, default_branch: str, pr_head: str, symbol: str):
    """True if `symbol` is absent from the default branch but introduced on the PR head
    (`git log origin/<pr-head> -S <symbol>`): the triage agent's own BLOCKED_ON evidence. COULD_NOT_READ when a git
    read failed (`git grep` exits 1 for "no match"; above that is an error): never "absent" or "not introduced"."""
    on_default = _run(["git", "-C", workdir, "grep", "-q", "-F", "--", symbol, f"origin/{default_branch}"])
    if on_default.returncode == 0:
        return False
    if on_default.returncode != 1:
        return COULD_NOT_READ
    log_out = _run(["git", "-C", workdir, "log", f"origin/{pr_head}", "-S", symbol, "--oneline",
                    f"^origin/{default_branch}"])
    if log_out.returncode != 0:
        return COULD_NOT_READ
    return bool(log_out.stdout.strip())


def find_prs_introducing_symbols(workdir: str, default_branch: str, prs: list[dict], symbols: list[str]):
    """Open, unheld PRs whose head introduces any of the (missing) symbols. COULD_NOT_READ when a symbol's check
    failed and no PR was found (a PR that was found stays found: that answer is real)."""
    found, unread = [], False
    for pr in prs:
        if pr_is_held(pr) or not pr.get("headRefName"):
            continue
        for sym in symbols:
            answer = symbol_only_in_pr(workdir, default_branch, pr["headRefName"], sym)
            if answer is True:
                found.append(pr["number"])
                break
            unread = unread or answer is COULD_NOT_READ
    return COULD_NOT_READ if unread and not found else sorted(found)


def select_linkable_prs(prs: list[dict], issue_number: int, issue_title: str = "", issue_body: str = "",
                        repo: str | None = None) -> list[int]:
    """Strong signals only (PR references the issue, or the issue references the open PR).
    A shared file path alone never links. A held PR is skipped only when the issue is what
    would unblock it (the issue names it and it does not itself reference the issue:
    otherwise a deadlock); a held PR that references the issue is still linked."""
    out = []
    for pr in prs:
        if pr.get("number") == issue_number:
            continue
        refs_issue = pr_references_issue(pr, issue_number, repo)
        if pr_is_held(pr) and not refs_issue:
            continue
        if refs_issue or issue_references_pr(issue_title, issue_body, pr["number"], issue_number):
            out.append(pr["number"])
    return sorted(out)


def list_open_prs(repo_full_name: str):
    """Open PRs (number, body, head branch, labels, author): [] when there are none. COULD_NOT_READ when the listing
    could not be read (gh failed, no token, output that is not a list): never "no open PRs", which would let the issue
    be built, or an upgrade opened, beside the PR that already covers it."""
    def run():
        try:
            return _run(
                ["gh", "pr", "list", "--repo", repo_full_name, "--state", "open", "--limit", "100",
                 "--json", "number,body,headRefName,labels,author"],
                env=env_for(repo_full_name),
            )
        except RuntimeError as e:  # no token for the repo
            run.why = f"{type(e).__name__}: {e}"
            return None

    run.why = ""

    def answer(result: subprocess.CompletedProcess):
        if result.returncode != 0:
            return COULD_NOT_READ
        try:
            prs = json.loads(result.stdout)
        except json.JSONDecodeError:
            return COULD_NOT_READ
        return prs if isinstance(prs, list) else COULD_NOT_READ

    return reads.read("open_pr_dependency.list_open_prs", repo_full_name, run, answer, lambda: run.why)


def find_open_prs_for_issue(repo_full_name: str, issue_number: int, issue_title: str = "", issue_body: str = ""):
    """Open PR numbers that reference the issue, or that the issue references. COULD_NOT_READ when the open PRs could
    not be read: never "none"."""
    prs = list_open_prs(repo_full_name)
    if prs is COULD_NOT_READ:
        return COULD_NOT_READ
    return select_linkable_prs(prs, issue_number, issue_title, issue_body, repo_full_name)


_HTTP_404_RE = re.compile(r"\bHTTP 404\b")  # gh's status report; a bare "404" can be part of a quoted URL


def _pr_held_live(repo_full_name: str, pr_number: int):
    """Whether the PR carries a hold label. False for a target that is not a PR (a real HTTP 404 on the pull: an
    issue). COULD_NOT_READ when it could not be read: never "not held" (a held PR would be linked)."""
    def run():
        try:
            return _run(["gh", "api", f"repos/{repo_full_name}/pulls/{pr_number}"], env=env_for(repo_full_name))
        except RuntimeError as e:  # no token for the repo
            run.why = f"{type(e).__name__}: {e}"
            return None

    run.why = ""

    def answer(result: subprocess.CompletedProcess):
        if result.returncode != 0:
            return False if _HTTP_404_RE.search(result.stderr or "") else COULD_NOT_READ
        try:
            return pr_is_held(json.loads(result.stdout))
        except (json.JSONDecodeError, TypeError, AttributeError):
            return COULD_NOT_READ

    return reads.read("open_pr_dependency.pr_held_live", f"{repo_full_name}#{pr_number}", run, answer,
                      lambda: run.why)


def _defer_unread_hold(repo_full_name: str, issue_number: int, pr_number: int) -> None:
    from consumer import pool

    pool.defer(f"{repo_full_name}#{issue_number}: whether PR #{pr_number} is held could not be read",
               pool.RecordUnread)


def depend_on_open_pr(repo_full_name: str, issue_number: int, pr_number: int, reason: str = "",
                      references_issue: bool = False) -> bool:
    """Records a wait on the open PR (wait_on) and comments once. A held PR is refused unless
    it references the issue itself (then the issue is not what would unblock it). Whether it is held that could not
    be read defers the step (pool.RecordUnread)."""
    held = False if references_issue else _pr_held_live(repo_full_name, pr_number)
    if held is COULD_NOT_READ:  # not "not held": a held PR would be linked (a deadlock); redelivered
        _defer_unread_hold(repo_full_name, issue_number, pr_number)
    if held:
        log(f"open_pr_dependency: {repo_full_name}#{issue_number} not linking held PR #{pr_number} (deadlock risk)")
        return False
    from consumer import waiting
    from consumer.transition import Item

    # The item's own PR (it references the issue): when it merges, the post-merge step runs, never `ready`, which
    # would re-implement merged work.
    reason_for = waiting.POST_MERGE_REASON if references_issue else waiting.OPEN_PR_REASON
    if not waiting.wait_or_keep(Item(repo_full_name, issue_number), [pr_number], reason_for):
        log(f"open_pr_dependency: {repo_full_name}#{issue_number} wait on PR #{pr_number} not recorded")
        return False
    _run(
        ["gh", "issue", "comment", str(issue_number), "--repo", repo_full_name, "--body",
         f"The code or fix this issue concerns lives in open PR #{pr_number}"
         f"{f' ({reason})' if reason else ''}. The fleet records a wait on it; the issue is released "
         f"automatically once that PR merges or closes.\n\n(via {PRODUCT_NAME})"],
        env=env_for(repo_full_name),
    )
    return True


# (targets as `#N`, whether each wait was recorded) -> the outcome, once the caller has routed the issue.
OnWaitFailed = Callable[[list[str], list[bool]], str]


def _open_pr_outcome(nums: list[int], ok: list[bool], on_failed: OnWaitFailed) -> str:
    names = [f"#{n}" for n in nums]
    if all(ok):
        return f"BLOCKED_ON open PR(s) {', '.join(names)}: wait recorded"
    return on_failed(names, ok)


def route_to_open_pr(repo_full_name: str, issue_number: int, issue_title: str, issue_body: str,
                     exclude: list[int] | None = None, *, on_failed: OnWaitFailed) -> str | None:
    """If an open PR covers this issue, records a wait on each and returns an outcome
    string; None if there is no match (caller proceeds normally). A wait that could not be
    recorded is the caller's to route: the outcome is then `on_failed(targets, ok)`. When the open PRs could not be
    read the step is left for redelivery (pool.RecordUnread): never "no PR covers it"."""
    listing = list_open_prs(repo_full_name)  # read once: the same listing picks the PRs and says which reference the issue
    if listing is COULD_NOT_READ:
        from consumer import pool

        pool.defer(f"{repo_full_name}#{issue_number}: its open PRs could not be read", pool.RecordUnread)
    prs = [n for n in select_linkable_prs(listing, issue_number, issue_title, issue_body, repo_full_name)
           if n not in (exclude or [])]  # never wait on a PR an owner decision discarded
    if not prs:
        return None
    by_num = {p.get("number"): p for p in listing}
    ok = [depend_on_open_pr(repo_full_name, issue_number, n,
                            references_issue=pr_references_issue(by_num.get(n) or {}, issue_number, repo_full_name))
          for n in prs]
    return _open_pr_outcome(prs, ok, on_failed)


_BLOCKED_ON_LINE = re.compile(r"^###\s*Blocked on:[ \t]*#(\d+)\s*$", re.MULTILINE | re.IGNORECASE)


def parse_blocked_on(full_text: str) -> list[int]:
    """PR numbers from a triage BLOCKED_ON verdict's `### Blocked on: #N` lines."""
    return sorted({int(m) for m in _BLOCKED_ON_LINE.findall(full_text or "")})


_MISSING_SYMBOL_LINE = re.compile(r"^###\s*Missing symbol:[ \t]*`?([^`\s][^`\n]*?)`?\s*$", re.MULTILINE | re.IGNORECASE)


def parse_missing_symbols(full_text: str) -> list[str]:
    """Symbols/files the triage agent found missing on the default branch
    (`### Missing symbol: name` lines). Order preserved, de-duplicated."""
    out: list[str] = []
    for m in _MISSING_SYMBOL_LINE.findall(full_text or ""):
        if m not in out:
            out.append(m)
    return out


def route_missing_symbols(repo_full_name: str, issue_number: int, workdir: str, default_branch: str,
                          symbols: list[str], *, on_failed: OnWaitFailed) -> str | None:
    """If a missing symbol exists only in an open, unheld PR's diff (`git log origin/<head> -S`),
    records a wait on that PR. None when no PR introduces any of them. A wait that could not be
    recorded is the caller's to route: the outcome is then `on_failed(targets, ok)`. When the open PRs could not be
    read the step is left for redelivery (pool.RecordUnread): never "no PR introduces them"."""
    if not symbols:
        return None
    listing = list_open_prs(repo_full_name)
    if listing is COULD_NOT_READ:
        from consumer import pool

        pool.defer(f"{repo_full_name}#{issue_number}: its open PRs could not be read", pool.RecordUnread)
    prs = [p for p in listing if p.get("number") != issue_number]
    for p in prs:  # best effort: make sure the PR heads are present locally
        if p.get("headRefName"):
            _run(["git", "-C", str(workdir), "fetch", "origin", p["headRefName"]], env=env_for(repo_full_name))
    nums = find_prs_introducing_symbols(str(workdir), default_branch, prs, symbols)
    if nums is COULD_NOT_READ:  # not "no PR introduces them": the issue would go on to be built beside the PR
        from consumer import pool

        pool.defer(f"{repo_full_name}#{issue_number}: whether an open PR introduces the missing symbols could not "
                   "be read", pool.RecordUnread)
    if not nums:
        return None
    ok = [depend_on_open_pr(repo_full_name, issue_number, n, "introduces the missing symbol") for n in nums]
    return _open_pr_outcome(nums, ok, on_failed)


_BLOCKED_TARGET_LINE = re.compile(
    r"^###\s*Blocked on:[ \t]*`?(?:([\w.-]+/[\w.-]+))?#(\d+)`?\s*$", re.MULTILINE | re.IGNORECASE)
_UNRESOLVED_LINE = re.compile(r"^###\s*Unresolved prerequisite:[ \t]*(.+?)\s*$", re.MULTILINE | re.IGNORECASE)


def parse_blocked_targets(full_text: str, carrying_repo: str) -> list[str]:
    """Targets (PR, issue, or the issue that produces a release/deploy) from a BLOCKED_ON
    verdict's `### Blocked on: #N` / `### Blocked on: owner/repo#N` lines, as `#N` for the
    carrying repo and `owner/repo#N` otherwise. Order preserved, de-duplicated."""
    out: list[str] = []
    for slug, num in _BLOCKED_TARGET_LINE.findall(full_text or ""):
        t = f"#{int(num)}" if not slug or slug.lower() == (carrying_repo or "").lower() else f"{slug}#{int(num)}"
        if t not in out:
            out.append(t)
    return out


def parse_unresolved_prerequisites(full_text: str) -> list[str]:
    """What triage said it could not resolve to a concrete issue
    (`### Unresolved prerequisite: <text>` lines)."""
    return [m for m in _UNRESOLVED_LINE.findall(full_text or "") if m.strip()]


def depend_on_target(repo_full_name: str, issue_number: int, target: str, reason: str = "",
                     until_closed: bool = False) -> bool:
    """Records a wait on a prerequisite issue/release-producing issue (wait_on, which also
    clears needs-human). Posts an informational note, never a question. `target` is `#N` or
    `owner/repo#N`. `until_closed`: the caller read the target as open (waiting.wait_on()). Whether a `#N`
    target is a held PR that could not be read defers the step (pool.RecordUnread)."""
    held = target.startswith("#") and _pr_held_live(repo_full_name, int(target[1:]))
    if held is COULD_NOT_READ:  # not "not held": the wait would be recorded on a guess; redelivered
        _defer_unread_hold(repo_full_name, issue_number, int(target[1:]))
    if held:
        # No `depends-on:` label and no lease link (the deadlock guard): the wait is the
        # event-driven `item(...)` condition, met when the PR closes or merges, so the issue is
        # re-triaged then. waiting.wait_on rejects a genuine cycle and escalates a refusal.
        log(f"open_pr_dependency: {repo_full_name}#{issue_number} held PR {target}: waiting on its close/merge, not linking it")
    from consumer import waiting
    from consumer.transition import Item

    if not waiting.wait_or_keep(Item(repo_full_name, issue_number), [target],
                                "Waiting on a held PR to close or merge" if held else "Waiting on a prerequisite",
                                until_closed=until_closed):
        log(f"open_pr_dependency: {repo_full_name}#{issue_number} wait on {target} not recorded")
        return False
    _run(
        ["gh", "issue", "comment", str(issue_number), "--repo", repo_full_name, "--body",
         f"This issue waits on {target}{f' ({reason})' if reason else ''}. The fleet records the wait; it is "
         f"released automatically once that clears.\n\n(via {PRODUCT_NAME})"],
        env=env_for(repo_full_name),
    )
    return True


_RELEASE_TAG = re.compile(r"(?<![\w.])([A-Za-z][\w-]*-v\d+(?:\.\d+)+[\w.-]*|v\d+\.\d+(?:\.\d+)+)(?![\w])")
_ISSUE_REF = re.compile(r"(?<![\w/#])(?:([\w.-]+/[\w.-]+))?#(\d+)(?!\d)")
_RELEASE_WORDS = re.compile(r"release|publish|deploy|\btag\b|pypi|version|ship|rollout", re.IGNORECASE)


def _view_issue(slug: str, number: int):
    """The issue's number, title and state; None when it does not exist (gh's "Could not resolve to an Issue").
    COULD_NOT_READ when it could not be read: never "no such issue"."""
    def run():
        args = ["issue", "view", str(number), "--repo", slug, "--json", "number,title,state,labels"]
        try:
            return _run(["gh", *args], env=gh_env(slug, args, env_for))
        except RuntimeError as e:  # no token for the repo
            run.why = f"{type(e).__name__}: {e}"
            return None

    run.why = ""

    def answer(result: subprocess.CompletedProcess):
        if result.returncode != 0:
            return None if "Could not resolve to an" in (result.stderr or "") else COULD_NOT_READ
        try:
            data = json.loads(result.stdout)
        except json.JSONDecodeError:
            return COULD_NOT_READ
        return data if isinstance(data, dict) else COULD_NOT_READ

    return reads.read("open_pr_dependency.view_issue", f"{slug}#{number}", run, answer, lambda: run.why)


def resolve_release_prerequisites(repo_full_name: str, issue_number: int, context_text: str,
                                  unresolved: list[str]):
    """Deterministically resolves a release/deploy prerequisite triage could not name to the
    OPEN issue that produces it, so it becomes a recorded wait instead of an ask
    (e.g. `sdk-v1.8.0` on PyPI -> the SDK auto-release issue).
    Two evidence sources, both read-only:
      1. an open issue in the carrying repo, filed by the fleet or an owner, that mentions the release tag;
      2. an open issue the issue text / owner comments already reference that either shares a
         line with the tag or whose title is about releasing/publishing/deploying.
    An issue without the intake label is not one (in an enabled repo): the fleet would never work it.
    Returns `#N` / `owner/repo#N` targets (the issue itself excluded); [] if nothing resolves. COULD_NOT_READ when
    nothing resolved and a read, of labels too, failed: never "unresolved" (the caller would ask the owner about
    it)."""
    tags = []
    for u in unresolved:
        for t in _RELEASE_TAG.findall(u):
            if t not in tags:
                tags.append(t)
    out: list[str] = []

    def add(slug: str, number: int, labels) -> None:
        nonlocal unread
        if slug.lower() == repo_full_name.lower() and number == issue_number:
            return
        allowed = intake.may_reuse(slug, number, labels)
        if allowed is COULD_NOT_READ:
            unread = True
        if allowed is not True:
            return
        t = f"#{number}" if slug.lower() == repo_full_name.lower() else f"{slug}#{number}"
        if t not in out:
            out.append(t)

    unread = False  # a read failed: "nothing resolves" is then not known
    for tag in tags:
        r = _run(["gh", "issue", "list", "--repo", repo_full_name, "--state", "open", "--search", tag,
                  "--limit", "10", "--json", "number,title,body,author,labels"], env=env_for(repo_full_name))
        if r.returncode != 0:
            log(f"could not read: reader=open_pr_dependency.release_search item={repo_full_name} tag={tag}")
            unread = True
            continue
        try:
            found = json.loads(r.stdout)
        except json.JSONDecodeError:
            log(f"could not read: reader=open_pr_dependency.release_search item={repo_full_name} tag={tag}")
            unread = True
            continue
        for it in trusted_issues(found if isinstance(found, list) else [], owners=True):
            if tag.lower() in f"{it.get('title', '')}\n{without_shared_preamble(it.get('body', ''))}".lower():
                add(repo_full_name, int(it["number"]), it.get("labels"))
    if out:
        return out

    context_text = without_shared_preamble(context_text or "")
    tag_lines = {ln for ln in context_text.splitlines() if any(t in ln for t in tags)}
    seen: set[tuple[str, int]] = set()
    for line in context_text.splitlines():
        for slug, num in _ISSUE_REF.findall(line):
            key = ((slug or repo_full_name).lower(), int(num))
            if key in seen:
                continue
            seen.add(key)
            info = _view_issue(slug or repo_full_name, int(num))
            if info is COULD_NOT_READ:
                unread = True
                continue
            if not info or str(info.get("state", "")).upper() != "OPEN":
                continue
            if line in tag_lines or _RELEASE_WORDS.search(info.get("title") or ""):
                add(slug or repo_full_name, int(num), info.get("labels"))
    return out or (COULD_NOT_READ if unread else out)
