"""Given an issue labeled `ready`, dispatch an implementer to write a real implementation
of what it asks for, then commit, push, and open a PR -- but only if, and only after, the
implementer itself reports a genuine, self-verified DONE. The implementer never commits,
pushes, or opens a PR on its own: same "the agent's only job is to reach a conclusion; a
separate deterministic step acts on it" discipline as every other agent in this pipeline.

The opened PR states `Refs #<issue_number>` in its body -- the existing convention
consumer/issue_ref.py already parses, so the entire downstream pipeline (prosecute -> decide
-> auto-fix/auto-rebase -> closure-check) picks it up with zero changes.
"""
from __future__ import annotations
from consumer import run_item
from consumer.branding import PRODUCT_NAME

import re
import sys
import json
import subprocess
import tempfile
from pathlib import Path

from consumer import could_not_run, fleet_events, no_verdict
from consumer import pool
from consumer.reads import COULD_NOT_READ
from consumer import config
from consumer.environment_brief import with_safety_rule
from consumer.closure import check_issue_closure
from consumer.credentials import harden_agent_env, env_for
from consumer.tmp_hygiene import agent_tmp_env, is_npx_rename_fault, make_fleet_dir
from consumer.out_of_scope import BLOCKED_BY_BRIEF, ELSEWHERE_BRIEF, OOS_BRIEF
from consumer.ci_evidence import default_branch_ci_evidence
from consumer.dispatch import untrack_dispatch_status, AGENT_TIMEOUT_SECONDS, agent_timeout_for, ORCHESTRATOR_HOME, run_bounded, killed, kill_reason, agent_output_path, cleanup, install_dependencies, commit_failure_detail, process_failure_detail, push_failure_detail, read_result_text, write_dispatch_status, step_failed, GIT_STEP_FAILED, PUSH_SETUP_FAILED
from consumer.closure_gaps import fetch_gaps_section, fetch_requeued_gaps
from consumer import fences, pr_conventions, precondition, refused_work, split_work
from consumer.routes import apply_route
from consumer.open_pr_dependency import route_to_open_pr
from consumer import extensions
from consumer.referenced_specs import fetch_referenced_specs_section
from consumer.extensions import push_env, route_owned_paths
from consumer.approval_trailers import collect_trailers, format_trailers
from consumer.owner_comments import owner_input
from consumer.transition import Item

# One real attempt plus one self-correction retry -- never more. A human is the expensive
# resource here, not a second agent dispatch, so a single failure (an implementer's own
# local-gate rejection, an ambiguous first pass) gets one chance to see what went wrong and
# fix it before this routes to needs-human. Deliberately NOT a while-True/backoff loop --
# a second failure is exactly as informative as a first, and repeating it just burns time
# a human would spend anyway.
MAX_ATTEMPTS = 2

# Repos whose pre-push hook runs a full verify suite (e.g. `turbo run test` across a
# monorepo) legitimately take minutes; every other repo's push is bounded by the agent timeout.
HEAVY_HOOK_REPOS = frozenset(config.get().heavy_hook_repos)  # [agents] heavy_hook_repos
HEAVY_HOOK_PUSH_TIMEOUT_SECONDS = 900
PUSH_FAILED_PREFIX = "git push failed:"
PUSH_TIMEOUT_PREFIX = "git push timed out"
# A child killed by a signal (returncode < 0, e.g. the poller's service stopped) is an interruption
# of the fleet, not a verdict on the work: the item is re-queued with a comment, never parked.
INTERRUPTED_PREFIX = "interrupted by a signal"
INTERRUPTED_AGENT = f"(the implementer was {INTERRUPTED_PREFIX} before finishing)"


def push_timeout_for(repo_full_name: str) -> int:
    return HEAVY_HOOK_PUSH_TIMEOUT_SECONDS if repo_full_name in HEAVY_HOOK_REPOS else AGENT_TIMEOUT_SECONDS


def log(msg: str) -> None:
    print(msg, flush=True)


def _run(args: list[str], cwd: Path | None = None, env: dict | None = None, timeout: int | None = None) -> subprocess.CompletedProcess:
    return run_bounded(args, cwd=cwd, env=env, timeout=timeout)


def checkout_new_branch(repo_full_name: str, issue_number: int, default_branch: str, resume: bool = True) -> tuple[Path, str]:
    """Clones repo_full_name, checks out its current default branch, and creates a new
    branch off it for this issue's implementation. Returns (workdir, branch_name).

    On any failure during checkout itself, cleans up its own partially-created tempdir
    before re-raising -- see dispatch.checkout_pr's docstring for why (many abandoned
    tempdirs accumulated, same gap present identically in every checkout_* function here).

    resume=False (a core-upgrade item) never restores refused work and discards its bundle: the upgrade commit is
    mechanical and regenerated from the default branch, and a restored one would get a second stacked on it.
    """
    branch = f"fleet/issue-{issue_number}"
    env = env_for(repo_full_name)
    workdir = make_fleet_dir("implementer-")
    try:
        clone = _run(["gh", "repo", "clone", repo_full_name, str(workdir)], env=env)
        if clone.returncode != 0:
            raise RuntimeError(f"checkout_new_branch: clone failed: {clone.stderr}")
        fetch = _run(["git", "fetch", "origin", default_branch], cwd=workdir, env=env)
        if fetch.returncode != 0:
            raise RuntimeError(f"checkout_new_branch: fetch of {default_branch} failed: {fetch.stderr}")
        checkout = _run(["git", "checkout", "-B", branch, f"origin/{default_branch}"], cwd=workdir, env=env)
        if checkout.returncode != 0:
            raise RuntimeError(f"checkout_new_branch: checkout of {branch} failed: {checkout.stderr}")
        # A refused push, or a run without a verdict, left its work in a bundle: this attempt starts from it.
        if not resume:
            refused_work.delete(repo_full_name, issue_number)
        elif refused_work.restore(workdir, repo_full_name, issue_number, branch, env):
            log(f"implement: {repo_full_name}#{issue_number} resumes the work saved from an earlier attempt")
        return workdir, branch
    except Exception:
        cleanup(workdir)
        raise


# Narrowed like the builder's : the full verify suite (a pg lane can run up
# to 960s) does not fit the agent timeout, so the implementer proves its own tests first and
# leaves the full suite to the pre-push gate and CI.
GATE_BRIEF = (
    "\n\nBefore you report DONE or DONE_PENDING_POST_MERGE, run first the tests you wrote or "
    "touched (the exact test file(s) or ids) and fix everything they report. Do NOT run the "
    "repo's full verify/test suite (`scripts/verify.sh`, `scripts/biffo.sh verify`) or the "
    "whole pg-test lane -- the pre-push gate and CI run the full suite after you finish, and "
    "your time limit is too short for it."
    " Narrowing the gate never skips the fast static checks: before you report done, run them on the files you touched -- for Python `ruff check --fix` and `ruff format`, plus the type check where the repo's gate has one (lint, format and types). The pre-commit and pre-push hooks enforce them and would only reject your commit after you finish. Only the slow suites are left to CI. State in your final message what you ran and what it reported."
)


@with_safety_rule
def build_implement_brief(issue_title: str, issue_body: str, workdir: Path, install_status: str = "", owner_comments_text: str = "",
                          ci_evidence: str = "", gap_routing: str = "") -> str:
    """States the issue's full stated need (title + body, not trimmed) and the absolute
    path to the checked-out subject repo -- no prior PR, no prosecutor findings to react
    to, unlike build_fix_brief() in build.py. The issue's own text is the entire spec.

    owner_comments_text (see consumer/owner_comments.py) carries any comments a human repo
    owner/maintainer actually posted on the issue -- never the fleet's own comments -- as a
    separate, clearly labelled section: a real correction posted as a comment (confirming a
    release, naming a corrected fix sequence) must not be invisible to the implementer just
    because it landed after the body was written. Empty string (the default) omits the
    section entirely, exactly as before this existed.

    ci_evidence is the default branch's CI results (ci_evidence.default_branch_ci_evidence), so a premise such as
    "this check fails on every PR" is checked against them.

    gap_routing is ELSEWHERE_BRIEF when the closer re-queued the issue with gaps: how to name another repo that owns
    one (implement_issue() files it there).
    """
    status_line = f"\n\nDependency install status: {install_status}" if install_status else ""
    return (
        f"The repository to implement in is checked out at: {workdir}\n\n"
        f"Implement what this issue asks for:\n\n"
        f"Title: {issue_title}\n\n"
        f"Body:\n{issue_body}"
        f"{owner_comments_text}{ci_evidence}\n\n"
        "Implement everything this issue asks for, nothing more. Do not commit or push "
        "(a separate step does that)."
        f"{GATE_BRIEF}"
        f"{OOS_BRIEF}{BLOCKED_BY_BRIEF}{gap_routing}"
        f"{status_line}"
    )


@with_safety_rule
def build_retry_brief(issue_title: str, issue_body: str, workdir: Path, failure_detail: str, install_status: str = "", owner_comments_text: str = "",
                      ci_evidence: str = "", gap_routing: str = "") -> str:
    """Same spec as build_implement_brief(), plus the previous attempt's own failure --
    verbatim, not re-summarised, same "the fix brief IS the finding, not a paraphrase of
    it" discipline as build.build_fix_brief(). The workdir already carries whatever the
    first attempt committed (see commit_push_and_open_pr -- a failed push still leaves a
    real local commit behind), so this is a genuine second pass on top of real prior work,
    not a blank retry.
    """
    status_line = f"\n\nDependency install status: {install_status}" if install_status else ""
    return (
        f"The repository to implement in is checked out at: {workdir}\n\n"
        f"You already attempted this issue once. That attempt failed:\n\n{failure_detail}\n\n"
        "Fix whatever caused that failure and finish implementing what this issue asks "
        f"for:\n\nTitle: {issue_title}\n\nBody:\n{issue_body}"
        f"{owner_comments_text}{ci_evidence}\n\n"
        "Do not commit or push (a separate step does that)."
        f"{GATE_BRIEF}"
        f"{OOS_BRIEF}{BLOCKED_BY_BRIEF}{gap_routing}"
        f"{status_line}"
    )


def run_implement(workdir: Path, brief: str, repo_full_name: str, timeout: int | None = None,
                  result: dict | None = None) -> tuple[str | None, str]:
    """Runs consumer/runner/ (implementer) and bin/extract_verdict.py implementer from
    ORCHESTRATOR_HOME, exactly as run_fix()/run_closure_check()/run_rebase() do for their
    own agents. `timeout` overrides the repo's wall-clock cap; with no token, result["cause"] names why (one of
    no_verdict.CAUSES, or DEFERRED for a run the poller's restart interrupted).
    """
    result = {} if result is None else result
    timeout = timeout or agent_timeout_for(repo_full_name)
    output_path = agent_output_path("implementer")
    try:
        try:
            run = _run(
                [sys.executable, "-m", "consumer.runner", "implementer", brief, str(output_path), str(workdir)],
                cwd=ORCHESTRATOR_HOME,
                env=harden_agent_env(dict(env_for(repo_full_name)), repo_full_name),
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as e:
            log(f"implement: implementer {kill_reason(e, timeout)}")
            result["cause"] = no_verdict.cause_of_kill(e)
            return None, killed("implementer", e)
        if run.returncode < 0:
            result["cause"] = no_verdict.DEFERRED
            return None, INTERRUPTED_AGENT
        if run.returncode != 0 or not output_path.exists():
            result["cause"] = no_verdict.NO_OUTPUT
            return None, "(the implementer produced no output at all)"

        full_text = read_result_text(output_path)

        extract = _run(
            ["python3", str(ORCHESTRATOR_HOME / "bin" / "extract_verdict.py"), "implementer", str(output_path)],
            cwd=ORCHESTRATOR_HOME,
        )
        if extract.returncode != 0:
            result["cause"] = no_verdict.NO_VERDICT_LINE
            return None, full_text
        return extract.stdout.strip(), full_text
    finally:
        cleanup(output_path.parent)


NO_DIFF_REASON = "no real diff to commit"
POST_MERGE_HEADING = "### Verified after merge"


def without_pr_parts(full_text: str) -> str:
    """The implementer's message without what it addresses to the fleet rather than to a reader of the PR: the
    `<pr-body>` block, the `### PR title` heading with its line, and `VERDICT:` lines."""
    lines = full_text.splitlines()
    drop, opened = set(), None
    for i, line in enumerate(lines):
        if line.strip() == pr_conventions.BODY_OPEN:
            if opened is not None:
                drop.add(opened)
            opened = i
        elif line.strip() == pr_conventions.BODY_CLOSE:
            drop.update(range(i if opened is None else opened, i + 1))
            opened = None
    if opened is not None:  # never closed: only the tag goes, what follows it may be the only account of the work
        drop.add(opened)
    for i, line in enumerate(lines):
        if i in drop or line.strip().lower() != PR_TITLE_HEADING.lower():
            continue
        drop.add(i)
        title = next((j for j in range(i + 1, len(lines)) if lines[j].strip()), None)
        if title is not None and not lines[title].startswith("#"):
            drop.add(title)
    kept = "\n".join(ln for i, ln in enumerate(lines) if i not in drop and not ln.strip().startswith("VERDICT:"))
    return re.sub(r"\n{3,}", "\n\n", kept).strip()


def extract_post_merge_items(full_text: str) -> str:
    """The implementer's own list of remaining post-merge done-when items and how each will
    be verified. Uses the text under a `### Verified after merge` heading in its final
    message if it wrote one; otherwise falls back to its whole final message so the PR body
    never silently omits what remains, minus what the body does not repeat: without_pr_parts()
    and the instances section, which the body already carries.
    """
    lines = full_text.splitlines()
    for i, line in enumerate(lines):
        if line.strip().lower() == POST_MERGE_HEADING.lower():
            section = []
            for nxt, seen in fences.lines_after(full_text, i):
                if seen.startswith("#") or seen.strip().startswith(("VERDICT:", pr_conventions.BODY_OPEN)):
                    break
                section.append(nxt)
            text = "\n".join(section).strip()
            if text:
                return text
    kept, in_instances, quoted = [], False, False
    for line, seen in zip(lines, fences.mask(full_text).splitlines()):
        if line.strip().lower() == INSTANCES_HEADING.lower():
            in_instances, quoted = True, seen != line
            continue
        end = line if quoted else seen
        if in_instances and not (re.match(r"#{1,6}\s", end)
                                 or end.strip().startswith(("VERDICT:", pr_conventions.BODY_OPEN))):
            continue
        in_instances = False
        if line.strip().lower() != POST_MERGE_HEADING.lower():  # an empty one: the body writes its own
            kept.append(line)
    return without_pr_parts("\n".join(kept)) or "(the implementer did not itemise the remaining post-merge work)"


INSTANCES_HEADING = "### Instances of this cause"


def extract_instances(full_text: str) -> str:
    """The implementer's list of every instance of the issue's cause it found, under a `### Instances of this
    cause` heading in its final message, or "" if absent. It goes into the PR body (biffo-fleet#1144)."""
    lines = full_text.splitlines()
    for i, line in enumerate(lines):
        if line.strip().lower() == INSTANCES_HEADING.lower():
            section = []
            for nxt, seen in fences.lines_after(full_text, i):
                if re.match(r"#{1,6}\s", seen) or seen.strip().startswith(("VERDICT:", pr_conventions.BODY_OPEN)):
                    break
                section.append(nxt)
            return "\n".join(section).strip()
    return ""


PR_TITLE_HEADING = "### PR title"


def extract_decided_title(full_text: str) -> str:
    """The one-line PR title the implementer wrote under a `### PR title` heading to match
    the owner-decided scope or the repo's title convention, or "" if absent."""
    lines = full_text.splitlines()
    for i, line in enumerate(lines):
        if line.strip().lower() == PR_TITLE_HEADING.lower():
            for nxt in lines[i + 1:]:
                if nxt.startswith("#") or nxt.strip().startswith("VERDICT:"):
                    break
                if nxt.strip():
                    return nxt.strip().strip("`")
    return ""


def build_pr_title_and_body(
    issue_number: int, issue_title: str, issue_body: str, post_merge_items: str = "",
    owner_comments: list[dict] | None = None, decided_title: str = "", lead: str = "", instances: str = "",
    conventions: pr_conventions.Conventions = pr_conventions.Conventions(), written_body: str = "",
) -> tuple[str, str]:
    """PR title and body. The PR text is the prosecutor's claim, so when owner comments exist
    the body leads with a "Decided scope (from owner comment <link>)" section quoting the
    newest owner comment, the stale issue text is demoted under an explicit "superseded
    where it conflicts" label, and the title is the implementer's decided-scope title rather
    than the stale issue title (a neutral fallback if it wrote none).

    `conventions` are the target repo's own: its title format, and its PR template, which the body follows
    (`written_body` is the implementer's filled copy) in place of a copy of the issue text.

    `lead` is an implementer's whole message, so it goes through without_pr_parts(). No closing keyword in the title
    or anywhere in the body stays live, whoever wrote it: the closer decides when the issue closes.
    """
    owner_comments = owner_comments or []
    lead = without_pr_parts(lead)
    body = f"Refs #{issue_number}\n\n" + (f"{lead}\n\n" if lead else "")
    if owner_comments:
        newest = owner_comments[-1]
        link = newest.get("url") or f"issue #{issue_number}"
        login = (newest.get("author") or {}).get("login") or "owner"
        quoted = "\n".join(f"> {ln}" for ln in (newest.get("body") or "").strip().splitlines())
        issue_title = f"implement #{issue_number} as decided by owner comment"
        body += f"## Decided scope (from owner comment {link})\n\n@{login}:\n\n{quoted}\n\n"
        if len(owner_comments) > 1:
            body += "(Earlier owner comments on the issue also apply; the newest governs where they conflict.)\n\n"
        if issue_body and issue_body.strip() and not conventions.template:
            body += (
                "### Original issue text (superseded wherever the decided scope above conflicts)\n\n"
                f"{issue_body.strip()}\n\n"
            )
    elif issue_body and issue_body.strip() and not conventions.template:
        body += f"{issue_body.strip()}\n\n"
    if conventions.template:
        body += f"{pr_conventions.filled_template(conventions.template, written_body)}\n\n"
    if instances.strip():
        body += f"{INSTANCES_HEADING}\n\n{instances.strip()}\n\n"
    if post_merge_items.strip():
        body += f"{POST_MERGE_HEADING}\n\n{post_merge_items.strip()}\n\n"
    body += f"Implemented by {PRODUCT_NAME}'s implementer agent."
    title = conventions.title(decided_title, issue_title, issue_number)
    return pr_conventions.neutralise_closing(title), pr_conventions.neutralise_closing(body)


TRANSCRIPT_DIR = ORCHESTRATOR_HOME / "implementer-transcripts"


def preserve_transcript(repo_full_name: str, issue_number: int, attempt: int, full_text: str) -> Path | None:
    """Keeps the implementer's captured output at a stable, named path. Used only for a
    DONE-but-no-diff failure: run_implement() deletes its own output dir immediately, so
    without this an unexpected failure like that is permanently undiagnosable. Returns
    the path, or None if it could not be written (never raises -- diagnosis aid only).
    """
    try:
        TRANSCRIPT_DIR.mkdir(parents=True, exist_ok=True)
        path = TRANSCRIPT_DIR / f"{repo_full_name.replace('/', '__')}-issue-{issue_number}-attempt-{attempt}.txt"
        path.write_text(full_text)
        return path
    except OSError:
        return None


def abandoned_branch_lease(workdir: Path, branch: str, repo_full_name: str, env: dict | None) -> list[str]:
    """`--force-with-lease=refs/heads/<branch>:<sha>` when origin already has `branch` (as the clone saw it) from
    an earlier attempt that this push does not build on and no open PR uses: abandoned work this attempt replaces.
    Otherwise [] (a plain push). An earlier attempt may have pushed `fleet/issue-<n>`
    and opened no PR; every later push was rejected as non-fast-forward, after the pre-push hook ran the whole pg
    suite on the EMPTY ref list git gives it for a ref it has already rejected. The lease names the exact stale
    sha, so a branch that moved since the clone is never overwritten."""
    seen = _run(["git", "rev-parse", "--verify", "-q", f"refs/remotes/origin/{branch}"], cwd=workdir, env=env)
    sha = (seen.stdout or "").strip() if seen.returncode == 0 else ""
    if not sha:
        return []
    ancestor = _run(["git", "merge-base", "--is-ancestor", sha, "HEAD"], cwd=workdir, env=env).returncode
    if ancestor != 1:  # 0: built on it; above 1 (or a signal): an error, which is not "not an ancestor": a plain push
        return []
    prs = _run(["gh", "pr", "list", "--repo", repo_full_name, "--head", branch, "--state", "open", "--json", "number"], env=env)
    try:
        in_use = prs.returncode != 0 or bool(json.loads(prs.stdout or "[]"))
    except ValueError:
        in_use = True
    if in_use:  # an open PR's branch (or unknown): never overwritten; the push fails and says why
        return []
    log(f"implement: {repo_full_name} {branch} on origin ({sha[:8]}) is an earlier attempt with no open PR: replacing it")
    return [f"--force-with-lease=refs/heads/{branch}:{sha}"]


def commit_push_and_open_pr(
    workdir: Path, branch: str, repo_full_name: str, issue_number: int, issue_title: str, default_branch: str, issue_body: str = "", post_merge_items: str = "",
    owner_comments: list[dict] | None = None, decided_title: str = "", lead: str = "", instances: str = "",
    conventions: pr_conventions.Conventions = pr_conventions.Conventions(), written_body: str = "",
) -> tuple[str | None, str]:
    """Runs _commit_push_and_open_pr with its own npm cache directory, so a commit hook's `npx` never installs into
    the directory another run is using (the download cache stays shared)."""
    with agent_tmp_env(env_for(repo_full_name)) as env:
        return _commit_push_and_open_pr(workdir, branch, repo_full_name, issue_number, issue_title, default_branch, issue_body,
                                        post_merge_items, owner_comments, decided_title, lead, env, instances,
                                        conventions, written_body)


def _commit_push_and_open_pr(
    workdir: Path, branch: str, repo_full_name: str, issue_number: int, issue_title: str, default_branch: str, issue_body: str,
    post_merge_items: str, owner_comments: list[dict] | None, decided_title: str, lead: str, env: dict, instances: str = "",
    conventions: pr_conventions.Conventions = pr_conventions.Conventions(), written_body: str = "",
) -> tuple[str | None, str]:
    """The deterministic act the implementer itself never performs. Refuses to commit an
    empty diff -- a DONE verdict with nothing actually changed on disk is not a real
    implementation, whatever the agent claimed -- same check build.commit_and_push()
    already has. Returns (pr_url, reason) -- same shape as build.commit_and_push() and
    rebase.finish_merge_and_push() -- so a caller can state WHY a push/PR-open failed
    (e.g. a pre-push hook's real stderr) rather than a bare, undiagnosable None. A push blocked by the template repo's own pre-push verify hook
    produced a needs-human comment with zero detail on what the hook actually objected to.
    """
    pr_title, pr_body = build_pr_title_and_body(
        issue_number, issue_title, issue_body, post_merge_items, owner_comments, decided_title, lead, instances,
        conventions, written_body,
    )
    add = _run(["git", "add", "-A"], cwd=workdir, env=env)
    if add.returncode != 0:
        return None, f"git add failed: {process_failure_detail(add)}"
    status = _run(["git", "status", "--porcelain", "--", ".", ":(exclude,glob)**/.fleet-dispatch.json"], cwd=workdir, env=env)
    if status.returncode != 0:  # a failed read is not "nothing changed"
        return None, f"git status failed: {process_failure_detail(status)}"
    if not status.stdout.strip():
        # A retry after a failed push may change nothing (the hook failure was transient, or
        # already fixed by the earlier commit). The earlier local commit is still real work:
        # push it rather than discard it. Only a branch with nothing ahead of the default
        # branch is a genuinely empty diff.
        ahead = _run(["git", "rev-list", "--count", f"origin/{default_branch}..HEAD"], cwd=workdir, env=env)
        if ahead.returncode != 0 or not ahead.stdout.strip().isdigit():  # not "nothing ahead"
            return None, f"git rev-list failed: {process_failure_detail(ahead)}"
        if int(ahead.stdout.strip()) == 0:
            return None, NO_DIFF_REASON
    else:
        untrack_dispatch_status(_run, workdir, env)
        trailers = collect_trailers(repo_full_name, [issue_number])
        if trailers is COULD_NOT_READ:  # not "no trailers": the commit would drop the approval the owner gave
            pool.defer(f"{repo_full_name}#{issue_number}: the owner's approval comments could not be read",
                       pool.RecordUnread)
        trailer_block = format_trailers(trailers)
        trailer_part = f"{trailer_block}\n\n" if trailer_block else ""
        message = f"\n\nRefs #{issue_number}\n\n{trailer_part}Co-Authored-By: Claude Sonnet 5 <noreply@anthropic.com>"
        commit_args = ["git", "commit", "-m", f"{pr_title}{message}"]
        commit = _run(commit_args, cwd=workdir, env=env)
        if commit.returncode != 0 and is_npx_rename_fault(commit_failure_detail(commit)):
            commit = _run(commit_args, cwd=workdir, env=env)  # an npx rename race in the hook: once more, never a decision
        if commit.returncode > 0 and pr_conventions.refused_subject(commit_failure_detail(commit)):
            # The repo's commit-msg rules refuse this title (length, case): the branch commit takes the plain
            # subject. The squash subject is still the PR title (decide.merge()).
            commit = _run(["git", "commit", "-m", f"feat: implement #{issue_number}{message}"], cwd=workdir, env=env)
        if commit.returncode < 0:
            return None, f"git commit {INTERRUPTED_PREFIX} (signal {-commit.returncode}); the fleet was restarting"
        if commit.returncode != 0:
            return None, f"git commit failed: {commit_failure_detail(commit)}"
    push_timeout = push_timeout_for(repo_full_name)
    push_environment, pg_failure = push_env(workdir, env)
    if pg_failure:
        return None, f"{PUSH_SETUP_FAILED} {pg_failure}"
    lease = abandoned_branch_lease(workdir, branch, repo_full_name, env)
    try:
        push = _run(["git", "push", *lease, "origin", f"HEAD:{branch}"], cwd=workdir, env=push_environment, timeout=push_timeout)
    except subprocess.TimeoutExpired:
        return None, f"{PUSH_TIMEOUT_PREFIX} after {push_timeout}s (pre-push hook or network hung; process group killed)"
    if push.returncode < 0:
        return None, f"git push {INTERRUPTED_PREFIX} (signal {-push.returncode}); the fleet was restarting"
    if push.returncode != 0:
        return None, f"{PUSH_FAILED_PREFIX} {push_failure_detail(push)}"

    pr = _run(
        [
            "gh", "pr", "create", "--repo", repo_full_name, "--base", default_branch, "--head", branch,
            # The title is the commit and squash-merge subject: the repo's convention, else Conventional
            # Commits, which a repo's release gate may parse.
            "--title", pr_title,
            # The body is the prosecutor's claim; with owner comments it states the decided scope.
            "--body", pr_body,
        ],
        env=env,
    )
    if pr.returncode != 0:
        return None, f"gh pr create failed: {process_failure_detail(pr)}"
    return pr.stdout.strip(), "opened"


def _release_claim(outcome: str, repo_full_name: str, issue_number: int) -> None:
    """Routes the outcome (releasing the claim to ready) unless wait_on() already moved the issue
    out of fleet-in-progress (to waiting, or needs-human for an invalid wait). A claim whose wait is still to be
    written (retry.holds_wait()) stays held: released to `ready`, the issue would only be claimed again."""
    from consumer import retry
    from consumer.issue_state import current_issue_labels

    if retry.holds_wait(Item(repo_full_name, issue_number)):
        return

    if _claim_held(repo_full_name, issue_number, current_issue_labels(repo_full_name, issue_number)):
        apply_route("implementer", outcome, repo_full_name, issue_number)


def _claim_held(repo_full_name: str, issue_number: int, labels, release: str = "released") -> bool:
    """True only when the labels were read and carry in-progress (poll._holds_claim()'s rule). Labels that could not
    be read (None) do not release the claim: nothing is written (logged), and recover_leaked_claims frees it. Never
    "not in progress", and never routed blind."""
    from consumer.issue_state import is_in_progress

    if labels is None:
        log(f"implement: claim on {repo_full_name}#{issue_number} could not be {release}: labels unreadable; "
            "recover_leaked_claims frees it")
        return False
    return is_in_progress(labels)


def _open_pr_wait_failed(repo_full_name: str, issue_number: int, issue_title: str, issue_body: str,
                         targets: list[str], ok: list[bool]) -> str:
    """The wait on the open PR(s) could not be recorded: releasing the claim to `ready` would only claim the
    issue again, so it is routed as triage routes it (triage._blocked_outcome()). A deferred decider puts the
    claim back to `ready` for the redelivery, with no hand-off."""
    from consumer.issue_state import STATE_READY, current_issue_labels
    from consumer.transition import transition
    from consumer.triage import _blocked_outcome

    try:
        return _blocked_outcome(repo_full_name, issue_number, issue_title, issue_body, targets, ok, "", None,
                                claimed=True)
    except pool.AgentDeferred:
        if _claim_held(repo_full_name, issue_number, current_issue_labels(repo_full_name, issue_number), "put back"):
            transition(Item(repo_full_name, issue_number), STATE_READY, handoff=False)
        raise


def requeue_interrupted(repo_full_name: str, issue_number: int, where: str) -> str:
    """The implementer (or its push) was killed mid-run: put the issue back to ready with a comment
    naming the interruption. Never needs-human, never silent."""
    from consumer.issue_state import STATE_READY, current_issue_labels
    from consumer.transition import transition

    from consumer import budget

    # Charged: a child killed by a signal may be the OOM killer, every run (a loop only the budget stops).
    budget.record_outcome(repo_full_name, issue_number, "implementer", f"interrupted by a signal ({where})")
    if _claim_held(repo_full_name, issue_number, current_issue_labels(repo_full_name, issue_number), "re-queued"):
        if not transition(Item(repo_full_name, issue_number), STATE_READY):
            return f"interrupted ({where}): the `ready` write failed, not re-queued"
        post_comment_on_issue(
            repo_full_name, issue_number,
            f"The implementer was interrupted ({where}) by a signal, most likely a poller restart or "
            "self-deploy, before it could open a PR. This is not a verdict on the work, so the issue is "
            f"re-queued as `ready` and will be claimed again.\n\n(via {PRODUCT_NAME})",
        )
    return f"interrupted ({where}): re-queued as ready"


def _saved_work_section(workdir: Path, default_branch: str, env: dict | None) -> str:
    """Tells the implementer when its checkout already holds commits saved from a refused push. Never raises."""
    try:
        ahead = _run(["git", "rev-list", "--count", f"origin/{default_branch}..HEAD"], cwd=workdir, env=env)
        if ahead.returncode == 0 and (ahead.stdout or "").strip().isdigit() and int(ahead.stdout.strip()) > 0:
            return ("\n\n## Work saved from the previous attempt\n\nThe checkout already holds "
                    f"{int(ahead.stdout.strip())} commit(s) from an earlier attempt whose push the repo's pre-push "
                    "gate refused. Start from them: do not redo that work, fix what the gate reported.\n")
    except Exception:  # noqa: BLE001
        pass
    return ""


def _run_keeping_work(workdir: Path, brief: str, repo_full_name: str, issue_number: int, default_branch: str,
                      timeout: int, result: dict) -> tuple[str | None, str]:
    """run_implement(), told of any unfinished work in the checkout, and keeping its own when it reaches no verdict."""
    value = run_implement(workdir, brief + refused_work.unfinished_note(workdir, timeout), repo_full_name,
                          timeout=timeout, result=result)
    refused_work.after_run(workdir, repo_full_name, issue_number, default_branch, env_for(repo_full_name),
                           result.get("cause"))
    return value


def _prior_failure_section(repo_full_name: str, issue_number: int) -> str:
    """The item's recorded implementer failure when it names failing tests: new evidence for this attempt
    (ADR-0020 Amendment 1 A5). Empty otherwise. Never raises."""
    try:
        from consumer import waiting

        record = waiting.as_unknown(waiting.find_record(Item(repo_full_name, issue_number))[1])
        failure = (record or {}).get("failure") or {}
        ids = precondition.failing_identifiers(failure.get("detail"))
        if failure.get("agent") != "implementer" or not ids:
            return ""
        return ("\n\n## The previous attempt's recorded failure\n\nThe last attempt was refused with failing tests:\n"
                + "\n".join(f"- {i}" for i in ids) + f"\n\n{str(failure.get('detail') or '')[:2000]}\n")
    except Exception:  # noqa: BLE001
        return ""


def _is_repeat(evidence: str, previous: list[str]) -> bool:
    """True when `evidence` fingerprints like an earlier attempt's of this run (the attempt is then recorded):
    a retry would carry nothing the failed attempt lacked, so none is dispatched."""
    fp = precondition.fingerprint(evidence)
    repeat = fp in previous
    previous.append(fp)
    return repeat


def _escalate_exhausted(repo_full_name: str, issue_number: int, workdir: Path, failure_detail: str,
                        preserved: list, push_timed_out: bool, is_push_rejection: bool, attempt: int,
                        repeated: bool = False) -> None:
    """RETRIES_EXHAUSTED: the issue goes to `needs-human` (escalate.fail, through the route). A push that timed out
    is a fleet-detected environment fault, so the fault is its cause."""
    from consumer.escalate import push_timeout_fault

    transcripts = (
        "Implementer transcript(s) preserved for diagnosis at:\n"
        + "\n".join(f"- `{p}`" for p in preserved) + "\n\n"
        if preserved else ""
    )
    if push_timed_out:
        apply_route("implementer", "RETRIES_EXHAUSTED", repo_full_name, issue_number,
                    fault=push_timeout_fault(f"{transcripts}{failure_detail}", repo_full_name))
        return
    apply_route("implementer", "RETRIES_EXHAUSTED", repo_full_name, issue_number,
                cause=(failure_detail.strip().splitlines() or ["implementer could not complete"])[0],
                detail=f"{transcripts}{failure_detail}", repeated=repeated)


def _escalate_step_failure(repo_full_name: str, issue_number: int, reason: str, preserved: list) -> None:
    """RETRIES_EXHAUSTED on the fleet's own git or filing step (dispatch.step_failed()): not the issue's scope or
    approach, so `needs-human` with no options and no decider (escalate.step_fault())."""
    from consumer.escalate import step_fault

    what = "The implementer's work could not be delivered by the fleet's own step"
    transcripts = "".join(f"\n\nImplementer transcript preserved at `{p}`" for p in preserved)
    apply_route("implementer", "RETRIES_EXHAUSTED", repo_full_name, issue_number,
                fault=step_fault(what, f"{what}: {reason}{transcripts}"))


def _route_gaps_elsewhere(repo_full_name: str, issue_number: int, issue_title: str, issue_body: str,
                          default_branch: str, full_text: str) -> str | None:
    """The implementer, on gaps the closer re-queued, named where the work goes (`### Out-of-scope blocker` blocks with
    `Repo: owner/repo`): a block naming another repo is filed there through the closer's own path
    (closure._route_elsewhere: a repo the fleet does not run is `needs-human`, naming it); a block naming THIS repo is a
    follow-up issue filed here (cross_repo.file_followups). The issue waits on all of them with the closer as its next
    step. None when there is no block, so the verdict routes as before."""
    from consumer import waiting  # lazy: waiting reaches poll, which imports this module
    from consumer.closure import _fleet_step_failed, _route_elsewhere
    from consumer.cross_repo import file_followups, parse_elsewhere_blocks

    blocks = parse_elsewhere_blocks(full_text)
    own = [b for b in blocks if b[0].lower() == repo_full_name.lower()]
    other = [b for b in blocks if b[0].lower() != repo_full_name.lower()]
    if not own and not other:
        return None
    notes = []
    if own:
        refs, failed = file_followups(repo_full_name, issue_number, own)
        refusals: list[str] = []
        if failed or not refs:
            return "COULD_NOT_COMPLETE: " + _fleet_step_failed(
                repo_full_name, issue_number, "NOT_CLOSE", "filing follow-up issues in this repo failed",
                f"Filing follow-up issues in this repo failed ({', '.join(failed)}).\n\n{full_text}")
        if not waiting.wait_or_keep(Item(repo_full_name, issue_number), refs, waiting.CLOSER_PENDING_REASON,
                                    on_refusal=refusals.append, until_closed=True):
            return "COULD_NOT_COMPLETE: " + _fleet_step_failed(
                repo_full_name, issue_number, "NOT_CLOSE", "the wait on follow-up issues cannot be recorded",
                f"Filed {', '.join(refs)}, but the wait on it cannot be recorded: "
                f"{refusals[0] if refusals else 'unknown'}.\n\n{full_text}")
        notes.append(f"follow-up issue(s) filed in this repo ({', '.join(refs)}), waiting on them")
    if other:
        notes.append(_route_elsewhere(repo_full_name, issue_number, issue_title, issue_body, default_branch, full_text,
                                      "", other, found_by="implementer"))
    return "COULD_NOT_COMPLETE: " + "; ".join(notes)


_BLOCKED_BY = re.compile(
    r"^### Blocked by\s*\n+\s*(?:Condition:\s*item\(\s*)?`?([\w.-]+/[\w.-]+)#(\d+)`?", re.MULTILINE)


def _route_blocked_by(repo_full_name: str, issue_number: int, full_text: str) -> str | None:
    """A `### Blocked by` block naming an open item, or a closed fleet one whose change is not running yet: record a
    wait on it (no retry, no park). None when there is no block, the target is otherwise closed, or the wait is
    refused: the COULD_NOT_COMPLETE handling runs. A target that could not be read is not the implementer's
    failure: the work defers (pool.RecordUnread puts the claim back for the redelivery), charging no attempt. Nor
    is a wait that could not be written: it is kept for the retry path, the claim stays held until it is written,
    and the attempt is a fleet fault."""
    from consumer import budget, retry, waiting  # lazy: waiting reaches poll, which imports this module

    m = _BLOCKED_BY.search(full_text or "")
    if not m:
        return None
    target = (m.group(1), int(m.group(2)))
    if target == (repo_full_name, issue_number):
        return None
    state = waiting.read_target(target)
    if state is waiting.COULD_NOT_READ:
        pool.defer(f"{repo_full_name}#{issue_number} is blocked by {target[0]}#{target[1]}, which could not be read",
                   pool.RecordUnread)
    if not isinstance(state, dict):
        return None
    if state.get("state") != "open":
        pending = waiting.fleet_fix_pending(target)
        if pending is COULD_NOT_READ:  # not "no fix pending": the work is not told it is unblocked
            pool.defer(f"{repo_full_name}#{issue_number} is blocked by {target[0]}#{target[1]}, whose fix could not be "
                       "read", pool.RecordUnread)
        if not pending:
            return None
    ref = f"{target[0]}#{target[1]}"
    item = Item(repo_full_name, issue_number)
    if not waiting.wait_or_keep(item, [target], f"blocked by open {ref}", until_closed=True):
        return None
    if retry.holds_wait(item):
        budget.record_outcome(repo_full_name, issue_number, "implementer", "BLOCKED", fault=True)
        return f"COULD_NOT_COMPLETE: blocked by open {ref}, the wait could not be written: retried by the check pass"
    _release_claim("BLOCKED", repo_full_name, issue_number)
    return f"COULD_NOT_COMPLETE: blocked by open {ref}, waiting on it"


def _file_followups_alongside(repo_full_name: str, issue_number: int, full_text: str) -> str:
    """A DONE implementer on closer-re-queued gaps that also named follow-ups in THIS repo: they are filed alongside
    its PR and the issue proceeds as usual (it waits on its PR). Returns a note for the outcome, "" when none."""
    from consumer.cross_repo import file_followups, parse_elsewhere_blocks

    own = [b for b in parse_elsewhere_blocks(full_text) if b[0].lower() == repo_full_name.lower()]
    if not own:
        return ""
    # Past the PR and its wait: a follow-up whose existence check cannot be read is not filed, and is reported failed.
    refs, failed = file_followups(repo_full_name, issue_number, own, defer_unread=False)
    return (f"; follow-up issue(s) filed: {', '.join(refs)}" if refs else "") + (
        f"; follow-up filing FAILED: {', '.join(failed)}" if failed else "")


def _first_of(classified, implementer) -> tuple:
    """(token, full_text, the classified run's (token, full_text, branch) or None): the classified run when there
    is one, else `implementer()`."""
    if classified:
        return classified[0], classified[1], classified
    return (*implementer(), None)


def implement_issue(repo_full_name: str, issue_number: int, issue_title: str, issue_body: str, default_branch: str) -> str:
    """The whole pipeline: dispatch the implementer, and only on a genuine DONE verdict
    with a real diff, open the PR. The existing prosecute-then-decide loop picks up the
    new PR automatically from here -- this function never merges or verifies anything
    itself.

    Gets exactly MAX_ATTEMPTS tries before routing to a human: a real, fixable regression (a local pre-push gate test failure)
    dead-ended straight to needs-human on the first failure, with zero chance to
    self-correct, unlike a merged PR's prosecutor-found BROKEN (build.fix_broken_pr already
    gets a retry). The retry re-dispatches the SAME implementer in the SAME workdir, with
    the previous attempt's own failure fed back verbatim -- not a blind repeat.
    """
    kind = extensions.classify_issue(repo_full_name, issue_title, issue_body)
    blocked = extensions.wait_before_implement(kind, repo_full_name, issue_number) or route_to_open_pr(
        repo_full_name, issue_number, issue_title, issue_body,
        on_failed=lambda targets, ok: _open_pr_wait_failed(
            repo_full_name, issue_number, issue_title, issue_body, targets, ok))
    if blocked:
        # The wait moved the issue out of in-progress; release the claim only if it did not.
        _release_claim("BLOCKED", repo_full_name, issue_number)
        return blocked

    workdir, branch = checkout_new_branch(
        repo_full_name, issue_number, default_branch, resume=kind != extensions.KIND_CORE_UPGRADE)
    write_dispatch_status(workdir, repo_full_name, issue_number, "implementing")
    try:
        install_status = install_dependencies(workdir, env_for(repo_full_name), repo_full_name=repo_full_name,
                                              number=issue_number)
        owner = owner_input(Item(repo_full_name, issue_number))
        owner_comments = owner.comments
        owner_comments_text = owner.section()
        owner_comments_text += fetch_referenced_specs_section(repo_full_name, issue_number, issue_body)
        gaps_section = fetch_gaps_section(repo_full_name, issue_number)
        if gaps_section is COULD_NOT_READ:  # not "no gaps": the implementer would build without them
            pool.defer(f"{repo_full_name}#{issue_number}: its closure gaps could not be read", pool.RecordUnread)
        owner_comments_text += gaps_section
        owner_comments_text += _prior_failure_section(repo_full_name, issue_number)
        owner_comments_text += _saved_work_section(workdir, default_branch, env_for(repo_full_name))
        conventions = pr_conventions.load(workdir, repo_full_name)
        # Gaps the closer re-queued are product work the verified Done-when asks for: one that belongs in another repo
        # is filed there (out_of_scope.ELSEWHERE_BRIEF).
        requeued = fetch_requeued_gaps(repo_full_name, issue_number)
        if requeued is COULD_NOT_READ:
            pool.defer(f"{repo_full_name}#{issue_number}: its closer verdict could not be read", pool.RecordUnread)
        gap_routing = ELSEWHERE_BRIEF if requeued else ""
        # A closer's gap list is not split: that bounds an issue to one split (split_work.py).
        extra_brief = gap_routing or split_work.brief(issue_body, agent_timeout_for(repo_full_name) // 60)
        ci = default_branch_ci_evidence(repo_full_name, default_branch, f"{issue_title}\n{issue_body}\n{owner_comments_text}")
        brief = build_implement_brief(issue_title, issue_body, workdir, install_status, owner_comments_text, ci,
                                      extra_brief + pr_conventions.brief_section(conventions))
        preserved: list[Path] = []
        lead = ""
        attempt_evidence: list[str] = []  # precondition.fingerprint() of each failed attempt's evidence

        key = no_verdict.input_key(issue_title, issue_body, owner.inputs())
        for attempt in range(1, MAX_ATTEMPTS + 1):
            # A classified run that failed with output is a real failure: only a cause it names is a missing verdict.
            settled = no_verdict.settle(
                Item(repo_full_name, issue_number), "implementer", key,
                lambda timeout, result: _first_of(
                    kind and attempt == 1 and extensions.run_classified(
                        kind, workdir, repo_full_name, default_branch, owner_comments_text, result=result,
                        timeout=timeout),
                    lambda: _run_keeping_work(workdir, brief, repo_full_name, issue_number, default_branch,
                                              timeout, result)),
                missing=lambda v: v[0] is None and not v[2], unrun=(None, "", None))
            token, full_text, classified = settled.value
            could_not_run.report(repo_full_name, issue_number, full_text, "implementer")
            if settled.waiting:
                return settled.waiting
            if classified:
                branch = classified[2]
                lead = full_text
            if token is None and full_text == INTERRUPTED_AGENT:
                return requeue_interrupted(repo_full_name, issue_number, "the agent run")

            if classified and (waited := extensions.after_classified_run(
                    kind, repo_full_name, issue_number, token, full_text)):
                _release_claim("BLOCKED", repo_full_name, issue_number)
                return waited

            if token == "COULD_NOT_COMPLETE" and (blocked_by := _route_blocked_by(
                    repo_full_name, issue_number, full_text)):
                return blocked_by

            split_refused = ""
            if token == "COULD_NOT_COMPLETE" and not gap_routing:
                split, split_refused = split_work.route(repo_full_name, issue_number, issue_body, full_text)
                if split:
                    return split

            if token == "COULD_NOT_COMPLETE" and gap_routing:
                routed = _route_gaps_elsewhere(repo_full_name, issue_number, issue_title, issue_body, default_branch,
                                               full_text)
                if routed:
                    return routed

            if token == "BOUNDS_EXTENSION_NEEDED":
                from consumer.bounds_extension import route_issue
                return route_issue(repo_full_name, issue_number, full_text, post_comment_on_issue)

            if token == "ALREADY_DONE":
                # A closure question, not a human one: hand straight to the closer.
                from consumer import close_by_code  # lazy: it imports the wait engine

                outcome = close_by_code.close_if_met(repo_full_name, issue_number) or check_issue_closure(
                    repo_full_name, issue_number, issue_title, issue_body, default_branch, extra_evidence=full_text,
                    trigger=run_item.ALREADY_DONE)
                from consumer.transition import _labels_of
                labels = None if outcome.startswith("CLOSE: closed") else _labels_of(Item(repo_full_name, issue_number))
                if not outcome.startswith("CLOSE: closed") and _claim_held(repo_full_name, issue_number, labels):
                    # The full closer routes its own outcome (waiting, verifier, gaps re-queued); one that left
                    # the issue claimed releases it, so fleet-in-progress doesn't block the whole repo.
                    apply_route("implementer", "ALREADY_DONE", repo_full_name, issue_number)
                return f"ALREADY_DONE: closure check dispatched: {outcome}"

            if token in ("DONE", "DONE_PENDING_POST_MERGE"):
                pending = token == "DONE_PENDING_POST_MERGE"
                # Template-owned hunks never get committed in an instance: file them
                # upstream (CROSS_REPO) and link via depends-on, then commit only the rest.
                routing = route_owned_paths(workdir, repo_full_name, issue_number, issue_title)
                if routing.error:
                    failure_detail = f"implementer reported {token} but template-ownership routing failed: {routing.error}"
                    repeat = _is_repeat(failure_detail, attempt_evidence)
                    if attempt < MAX_ATTEMPTS and not repeat:
                        brief = build_retry_brief(issue_title, issue_body, workdir, failure_detail, install_status, owner_comments_text, ci,
                                                  extra_brief + pr_conventions.brief_section(conventions))
                        continue
                    if routing.step_failed:
                        _escalate_step_failure(repo_full_name, issue_number, failure_detail, [])
                    else:
                        _escalate_exhausted(repo_full_name, issue_number, workdir, failure_detail, [], False, False,
                                            attempt, repeated=repeat)
                    return f"{failure_detail}: needs-human decision after {attempt} attempts, no PR opened"
                if routing.routed and not routing.user_paths:
                    _release_claim("TEMPLATE_ROUTED", repo_full_name, issue_number)
                    return f"{token}: only template-owned changes; routed to {routing.target_repo}#{routing.template_issue}, no PR opened"
                instances = "" if lead else extract_instances(full_text)  # a lead is the whole message already
                pr_url, reason = commit_push_and_open_pr(
                    workdir, branch, repo_full_name, issue_number, issue_title, default_branch, issue_body, **({"lead": lead} if lead else {}),
                    **({"owner_comments": owner_comments} if owner_comments else {}),
                    **({"decided_title": extract_decided_title(full_text)} if owner_comments or conventions.documented else {}),
                    **({"conventions": conventions, "written_body": pr_conventions.extract_body(full_text)}
                       if conventions != pr_conventions.Conventions() else {}),
                    **({"post_merge_items": extract_post_merge_items(full_text)} if pending else {}),
                    **({"instances": instances} if instances else {}),
                )
                if pr_url:
                    from consumer import waiting  # lazy: waiting reaches poll, which imports this module

                    # The issue waits on its PR; when the PR merges the post-merge step (verifier, closer) runs.
                    waiting.wait_for_merge(Item(repo_full_name, issue_number), int(pr_url.rstrip("/").rsplit("/", 1)[-1]))
                    refused_work.delete(repo_full_name, issue_number)
                    apply_route("implementer", "PR_OPENED", repo_full_name, issue_number)
                    fleet_events.stage(repo_full_name, issue_number, fleet_events.PR_OPENED,
                                       pr=int(pr_url.rstrip("/").rsplit("/", 1)[-1]))
                    suffix = " (after self-correcting once)" if attempt > 1 else ""
                    if gap_routing:
                        suffix += _file_followups_alongside(repo_full_name, issue_number, full_text)
                    return f"{token}: opened {pr_url}{suffix}"
                if reason.startswith((f"git push {INTERRUPTED_PREFIX}", f"git commit {INTERRUPTED_PREFIX}")):
                    return requeue_interrupted(repo_full_name, issue_number, "the push")
                # npm ETARGET/notarget for @biffo/cli@X in a commit hook or push: a wait on the publish, not a failure.
                if waited := extensions.wait_if_unpublished(repo_full_name, issue_number, reason):
                    refused_work.save(workdir, repo_full_name, issue_number, default_branch, env_for(repo_full_name))
                    _release_claim("BLOCKED", repo_full_name, issue_number)
                    return waited
                if reason == NO_DIFF_REASON:
                    kept = preserve_transcript(repo_full_name, issue_number, attempt, full_text)
                    if kept:
                        preserved.append(kept)
                failure_detail = f"implementer reported {token} but committing/pushing/opening the PR failed: {reason}"
                if reason.startswith(PUSH_FAILED_PREFIX):
                    # A pre-push hook failure is an actionable failure like a failing test:
                    # hand its output to the self-correction retry. Local commits are kept.
                    failure_detail += (
                        "\n\nThe push was rejected; its first line above is why, then everything git and the repo's "
                        "pre-push hook printed. Your earlier work is still committed locally in the checkout. "
                        "Fix whatever the hook reports."
                    )
                    failing = precondition.failing_identifiers(reason)
                    if failing:
                        failure_detail += "\n\nFailing: " + ", ".join(failing)
                    else:
                        # The hook named a failed check but no test: one re-run of that check's command, bounded
                        # by the push timeout, names them (recorded in the detail as the retry's new evidence).
                        named = refused_work.name_failing_tests(
                            workdir, reason, push_timeout_for(repo_full_name), env_for(repo_full_name))
                        if named:
                            failure_detail += ("\n\nFailing tests (named by re-running the failed check):\n"
                                               + "\n".join(f"- {i}" for i in named))
                    # The refused work outlives this dispatch: the next attempt starts from it.
                    refused_work.save(workdir, repo_full_name, issue_number, default_branch, env_for(repo_full_name))
                push_timed_out = reason.startswith(PUSH_TIMEOUT_PREFIX)
                # A push failure is retried, then waits on a fleet gap (below): never a decision.
                fleet_step = reason if step_failed(reason) and not reason.startswith(PUSH_FAILED_PREFIX) else ""
            else:
                failure_detail = (
                    f"implementer verdict: {token if token is not None else 'NONE'}\n\n{full_text}"
                    + (f"\n\nThe split was not filed: {split_refused}." if split_refused else "")
                )

            if token not in ("DONE", "DONE_PENDING_POST_MERGE"):
                push_timed_out = False
                # A classified run (extensions.run_classified()) names a git step of its own that failed.
                fleet_step = full_text if classified and token is None and full_text.startswith(GIT_STEP_FAILED) else ""
            # A retry is allowed only with evidence the failed attempt lacked: the same evidence again is not dispatched.
            repeat = _is_repeat(failure_detail, attempt_evidence)
            # A hung push is not something a code change fixes: don't spend the retry on it.
            if attempt < MAX_ATTEMPTS and not repeat and not push_timed_out and not (classified and token is None):  # a failed CLI run is final
                brief = build_retry_brief(issue_title, issue_body, workdir, failure_detail, install_status, owner_comments_text, ci,
                                                  extra_brief + pr_conventions.brief_section(conventions))
                continue

            if fleet_step:
                _escalate_step_failure(repo_full_name, issue_number, fleet_step, preserved)
                return f"{failure_detail.splitlines()[0]}: needs-human after {attempt} attempts, no PR opened"
            is_push_rejection = token in ("DONE", "DONE_PENDING_POST_MERGE") and PUSH_FAILED_PREFIX in failure_detail
            # A push refusal is never a decision: the owner has nothing to choose, so exhausting the retries waits on a
            # fleet gap (precondition.resolve with repeated=True) instead of parking at needs-human.
            _escalate_exhausted(repo_full_name, issue_number, workdir, failure_detail, preserved,
                                push_timed_out, is_push_rejection, attempt,
                                repeated=repeat or (is_push_rejection and not push_timed_out))
            return f"{failure_detail.splitlines()[0]}: needs-human after {attempt} attempts, no PR opened"
    finally:
        cleanup(workdir)


def post_comment_on_issue(repo_full_name: str, issue_number: int, body: str) -> bool:
    """post_comment() in dispatch.py is PR-scoped (`gh pr comment`) -- issues need their
    own `gh issue comment` call, same shape.
    """
    result = _run(
        ["gh", "issue", "comment", str(issue_number), "--repo", repo_full_name, "--body", body],
        env=env_for(repo_full_name),
    )
    return result.returncode == 0
