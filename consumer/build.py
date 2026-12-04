"""Given a PR decide() has found a fixable defect in, for ANY reason, dispatch a builder to fix
exactly the findings it is handed, then commit and push the fix -- but only
if, and only after, the builder itself reports a genuine, self-verified FIXED. The builder
never commits or pushes on its own: same "the agent's only job is to reach a conclusion; a
separate deterministic step acts on it" discipline as the prosecutor (never records its
own verdict) and the closer (never closes the issue itself) -- here, "acting" means
committing and pushing, not just recording a token.

Deliberately generic about WHY the PR needs a fix: decide() routes every "SURVIVES, but a real,
fixable-sounding defect was found" outcome here -- a prosecutor's own
BROKEN/INERT verdict today, a CodeQL alert also today, and whatever else decide() gates on
tomorrow, with zero changes needed here. The caller passes the reason the builder was sent
(the text decide() posted, or the prosecution's own reasoning) as `findings`; this module
never goes looking for "the newest comment", which may be the fleet record or a proposal.

Still narrow in a different sense: this fixes what an already-posted finding describes on
an EXISTING PR. It is not a general "dispatch a builder for any ready issue" mechanism --
that is a separate, much bigger piece (see README's Known Gaps). Wired into the automatic
webhook pipeline (poll.py, right after decide()) -- an accepted, unmitigated risk: this
agent's own resource usage is not capped, so a blocked PR now dispatches it unsupervised
on every future run, not just ones an operator manually triggered and watched (a CI-contention
simulation showed the risk).
"""
from __future__ import annotations

import sys
import json
import subprocess
import tempfile
from pathlib import Path

from consumer.environment_brief import with_safety_rule
from consumer.credentials import harden_agent_env, env_for
from consumer.tmp_hygiene import make_fleet_dir, agent_tmp_env, is_npx_rename_fault
from consumer.extensions import push_env
from consumer.dispatch import pr_owner_input_section
from consumer.out_of_scope import OOS_BRIEF
from consumer.precondition import BRIEF as PRECONDITION_BRIEF
from consumer.routes import ROUTES, apply_route
from consumer.dispatch import untrack_dispatch_status, AGENT_TIMEOUT_SECONDS, agent_timeout_for, ORCHESTRATOR_HOME, run_bounded, killed, kill_reason, agent_output_path, cleanup, install_dependencies, post_comment, commit_failure_detail, process_failure_detail, push_failure_detail, read_result_text, write_dispatch_status

# One real attempt plus one self-correction retry -- never more. Same bounded pattern
# implement.py's own MAX_ATTEMPTS already proved: a human is the expensive resource, not
# a second agent dispatch, and a second identical failure is exactly as informative as
# the first. Example: a builder reported FIXED, but the push
# failed on a pre-push gate's CLI test suite (104/296 files failed) that a fresh clone,
# run again moments later, passed 296/296 -- a transient environment condition, not a
# real defect, which a bare retry would very likely have recovered from automatically.
MAX_ATTEMPTS = 2

# The builder's gate is deliberately narrower than the implementer's GATE_BRIEF. The
# shared GATE_BRIEF told the builder to run
# the repo's full verify (including a pg-test lane of up to 960s) inside its own 600s agent
# timeout -- killed three times, each for a one-line test fix. CI and the pre-push hook stay
# the full-suite gate; the builder only proves the finding's own test -- including a real-Postgres one, through
# the repo's own harness (a `_pg.py` failure no builder ran; raw docker is denied, so the prosecutor never
# reached the PostGIS container scripts/pg-test-db.sh provides).
GATE_BRIEF = (
    "\n\nVerify narrowly: run only the failing test(s) the findings name (the exact command "
    "or test id) and confirm they pass. Do NOT run the repo's full verify/test suite or any "
    "pg-test lane -- CI and the pre-push gate run the full suite after you finish, and your "
    "time limit is too short for it. If you cannot tell which test failed, run only the "
    "test file(s) you changed."
    " A named failing test that needs a real Postgres (a `*_pg.py` test) is still one test: run just it against "
    "the database `eval \"$(sh scripts/pg-test-db.sh --export)\"` gives you when the repo has that script (it "
    "picks a PostGIS container when the DDL needs one). Never call docker yourself; it is denied."
    " Narrowing the gate never skips the fast static checks: before you report done, run them on the files you touched -- for Python `ruff check --fix` and `ruff format`, plus the type check where the repo's gate has one (lint, format and types). The pre-commit and pre-push hooks enforce them and would only reject your commit after you finish. Only the slow suites are left to CI. State in your final message what you ran and what it reported."
)


def log(msg: str) -> None:
    print(msg, flush=True)


def _run(args: list[str], cwd: Path | None = None, env: dict | None = None, timeout: int | None = None) -> subprocess.CompletedProcess:
    return run_bounded(args, cwd=cwd, env=env, timeout=timeout)


def checkout_pr_branch(repo_full_name: str, head_ref: str) -> Path:
    """Clones repo_full_name and checks out head_ref as a REAL local branch tracking
    origin -- unlike dispatch.checkout_pr's detached-SHA checkout, a fix must be
    committed and pushed back to this exact branch, which needs a real branch checkout.

    On any failure during checkout itself, cleans up its own partially-created tempdir
    before re-raising -- see dispatch.checkout_pr's docstring for why (many abandoned
    tempdirs accumulated, same gap present identically in every checkout_* function here).
    """
    env = env_for(repo_full_name)
    workdir = make_fleet_dir("builder-")
    try:
        clone = _run(["gh", "repo", "clone", repo_full_name, str(workdir)], env=env)
        if clone.returncode != 0:
            raise RuntimeError(f"checkout_pr_branch: clone failed: {clone.stderr}")
        fetch = _run(["git", "fetch", "origin", head_ref], cwd=workdir, env=env)
        if fetch.returncode != 0:
            raise RuntimeError(f"checkout_pr_branch: fetch of {head_ref} failed: {fetch.stderr}")
        checkout = _run(["git", "checkout", "-B", head_ref, "--track", f"origin/{head_ref}"], cwd=workdir, env=env)
        if checkout.returncode != 0:
            raise RuntimeError(f"checkout_pr_branch: checkout of {head_ref} failed: {checkout.stderr}")
        return workdir
    except Exception:
        cleanup(workdir)
        raise


@with_safety_rule
def build_fix_brief(pr_title: str, findings: str, workdir: Path, install_status: str = "", owner_comments_text: str = "") -> str:
    status_line = f"\n\nDependency install status: {install_status}" if install_status else ""
    return (
        f"The repository to fix is checked out at: {workdir}\n\n"
        f'This PR claims: "{pr_title}". It has been blocked from merging -- a comment on '
        f"the PR, verbatim, explains why:\n\n{findings}\n\n"
        "Fix exactly what this describes -- nothing more. Do not refactor, do not touch "
        "code it doesn't mention, do not commit or push (a separate step does that)."
        f"{GATE_BRIEF}"
        f"{OOS_BRIEF}{PRECONDITION_BRIEF}"
        f"{status_line}"
        f"{owner_comments_text}"
    )


@with_safety_rule
def build_retry_brief(pr_title: str, findings: str, workdir: Path, failure_detail: str, install_status: str = "", owner_comments_text: str = "") -> str:
    """Same spec as build_fix_brief(), plus the previous attempt's own failure -- verbatim,
    not re-summarised, same discipline implement.build_retry_brief() already uses. The
    workdir already carries whatever the first attempt committed (a failed push still
    leaves a real local commit behind), so this is a genuine second pass on top of real
    prior work, not a blind retry.
    """
    status_line = f"\n\nDependency install status: {install_status}" if install_status else ""
    return (
        f"The repository to fix is checked out at: {workdir}\n\n"
        f'This PR claims: "{pr_title}". It has been blocked from merging -- a comment on '
        f"the PR, verbatim, explains why:\n\n{findings}\n\n"
        f"You already attempted this fix once. That attempt failed:\n\n{failure_detail}\n\n"
        "Fix whatever caused that failure and finish fixing exactly what the findings "
        "above describe -- nothing more. Do not refactor, do not touch code they don't "
        "mention, do not commit or push (a separate step does that)."
        f"{GATE_BRIEF}"
        f"{OOS_BRIEF}{PRECONDITION_BRIEF}"
        f"{status_line}"
        f"{owner_comments_text}"
    )


def run_fix(workdir: Path, brief: str, repo_full_name: str) -> tuple[str | None, str]:
    """Runs consumer/runner/ (builder) and bin/extract_verdict.py build from ORCHESTRATOR_HOME,
    exactly as run_prosecution()/run_closure_check() do for their own agents -- with the
    correct GH_TOKEN for repo_full_name's owner in its environment.
    """
    output_path = agent_output_path("builder")
    agent_timeout = agent_timeout_for(repo_full_name)
    try:
        try:
            run = _run(
                [sys.executable, "-m", "consumer.runner", "builder", brief, str(output_path), str(workdir)],
                cwd=ORCHESTRATOR_HOME,
                env=harden_agent_env(dict(env_for(repo_full_name)), repo_full_name),
                timeout=agent_timeout,
            )
        except subprocess.TimeoutExpired as e:
            log(f"build: builder {kill_reason(e, agent_timeout)}; not retrying")
            return None, killed("builder", e)
        if run.returncode != 0 or not output_path.exists():
            return None, "(the builder produced no output at all)"

        full_text = read_result_text(output_path)

        extract = _run(
            ["python3", str(ORCHESTRATOR_HOME / "bin" / "extract_verdict.py"), "build", str(output_path)],
            cwd=ORCHESTRATOR_HOME,
        )
        if extract.returncode != 0:
            return None, full_text
        return extract.stdout.strip(), full_text
    finally:
        cleanup(output_path.parent)


def commit_and_push(workdir: Path, head_ref: str, repo_full_name: str) -> tuple[bool, str]:
    """Runs the commit and push (and the repo's pre-push gate) with TMPDIR and the tool caches redirected
    under the work root, so pytest/node/tsx scratch never lands in shared /tmp."""
    with agent_tmp_env(env_for(repo_full_name)) as env:
        return _commit_and_push(workdir, head_ref, repo_full_name, env)


def _commit_and_push(workdir: Path, head_ref: str, repo_full_name: str, env: dict) -> tuple[bool, str]:
    """The deterministic act the builder itself never performs. Refuses to commit an
    empty diff -- a FIXED verdict with nothing actually changed on disk is not a real fix,
    whatever the agent claimed. Returns (success, reason) -- same shape as
    rebase.finish_merge_and_push -- so a caller can state WHY a push failed (e.g. a
    pre-push hook's real stderr) rather than a bare, undiagnosable False. Found the need
    for this live: a push blocked by a repo's own pre-push verify hook produced a
    needs-human comment with zero detail on what the hook actually objected to.
    """
    add = _run(["git", "add", "-A"], cwd=workdir, env=env)
    if add.returncode != 0:
        return False, f"git add failed: {process_failure_detail(add)}"
    status = _run(["git", "status", "--porcelain", "--", ".", ":(exclude,glob)**/.fleet-dispatch.json"], cwd=workdir, env=env)
    if not status.stdout.strip():
        return False, "no real diff to commit"
    untrack_dispatch_status(_run, workdir, env)
    commit_args = ["git", "commit", "-m", "fix: address prosecutor findings\n\nCo-Authored-By: Claude Sonnet 5 <noreply@anthropic.com>"]
    commit = _run(commit_args, cwd=workdir, env=env)
    if commit.returncode != 0 and is_npx_rename_fault(commit_failure_detail(commit)):
        commit = _run(commit_args, cwd=workdir, env=env)  # an npx rename race in the hook: once more, never a decision
    if commit.returncode != 0:
        return False, f"git commit failed: {commit_failure_detail(commit)}"
    push_environment, pg_failure = push_env(workdir, env)
    if pg_failure:
        return False, f"git push failed: {pg_failure}"
    push = _run(["git", "push", "origin", f"HEAD:{head_ref}"], cwd=workdir, env=push_environment)
    if push.returncode != 0:
        return False, f"git push failed: {push_failure_detail(push)}"
    return True, "pushed"


def _could_not_fix(repo_full_name: str, pr_number: int, detail: str) -> None:
    """COULD_NOT_FIX: the fleet tried and made no progress, so the PR goes to `needs-human` (escalate.fail,
    through the route)."""
    apply_route("builder", "COULD_NOT_FIX", repo_full_name, pr_number,
                cause=(detail.strip().splitlines() or ["builder could not fix"])[0], detail=detail)


UPDATE_TRIES = 15
NO_DIFF = "no real diff to commit"


def _workdir_has_no_diff(workdir: Path, repo_full_name: str) -> bool:
    """True only when the checkout is readable and holds no change but the fleet's own status files."""
    try:
        status = _run(["git", "status", "--porcelain", "--", ".", ":(exclude,glob)**/.fleet-dispatch.json"],
                      cwd=workdir, env=env_for(repo_full_name))
        return status.returncode == 0 and not (status.stdout or "").strip()
    except Exception:  # noqa: BLE001 -- unreadable: not known to be a no-diff
        return False


def recover_no_diff(repo_full_name: str, pr_number: int) -> str | None:
    """The builder found nothing to change: a flaky or environment failure, or one already fixed on the base. Neither
    needs a person. A PR behind its base is updated from it; otherwise a failed check still on its first run at this
    head is re-run, and the PR waits on the result. Returns what was done, or None when neither applies (the same
    head's check already failed again, or nothing could be started): the PR then goes to `needs-human`. Never raises."""
    from consumer import decide  # lazy: decide imports this module

    try:
        head = decide.current_head_sha(repo_full_name, pr_number) or ""
        if decide.behind_base(repo_full_name, pr_number):
            if decide.update_branch(repo_full_name, pr_number):
                new = decide.head_after_update(repo_full_name, pr_number, head, tries=UPDATE_TRIES) or head
                decide.wait_for_checks(repo_full_name, pr_number, new,
                                       "builder made no change: updated the branch from its base")
                return f"no diff: updated from base ({head[:8]} -> {str(new)[:8]}), awaiting its checks"
            log(f"build: {repo_full_name}#{pr_number} is behind its base and could not be updated")
        details = [d for d in decide.failed_check_details(repo_full_name, pr_number) if d.get("runner_lost") is None]
        fresh = decide.first_run_failures(details, [d["name"] for d in details])
        jobs = list(dict.fromkeys((d.get("run_id"), d["job_id"]) for d in details
                                  if d["name"] in fresh and d.get("job_id")))
        if jobs and head and decide.rerun_jobs(repo_full_name, jobs):
            decide.wait_for_checks(repo_full_name, pr_number, head,
                                   f"builder made no change: re-ran {len(jobs)} failed job(s)")
            return f"no diff: re-ran {', '.join(fresh)}, awaiting its checks"
    except Exception as e:  # noqa: BLE001 -- falls through to needs-human
        log(f"build: could not recover {repo_full_name}#{pr_number} from a no-diff builder run: {e!r}")
    return None


def update_from_base(repo_full_name: str, pr_number: int) -> None:
    """CI judges the PR merged with its base, so the builder must see the base too: a branch behind it is updated
    from it (GitHub's update-branch, as the merge order does) before the builder's checkout. Otherwise CI can fail on two
    alembic heads from a base migration the builder's checkout did not have, so its fix
    failed the pre-push gate and its retry reverted it. A failed update (a conflict) leaves the branch as it is.
    Never raises."""
    from consumer import decide  # lazy: decide imports this module

    try:
        if not decide.behind_base(repo_full_name, pr_number):
            return
        old = decide.current_head_sha(repo_full_name, pr_number) or ""
        if not decide.update_branch(repo_full_name, pr_number):
            log(f"build: {repo_full_name}#{pr_number} is behind its base and could not be updated, fixing it as it is")
            return
        new = decide.head_after_update(repo_full_name, pr_number, old, tries=UPDATE_TRIES)
        log(f"build: {repo_full_name}#{pr_number} was behind its base, updated from it ({old[:8]} -> {str(new)[:8]}) "
            "before the builder's checkout")
    except Exception as e:  # noqa: BLE001 -- the builder still runs on the branch as it is
        log(f"build: could not update {repo_full_name}#{pr_number} from its base: {e!r}")


def fix_broken_pr(repo_full_name: str, pr_number: int, head_ref: str, pr_title: str, findings: str, result: dict | None = None) -> str:
    """The whole pipeline: find why the PR needs a fix, dispatch a builder scoped to
    exactly that, commit and push only on a genuine FIXED verdict with a real diff.
    Pushing changes the PR's head SHA, which the existing webhook already reacts to as an
    ordinary `synchronize` event -- the normal prosecute-then-decide loop re-checks the
    fix automatically; this function never merges anything itself.

    Gets exactly MAX_ATTEMPTS tries before giving up: a builder can report FIXED but the push failed on a transient CI
    condition (a mass CLI test failure that a fresh clone, moments later, did not
    reproduce), with zero chance to self-correct. Mirrors implement.implement_issue()'s
    own retry exactly: the retry re-dispatches the SAME builder in the SAME workdir, with
    the previous attempt's own failure fed back verbatim -- not a blind repeat.
    """
    update_from_base(repo_full_name, pr_number)
    workdir = checkout_pr_branch(repo_full_name, head_ref)
    write_dispatch_status(workdir, repo_full_name, pr_number, "building")
    try:
        install_status = install_dependencies(workdir, env_for(repo_full_name), repo_full_name=repo_full_name)
        owner_comments_text = pr_owner_input_section(repo_full_name, pr_number)
        brief = build_fix_brief(pr_title, findings, workdir, install_status, owner_comments_text)

        for attempt in range(1, MAX_ATTEMPTS + 1):
            token, full_text = run_fix(workdir, brief, repo_full_name)

            route = ROUTES.get(("builder", token))

            if token == "BOUNDS_EXTENSION_NEEDED":
                from consumer.bounds_extension import route_pr
                return route_pr(repo_full_name, pr_number, full_text, post_comment, "builder")

            no_diff = False
            if route and route.success:
                pushed, reason = commit_and_push(workdir, head_ref, repo_full_name)
                if pushed:
                    apply_route("builder", token, repo_full_name, pr_number)
                    if result is not None:
                        result["fixed"] = True
                    suffix = " (after self-correcting once)" if attempt > 1 else ""
                    return f"FIXED: pushed, awaiting re-check{suffix}"
                from consumer.extensions import route_refused_pr

                routed = route_refused_pr(workdir, repo_full_name, pr_number, pr_title, "builder", reason,
                                          head_ref, context=findings)
                if routed:
                    return f"FIXED: refused by the template-ownership guard, {routed}"
                from consumer.extensions import wait_if_unpublished

                # npm ETARGET/notarget for @biffo/cli@X in a commit hook or push: a wait on the publish.
                if waited := wait_if_unpublished(repo_full_name, pr_number, reason):
                    return f"FIXED: {waited}"
                failure_detail = f"builder reported FIXED but committing/pushing the change failed: {reason}"
                no_diff = reason == NO_DIFF
            else:
                failure_detail = f"builder verdict: {token if token is not None else 'NONE'}\n\n{full_text}"
                no_diff = token == "COULD_NOT_FIX" and _workdir_has_no_diff(workdir, repo_full_name)

            if no_diff:
                recovered = recover_no_diff(repo_full_name, pr_number)
                if recovered:
                    return recovered
                # Failed again at the same head with nothing the builder can change: the person sees the real error.
                from consumer import decide

                if full_text and full_text not in failure_detail:
                    failure_detail = f"{failure_detail}\n\nBuilder's reasoning:\n{full_text}"
                logs = decide.ci_failure_brief(repo_full_name, pr_number)
                if logs:
                    failure_detail = f"{failure_detail}\n{logs}"
                _could_not_fix(repo_full_name, pr_number, failure_detail)
                return f"{failure_detail.splitlines()[0]}: not pushed, no diff and nothing to re-run"

            if attempt < MAX_ATTEMPTS:
                brief = build_retry_brief(pr_title, findings, workdir, failure_detail, install_status, owner_comments_text)
                continue

            _could_not_fix(repo_full_name, pr_number, failure_detail)
            return f"{failure_detail.splitlines()[0]}: not pushed, after {attempt} attempts"
    finally:
        cleanup(workdir)
