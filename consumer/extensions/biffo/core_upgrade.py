"""A core-staleness issue is resolved by running `biffo core upgrade` deterministically, not by an agent; the
rebaser runs only when the CLI leaves conflict markers. implement_issue calls run_upgrade() on attempt 1."""
from __future__ import annotations
from consumer.branding import PRODUCT_NAME

import json
import re
import subprocess
from pathlib import Path

from consumer import intake, just_filed, no_verdict, reads, rebase
from consumer.credentials import env_for
from consumer import missing_tool
from consumer.dispatch import GIT_STEP_FAILED, cleanup, commit_failure_detail, install_dependencies, run_bounded
from consumer.open_pr_dependency import depend_on_open_pr, list_open_prs
from consumer.reads import COULD_NOT_READ
from consumer.owner_comments import trusted_issues
from consumer.extensions.biffo.template_routing import TEMPLATE_REPO
from consumer.tmp_hygiene import agent_tmp_env, is_npx_rename_fault, make_fleet_dir


def is_staleness_issue(repo: str, title: str) -> bool:
    return title == f"core staleness: {repo.split('/')[-1]} is behind biffo-template"


# The template's workflow names the release it wants this way; the fleet's own STALENESS_BODY names none.
_NEWEST_TAG_RE = re.compile(r"Newest tag:\s*`core-v\d+\.\d+\.\d+`")
_NAMED_RELEASE_RE = re.compile(r"\bcore-v(\d+)\.(\d+)\.(\d+)\b")


def staleness_met(repo: str, title: str, body: str) -> str | None:
    """What was read, when `repo`'s core-staleness issue is done: biffo.core.json on the default branch is at least the
    newest release the issue names. None when it is not, names no `Newest tag:`, or the version cannot be read."""
    # Lazy: core_wait imports the wait engine.
    from consumer.extensions.biffo import core_wait

    if not is_staleness_issue(repo, title) or not _NEWEST_TAG_RE.search(body or ""):
        return None
    wanted = max(tuple(int(x) for x in m) for m in _NAMED_RELEASE_RE.findall(body))
    version = core_wait._core_version(repo)
    if not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+", version):
        return None
    if tuple(int(x) for x in version.split(".")) < wanted:
        return None
    return (f"`{core_wait.BIFFO_CORE_FILE}` on the default branch of {repo} is at version `{version}`; the newest "
            f"release this issue names is `core-v{'.'.join(map(str, wanted))}`.")


def open_staleness_issue(repo: str):
    """The number of the repo's open core-staleness issue, None when it has none; COULD_NOT_READ when the lookup
    failed (gh failing, no token for the owner, output that is not a list): never "none", which files a second
    staleness issue, or "no upgrade open", beside the one that may exist. Callers file and escalate nothing on it."""
    def run():
        try:
            env = env_for(repo)
        except RuntimeError:  # no token for the owner
            return None
        return run_bounded(["gh", "issue", "list", "--repo", repo, "--state", "open", "--limit", "100", "--search",
                            "core staleness in:title", "--json", "number,title,author,labels"], env=env)

    def answer(r: subprocess.CompletedProcess):
        if r.returncode != 0:
            return COULD_NOT_READ
        try:
            listed = json.loads(r.stdout or "[]")
        except json.JSONDecodeError:
            return COULD_NOT_READ
        return listed if isinstance(listed, list) else COULD_NOT_READ

    listed = reads.read("core_upgrade.open_staleness_issue", repo, run, answer, lambda: "no credentials for the owner")
    if listed is COULD_NOT_READ:
        return COULD_NOT_READ
    # The template's staleness workflow files as the fleet's App; a stranger's issue with the title never counts.
    rows = trusted_issues(listed, owners=True)
    found = min((int(i["number"]) for i in rows if is_staleness_issue(repo, i.get("title") or "")
                 and intake.may_work_issue(repo, int(i["number"]), i.get("labels") or []) is True), default=None)
    return found if found is not None else _filed_but_unlisted(repo)


def staleness_key(repo: str) -> str:
    return f"core-staleness:{repo}"


def _filed_but_unlisted(repo: str):
    """The staleness issue the fleet filed that the listing does not show yet: its number, None, or COULD_NOT_READ."""
    issue = just_filed.still_open(repo, staleness_key(repo))
    if issue is None or issue is COULD_NOT_READ:
        return issue
    if not is_staleness_issue(repo, issue.get("title") or ""):
        return None
    return issue["number"] if intake.may_work_issue(repo, issue["number"], issue.get("labels") or []) is True else None


UPGRADE_BRANCH_PREFIX = "biffo/core-upgrade-"
CORE_FIX_REASON = "Waiting on a core release containing a template fix"  # a staleness issue's wait; waiting.py releases it to ready
_TO_RELEASE = re.compile(r"-to-v?(\d+(?:\.\d+)*)$")


def is_upgrade_branch(head_ref: str | None) -> bool:
    return (head_ref or "").startswith(UPGRADE_BRANCH_PREFIX)


def _version_key(version: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", version))


def pr_target_release(head_ref: str) -> str | None:
    """The core version an upgrade PR targets, from its branch `biffo/core-upgrade-<from>-to-<to>`."""
    m = _TO_RELEASE.search(head_ref or "")
    return m.group(1) if m else None


def latest_core_release() -> str | None:
    """The newest published `core-v*` version of biffo-template; None when it cannot be read."""
    r = run_bounded(["gh", "api", "--paginate", f"repos/{TEMPLATE_REPO}/git/matching-refs/tags/core-v", "--jq", ".[].ref"],
                    env=env_for(TEMPLATE_REPO))
    if r.returncode != 0:
        return None
    versions = [ref.rsplit("/core-v", 1)[-1] for ref in (r.stdout or "").split() if "/core-v" in ref]
    versions = [v for v in versions if re.fullmatch(r"\d+(\.\d+)*", v)]
    return max(versions, key=_version_key) if versions else None


def _not_on_track(repo: str, pr: dict) -> str | None:
    """Why the builder cannot move the upgrade PR: it is `needs-human`, or it waits on a template change. A failed
    check alone is never a reason: the builder gets to fix it. None otherwise."""
    from consumer import waiting
    from consumer.extensions.biffo import core_wait
    from consumer.issue_state import STATE_NEEDS_HUMAN, STATE_WAITING
    from consumer.transition import Item

    number = int(pr["number"])
    labels = {(l.get("name") if isinstance(l, dict) else str(l)) for l in pr.get("labels") or []}
    if STATE_NEEDS_HUMAN in labels:
        return "it is `needs-human`"
    if STATE_WAITING in labels:
        _, rec = waiting.find_record(Item(repo, number, "pr"))
        if any(core_wait._is_template(t[0]) for t in (waiting.as_unknown(rec) or {}).get("targets", [])):
            return "it waits on a template change"
    return None


def supersede_stuck_upgrade(repo: str, only: set[int] | None = None) -> int | None:
    """Closes the repo's open core-upgrade PR when it targets a release older than the newest `core-v*` and is not on
    track to merge, saying which release supersedes it. Returns the closed PR number, else None. The caller (or the
    next staleness-issue run) opens the upgrade to the latest release; the repo's staleness issue is made sure of
    here. `only` restricts it to those PR numbers. Never raises."""
    try:
        listing = list_open_prs(repo)
        if listing is COULD_NOT_READ:  # not "none open": nothing is superseded or opened over a listing not read
            print(f"core_upgrade: could not read the open PRs of {repo}: no upgrade PR superseded", flush=True)
            return None
        prs = [p for p in listing if is_upgrade_branch(p.get("headRefName"))
               and (only is None or int(p["number"]) in only)
               # a person's PR, or one whose author and labels could not be read, is never closed
               and intake.may_work_pr(repo, int(p["number"]), p.get("author"), p.get("labels") or []) is True]
        if not prs:
            return None
        latest = latest_core_release()
        if latest is None:
            return None
        for pr in prs:
            target = pr_target_release(pr.get("headRefName") or "")
            if target is None or _version_key(target) >= _version_key(latest):
                continue
            why = _not_on_track(repo, pr)
            if why is None:
                continue
            number = int(pr["number"])
            closed = run_bounded(["gh", "pr", "close", str(number), "--repo", repo, "--delete-branch", "--comment",
                                  f"Closed as superseded by core-v{latest}: this upgrade targets core-v{target} and "
                                  f"will not merge by itself ({why}). The fleet runs the core upgrade again to the "
                                  f"latest release, which opens a new PR.\n\n(via {PRODUCT_NAME})"], env=env_for(repo))
            if closed.returncode != 0:
                continue
            print(f"core_upgrade: {repo}#{number} superseded by core-v{latest} ({why})", flush=True)
            _ensure_staleness_issue(repo)
            return number
    except Exception as e:  # noqa: BLE001 -- a re-check must never fail over this
        print(f"core_upgrade: supersede check of {repo} failed: {e!r}", flush=True)
    return None


def _ensure_staleness_issue(repo: str) -> None:
    from consumer import waiting
    from consumer.extensions.biffo import core_wait
    from consumer.transition import Item

    stale = open_staleness_issue(repo)
    if stale is COULD_NOT_READ:  # not "there is none": no second one is filed over one that may exist
        print(f"core_upgrade: could not read the open staleness issues of {repo}: none filed after superseding its "
              "upgrade PR (the next staleness run files it)", flush=True)
    elif stale is None:
        stale = core_wait._file_staleness_issue(repo)
        print(f"core_upgrade: {repo} core-staleness issue after superseding its upgrade PR: {stale}", flush=True)
    else:
        waiting.recheck(Item(repo, stale))  # releases it if it waited on the PR just closed


def wait_on_open_upgrade_pr(repo: str, number: int) -> str | None:
    """An outcome string when the repo's open upgrade PR is waited on, else None (the run opens the upgrade). When the
    open PRs could not be read no upgrade is opened over one that may exist: the step is left for redelivery
    (pool.RecordUnread; implement_issue puts the claim back)."""
    listing = list_open_prs(repo)
    if listing is COULD_NOT_READ:
        print(f"core_upgrade: could not read the open PRs of {repo}: no upgrade PR opened", flush=True)
        from consumer import pool

        pool.defer(f"{repo}#{number}: its open PRs could not be read, so no upgrade PR is opened", pool.RecordUnread)
    pr = next((p["number"] for p in listing if is_upgrade_branch(p.get("headRefName"))), None)
    if pr is not None and supersede_stuck_upgrade(repo, {int(pr)}) == int(pr):
        return None  # closed as superseded: this run upgrades to the latest release and opens the new PR
    if pr is not None and depend_on_open_pr(repo, number, pr, "an upgrade PR is already open", references_issue=True):
        return f"BLOCKED_ON open core-upgrade PR #{pr}: wait recorded"
    return None


def wait_staleness_on_template_fix(repo: str, template_issue: int) -> int | None:
    """The repo's staleness issue (opened if there is none) waits for a core release containing the fix routed as
    biffo-template#template_issue. Returns its number, None when it could not be made to wait, COULD_NOT_READ when
    the repo's open staleness issues could not be read (none is filed; the caller defers)."""
    from consumer import waiting
    from consumer.extensions.biffo import core_wait
    from consumer.transition import Item

    stale = open_staleness_issue(repo)
    if stale is COULD_NOT_READ:
        return COULD_NOT_READ
    if stale is None:
        stale = core_wait._file_staleness_issue(repo)
    if stale is COULD_NOT_READ:
        return COULD_NOT_READ
    if stale is None:
        return None
    ok = waiting.wait_or_keep(Item(repo, stale), [f"{TEMPLATE_REPO}#{template_issue}"], CORE_FIX_REASON)
    return stale if ok else None


_CLI_PACKAGE = "@biffo/cli"
NPM_WAIT_REASON = "Waiting on the @biffo/cli version to be published to npm"
_NOTARGET = re.compile(r"No matching version found for @biffo/cli@(\d+(?:\.\d+)*)")


def unpublished_cli_version(output: str) -> str | None:
    """X when a failed `biffo core upgrade` reports npm ETARGET/notarget for @biffo/cli@X (the tag exists, the
    package is not on npm yet); None for any other failure."""
    if "ETARGET" not in output and "notarget" not in output:
        return None
    m = _NOTARGET.search(output)
    return m.group(1) if m else None


def wait_on_cli_publish(repo: str, number: int, version: str) -> bool:
    """The issue waits, through the check pass, until @biffo/cli@version is on npm; the upgrade then runs again."""
    from consumer import waiting
    from consumer.transition import Item

    return waiting.wait_or_keep(Item(repo, number), [], NPM_WAIT_REASON,
                                checks=[("npm_published", (_CLI_PACKAGE, version))])


def wait_if_unpublished(repo: str, number: int, output: str) -> str | None:
    """A fleet step (a commit hook, a push) that failed with npm ETARGET/notarget for @biffo/cli@X waits on
    check(npm_published, @biffo/cli, X). Returns the BLOCKED_ON outcome, None when the output is another failure."""
    version = unpublished_cli_version(output)
    if version and wait_on_cli_publish(repo, number, version):
        return f"BLOCKED_ON @biffo/cli@{version} being published to npm: wait recorded"
    return None


_CONFLICT_LINE = re.compile(r"^\s*conflict\s+(\S+)\s*$", re.MULTILINE)


def _discard_upgrade(git, default_branch: str) -> None:
    """Drops what a cut-off upgrade left in the checkout, so the retry never takes its half-made branch for its own."""
    git("reset", "--hard")
    git("clean", "-fd")
    git("checkout", "--detach", f"origin/{default_branch}")
    for branch in git("for-each-ref", "--format=%(refname:short)", f"refs/heads/{UPGRADE_BRANCH_PREFIX}*").stdout.split():
        git("branch", "-D", branch)


def run_upgrade(workdir: Path, repo: str, default_branch: str, to: str = "latest", owner_text: str = "",
                result: dict | None = None, timeout: int | None = None) -> tuple[str | None, str, str]:
    """(token, text, branch): DONE + the mechanical commit message, ALREADY_DONE, or None + the final output. A run
    killed before its end, or whose rebaser gave no verdict, names why in result["cause"] (one of no_verdict.CAUSES)
    and leaves the checkout ready to be upgraded again: the caller routes it (no_verdict.settle()). `timeout` is the
    rebaser's wall-clock cap (None: the repo's own)."""
    result = {} if result is None else result

    def git(*args: str) -> subprocess.CompletedProcess:
        return run_bounded(["git", *args], cwd=workdir, env=env_for(repo))

    template = make_fleet_dir("core-template-")
    try:
        clone = run_bounded(["gh", "repo", "clone", TEMPLATE_REPO, str(template), "--", "--filter=blob:none"], env=env_for(TEMPLATE_REPO))
        if clone.returncode != 0:
            return None, f"cloning {TEMPLATE_REPO} failed: {clone.stderr}", ""
        try:
            with agent_tmp_env(env_for(repo)) as cli_env:  # its own npx directory: never shared with another run
                command = ["npx", "--yes", f"@biffo/cli@{to}", "core", "upgrade", "--template-repo", str(template),
                           "--apply", "--allow-conflicts", "--no-push", "--base", default_branch]
                for attempt in (1, 2):
                    try:
                        cli = run_bounded(command, cwd=workdir, env=cli_env, timeout=900)
                    except FileNotFoundError as e:
                        if not missing_tool.is_missing(e, command):
                            raise
                        missing_tool.stop(command, repo, None)  # the item is the one this run is working on
                    # ENOTEMPTY/EEXIST renaming inside _npx is an infrastructure fault: retried once, never a decision.
                    if cli.returncode == 0 or attempt == 2 or not is_npx_rename_fault(f"{cli.stdout}\n{cli.stderr}"):
                        break
        except subprocess.TimeoutExpired as e:
            result["cause"] = no_verdict.cause_of_kill(e)
            _discard_upgrade(git, default_branch)
            return None, "`biffo core upgrade` timed out after 900s", ""
        # The CLI switches HEAD back to the caller's branch when the tree is clean: find the branch by ref.
        refs = git("for-each-ref", "--format=%(refname:short)", "refs/heads/biffo/core-upgrade-*")
        if refs.returncode != 0:  # not "no upgrade branch" (ALREADY_DONE): the checkout could not be read
            return None, f"{GIT_STEP_FAILED} reading the upgrade branch failed (git for-each-ref exited {refs.returncode}): " \
                         f"{(refs.stderr or '').strip()}", ""
        found = refs.stdout.split()
        branch = found[0] if found else ""
        reported = _CONFLICT_LINE.findall(cli.stdout) if cli.returncode != 0 else []
        if cli.returncode != 0 and not (reported and branch):
            return None, f"`biffo core upgrade` exited {cli.returncode}:\n{cli.stdout}\n{cli.stderr}", ""
        if not branch:
            return "ALREADY_DONE", cli.stdout, ""
        if git("checkout", branch).returncode != 0:
            return None, f"{GIT_STEP_FAILED} checking out {branch} failed", branch
        message = git("log", "-1", "--format=%B").stdout.strip()
        if reported:
            files = reported
        else:
            tree = git("diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD")
            if tree.returncode != 0:  # not "no files to check for conflict markers"
                return None, f"{GIT_STEP_FAILED} reading the upgrade commit's files failed (git diff-tree exited {tree.returncode}): " \
                             f"{(tree.stderr or '').strip()}", branch
            files = tree.stdout.splitlines()
        if marked := rebase.find_remaining_conflict_markers(workdir, files):
            install_status = install_dependencies(workdir, env_for(repo), repo_full_name=repo)
            rebased: dict = {}
            token, text = rebase.run_rebase(
                workdir, rebase.build_rebase_brief("Core upgrade", marked, workdir, install_status, owner_comments_text=owner_text),
                repo, timeout=timeout, result=rebased)
            if token is None:
                result["cause"] = rebased.get("cause") or no_verdict.NO_VERDICT_LINE
                _discard_upgrade(git, default_branch)
                return None, f"the rebaser ended without a verdict:\n{text}", ""
            if still := rebase.find_remaining_conflict_markers(workdir, marked):
                return None, f"conflict markers remain in {', '.join(still)} (rebaser: {token}):\n{text}", branch
            # COULD_NOT_RESOLVE with no marker left: the textual conflict is resolved but the tree is broken (a failing
            # test). Commit it so the PR opens and the builder fixes it, as rebase.resolve_conflict does for PRs.
            if token not in ("RESOLVED", "COULD_NOT_RESOLVE"):
                return None, f"rebaser verdict {token}; no conflict markers remain in {', '.join(marked)}:\n{text}", branch
            if (commit := git("commit", "-a", "-m", "chore(core): resolve core upgrade conflicts")).returncode != 0:
                return None, f"committing the resolution failed: {commit_failure_detail(commit)}", branch
            message += f"\n\n{text}"
        return "DONE", message, branch
    finally:
        cleanup(template)
