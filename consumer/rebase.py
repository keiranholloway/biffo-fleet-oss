"""Given a PR with a real git merge conflict against its base, dispatch a rebaser to
resolve it, then finish the merge and push -- but only after independently confirming no
conflict marker survives anywhere in the checkout, regardless of what the agent claimed.
This is the highest-judgment, highest-blast-radius step in the pipeline (deciding which
side of a real conflict is correct), so the result is verified mechanically, not taken on
the agent's word -- same "the agent's only job is to reach a conclusion; a separate
deterministic step acts on it" discipline as every other agent here, with one extra hard
check only this one needs: read every conflicted file for git's conflict-marker lines
themselves before ever committing.

Deliberately narrow: resolves the one conflict decide() named (a PR WORKING under its
lease) on an EXISTING PR. Wired into the automatic pipeline (poll.py, right after decide()), same as
consumer/build.py -- an accepted, unmitigated risk: this agent's own resource usage is
not capped either, and it is the highest-judgment agent here on top of that.
"""
from __future__ import annotations

import sys
import re
import subprocess
import tempfile
from pathlib import Path

from consumer import budget, no_verdict, pool, refused_work, self_deploy
from consumer.environment_brief import with_safety_rule
from consumer.extensions import push_env
from consumer.build import fix_broken_pr
from consumer.out_of_scope import OOS_BRIEF
from consumer.precondition import BRIEF as PRECONDITION_BRIEF
from consumer.reads import COULD_NOT_READ
from consumer.routes import ROUTES, apply_route, finish_route
from consumer.transition import Item
from consumer.credentials import harden_agent_env, env_for
from consumer.tmp_hygiene import make_fleet_dir, agent_tmp_env
from consumer.dispatch import untrack_dispatch_status, AGENT_TIMEOUT_SECONDS, agent_timeout_for, ORCHESTRATOR_HOME, run_bounded, killed, kill_reason, agent_output_path, cleanup, install_dependencies, post_comment, pr_owner_input_section, commit_failure_detail, process_failure_detail, push_failure_detail, read_result_text, write_dispatch_status, step_failed, PUSH_SETUP_FAILED

# The lines git writes: an opener, closer or diff3 base line starts with its seven characters followed by a space or
# the line end; the separator is the whole line. Matching the text anywhere refused every file holding a "-- =====" SQL
# banner in a string (a real PR).
_EDGE_MARKER = re.compile(r"^(<{7}|>{7}|\|{7})( |$)")
_SEPARATOR = "======="


def log(msg: str) -> None:
    print(msg, flush=True)


def _run(args: list[str], cwd: Path | None = None, env: dict | None = None, timeout: int | None = None) -> subprocess.CompletedProcess:
    return run_bounded(args, cwd=cwd, env=env, timeout=timeout)


def checkout_and_start_merge(repo_full_name: str, head_ref: str, base_ref: str) -> tuple[Path, bool]:
    """Clones repo_full_name, checks out head_ref as a real branch, and attempts to merge
    base_ref into it. Returns (workdir, has_real_conflict) -- has_real_conflict is False
    when the merge actually succeeds cleanly (the base moved past whatever caused the
    original conflict), in which case there is nothing for the rebaser to do at all.

    On any failure during checkout itself, cleans up its own partially-created tempdir
    before re-raising -- see dispatch.checkout_pr's docstring for why (many abandoned
    tempdirs accumulated, same gap present identically in every checkout_* function here).
    """
    env = env_for(repo_full_name)
    workdir = make_fleet_dir("rebaser-")
    try:
        clone = _run(["gh", "repo", "clone", repo_full_name, str(workdir)], env=env)
        if clone.returncode != 0:
            raise RuntimeError(f"checkout_and_start_merge: clone failed: {clone.stderr}")
        fetch_head = _run(["git", "fetch", "origin", head_ref], cwd=workdir, env=env)
        if fetch_head.returncode != 0:
            raise RuntimeError(f"checkout_and_start_merge: fetch of {head_ref} failed: {fetch_head.stderr}")
        checkout = _run(["git", "checkout", "-B", head_ref, "--track", f"origin/{head_ref}"], cwd=workdir, env=env)
        if checkout.returncode != 0:
            raise RuntimeError(f"checkout_and_start_merge: checkout of {head_ref} failed: {checkout.stderr}")
        fetch_base = _run(["git", "fetch", "origin", base_ref], cwd=workdir, env=env)
        if fetch_base.returncode != 0:
            raise RuntimeError(f"checkout_and_start_merge: fetch of {base_ref} failed: {fetch_base.stderr}")
        merge = _run(["git", "merge", "--no-commit", "--no-ff", f"origin/{base_ref}"], cwd=workdir, env=env)
        # A clean merge (exit 0) means no conflict exists any more -- nothing to resolve.
        if merge.returncode == 0:
            return workdir, False
        # A failed merge is a conflict only when git lists unmerged files. A merge that failed for another reason
        # (unrelated histories, a hook, an unreadable index) is a failure, as a failed checkout is: raised, so the
        # rebaser is never dispatched over a tree with nothing to resolve.
        unmerged = list_conflicted_files(workdir)
        if unmerged is COULD_NOT_READ:
            raise RuntimeError(f"checkout_and_start_merge: merge of {base_ref} failed and its unmerged files could "
                               f"not be listed: {merge.stderr}")
        if not unmerged:
            raise RuntimeError(f"checkout_and_start_merge: merge of {base_ref} failed with no unmerged files, so "
                               f"not a conflict: {merge.stderr or merge.stdout}")
        return workdir, True
    except Exception:
        cleanup(workdir)
        raise


def list_conflicted_files(workdir: Path):
    """The merge's unmerged files ([] when git lists none). COULD_NOT_READ when git failed: never "no conflict"."""
    result = _run(["git", "diff", "--name-only", "--diff-filter=U"], cwd=workdir)
    if result.returncode != 0:
        return COULD_NOT_READ
    return [line for line in result.stdout.splitlines() if line.strip()]


@with_safety_rule
def build_rebase_brief(pr_title: str, conflicted_files: list[str], workdir: Path, install_status: str = "",
                       owner_comments_text: str = "") -> str:
    files_list = "\n".join(f"- {f}" for f in conflicted_files)
    status_line = f"\n\nDependency install status: {install_status}" if install_status else ""
    return (
        f"The repository to resolve is checked out at: {workdir}, mid-merge with real "
        f"conflict markers.\n\n"
        f'This PR claims: "{pr_title}".\n\n'
        f"Conflicted files (resolve exactly these, nothing else):\n{files_list}\n\n"
        "Resolve every conflict marker in these files, preserving both sides' real "
        "intent where possible. Do not commit or push (a separate step does that)."
        f"{owner_comments_text}"
        f"{OOS_BRIEF}{PRECONDITION_BRIEF}"
        f"{status_line}"
    )


def run_rebase(workdir: Path, brief: str, repo_full_name: str, timeout: int | None = None,
               result: dict | None = None) -> tuple[str | None, str]:
    """Runs consumer/runner/ (rebaser) and bin/extract_verdict.py rebase from ORCHESTRATOR_HOME,
    exactly as run_fix()/run_closure_check() do for their own agents -- with the correct
    GH_TOKEN for repo_full_name's owner in its environment. `timeout` overrides the repo's wall-clock cap; with no
    token, result["cause"] names why (one of no_verdict.CAUSES).
    """
    result = {} if result is None else result
    timeout = timeout or agent_timeout_for(repo_full_name)
    output_path = agent_output_path("rebaser")
    try:
        try:
            run = _run(
                [sys.executable, "-m", "consumer.runner", "rebaser", brief, str(output_path), str(workdir)],
                cwd=ORCHESTRATOR_HOME,
                env=harden_agent_env(dict(env_for(repo_full_name)), repo_full_name),
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as e:
            log(f"rebase: rebaser {kill_reason(e, timeout)}")
            result["cause"] = no_verdict.cause_of_kill(e)
            return None, killed("rebaser", e)
        if run.returncode != 0 or not output_path.exists():
            result["cause"] = no_verdict.NO_OUTPUT
            return None, "(the rebaser produced no output at all)"

        full_text = read_result_text(output_path)

        extract = _run(
            ["python3", str(ORCHESTRATOR_HOME / "bin" / "extract_verdict.py"), "rebase", str(output_path)],
            cwd=ORCHESTRATOR_HOME,
        )
        if extract.returncode != 0:
            result["cause"] = no_verdict.NO_VERDICT_LINE
            return None, full_text
        return extract.stdout.strip(), full_text
    finally:
        cleanup(output_path.parent)


def remaining_marker_lines(workdir: Path, conflicted_files: list[str]) -> list[str]:
    """The conflict-marker lines left in the files the rebaser was asked to resolve, as "file:line: text". A
    separator line counts only in a file that also holds an opener or closer: alone it is ordinary text (a
    Markdown underline)."""
    found = []
    for f in conflicted_files:
        path = Path(workdir) / f
        if not path.exists():
            continue
        lines = path.read_text(errors="replace").splitlines()
        edges = [i for i, line in enumerate(lines) if _EDGE_MARKER.match(line)]
        if not edges:
            continue
        found += [f"{f}:{i + 1}: {line}" for i, line in enumerate(lines)
                  if i in edges or line == _SEPARATOR]
    return found


def find_remaining_conflict_markers(workdir: Path, conflicted_files: list[str]) -> list[str]:
    """The hard safety check this whole module exists for: read every file the rebaser was
    asked to resolve for git's marker lines themselves, regardless of what verdict it
    reported. Returns the files that STILL contain a marker -- empty means genuinely clear.
    """
    left = {line.split(":", 1)[0] for line in remaining_marker_lines(workdir, conflicted_files)}
    return [f for f in conflicted_files if f in left]


@with_safety_rule
def build_markers_left_brief(pr_title: str, marker_lines: list[str], workdir: Path) -> str:
    listed = "\n".join(f"- {line}" for line in marker_lines)
    return (
        f"The repository is checked out at: {workdir}, mid-merge. A previous pass resolved its conflicts "
        f"but left these conflict-marker lines:\n{listed}\n\n"
        f'This PR claims: "{pr_title}".\n\n'
        "Finish resolving the conflict around each of these lines, preserving both sides' real intent "
        "where possible, so that no conflict-marker line remains. Change nothing else. Do not commit or "
        "push (a separate step does that)."
    )


def finish_merge_and_push(workdir: Path, conflicted_files: list[str], head_ref: str, repo_full_name: str) -> tuple[bool, str]:
    """Runs the commit and push (and the repo's pre-push gate) with TMPDIR and the tool caches redirected
    under the work root, so pytest/node/tsx scratch never lands in shared /tmp."""
    remaining = find_remaining_conflict_markers(workdir, conflicted_files)
    if remaining:
        return False, f"conflict markers still present in: {', '.join(remaining)}"

    with agent_tmp_env(env_for(repo_full_name)) as env:
        return _finish_merge_and_push(workdir, conflicted_files, head_ref, repo_full_name, env)


def _finish_merge_and_push(workdir: Path, conflicted_files: list[str], head_ref: str, repo_full_name: str, env: dict) -> tuple[bool, str]:
    """Refuses to commit if ANY listed file still contains a literal conflict marker,
    regardless of the rebaser's own RESOLVED claim -- this is the one check in this whole
    pipeline that does not trust the agent's word at all, because a wrong resolution here
    can silently erase real work.
    """
    add = _run(["git", "add", "-A"], cwd=workdir, env=env)
    if add.returncode != 0:
        return False, f"git add failed: {process_failure_detail(add)}"
    untrack_dispatch_status(_run, workdir, env)
    commit = _run(
        # "chore:", not "merge:" -- "merge" may not be in
        # this repo's commitlint type-enum ([feat, fix, chore, docs, test, infra,
        # security, refactor, perf, ci]), so every automated conflict resolution here had
        # always failed to push. "chore" matches this repo's own convention for
        # mechanical, non-feature, non-fix housekeeping commits.
        ["git", "commit", "-m", "chore: resolve conflict via automated rebaser\n\nCo-Authored-By: Claude Sonnet 5 <noreply@anthropic.com>"],
        cwd=workdir,
        env=env,
    )
    if commit.returncode < 0 and self_deploy.restart_requested():  # killed by the restart's drain: not the work's failure
        pool.defer(f"{repo_full_name}: the rebaser's git commit was interrupted by a signal ({-commit.returncode})")
    if commit.returncode != 0:
        return False, f"git commit failed: {commit_failure_detail(commit)}"
    push_environment, pg_failure = push_env(workdir, env)
    if pg_failure:
        return False, f"{PUSH_SETUP_FAILED} {pg_failure}"
    push = _run(["git", "push", "origin", f"HEAD:{head_ref}"], cwd=workdir, env=push_environment)
    if push.returncode < 0 and self_deploy.restart_requested():  # killed by the restart's drain: not the work's failure
        pool.defer(f"{repo_full_name}: the rebaser's git push was interrupted by a signal ({-push.returncode})")
    if push.returncode != 0:
        return False, f"git push failed: {push_failure_detail(push)}"
    return True, "pushed"


def _could_not_resolve(repo_full_name: str, pr_number: int, detail: str) -> None:
    """COULD_NOT_RESOLVE: the fleet tried and made no progress, so the PR goes to `needs-human` (escalate.fail,
    through the route)."""
    apply_route("rebaser", "COULD_NOT_RESOLVE", repo_full_name, pr_number,
                cause=(detail.strip().splitlines() or ["rebaser could not resolve"])[0], detail=detail)


def _could_not_push(repo_full_name: str, pr_number: int, what: str, reason: str) -> None:
    """The fleet's own git step could not deliver a resolved merge: not the PR's scope or approach. A fault of the
    push itself (step_failed(): transport, a refused ref) is waited on as a fleet gap, as the implementer's is: nothing
    for the owner to decide. Otherwise `needs-human` with no options and no decider (escalate.step_fault())."""
    from consumer import precondition
    from consumer.escalate import step_fault

    detail = f"{what}: {reason}"
    if step_failed(reason) and precondition.resolve(Item(repo_full_name, pr_number, "pr"), "rebaser",
                                                    "COULD_NOT_RESOLVE", what, detail, repeated=True):
        finish_route("rebaser", "COULD_NOT_RESOLVE", repo_full_name, pr_number)
        return
    apply_route("rebaser", "COULD_NOT_RESOLVE", repo_full_name, pr_number, fault=step_fault(what, detail))


def _run_marking_work(workdir: Path, brief: str, repo_full_name: str, timeout: int, result: dict):
    """run_rebase(), told of any unfinished work in the checkout: its retry runs in the same half-resolved merge."""
    value = run_rebase(workdir, brief + refused_work.unfinished_note(workdir, timeout), repo_full_name,
                       timeout=timeout, result=result)
    if result.get("cause"):
        refused_work.mark_unfinished(workdir)
    return value


def resolve_conflict(repo_full_name: str, pr_number: int, head_ref: str, base_ref: str, pr_title: str) -> str:
    """The whole pipeline: attempt the merge, dispatch the rebaser only if a real conflict
    exists, and finish/push only on a genuine RESOLVED verdict AND an independent
    confirmation that no conflict marker survives. Pushing changes the PR's head SHA,
    which the existing webhook already reacts to as an ordinary synchronize event -- the
    normal prosecute-then-decide loop re-checks the resolved merge automatically; this
    function never merges the PR itself.
    """
    workdir, has_conflict = checkout_and_start_merge(repo_full_name, head_ref, base_ref)
    try:
        if not has_conflict:
            return "merge succeeded cleanly -- base already moved past the conflict, nothing to resolve"

        write_dispatch_status(workdir, repo_full_name, pr_number, "rebasing")
        conflicted_files = list_conflicted_files(workdir)
        if conflicted_files is COULD_NOT_READ or not conflicted_files:
            # Raised, as a failed checkout is (the handler counts it): the rebaser is never dispatched over a conflict
            # list it was not given, and nothing is committed or pushed.
            raise RuntimeError(f"resolve_conflict: {repo_full_name}#{pr_number}: the merge's unmerged files "
                               f"{'could not be listed' if conflicted_files is COULD_NOT_READ else 'are none'}")
        install_status = install_dependencies(workdir, env_for(repo_full_name), repo_full_name=repo_full_name,
                                              number=pr_number)
        from consumer.build import _head_of

        head = _head_of(repo_full_name, pr_number) or head_ref
        brief = build_rebase_brief(pr_title, conflicted_files, workdir, install_status,
                                   pr_owner_input_section(repo_full_name, pr_number))
        pr_item = Item(repo_full_name, pr_number, "pr")
        settled = no_verdict.settle(
            pr_item, "rebaser", head,
            lambda timeout, result: _run_marking_work(workdir, brief, repo_full_name, timeout, result))
        token, full_text = settled.value
        if settled.waiting:
            return settled.waiting

        if token == "BOUNDS_EXTENSION_NEEDED":
            from consumer.bounds_extension import route_pr
            return route_pr(repo_full_name, pr_number, full_text, post_comment, "rebaser")

        route = ROUTES.get(("rebaser", token))
        if not (route and route.success):
            # COULD_NOT_RESOLVE with no conflict marker left means the textual conflict
            # WAS resolved but the merged tree is broken (e.g. a circular import stopping
            # test collection). That is a code fix -- builder work, not a human decision.
            # Push the resolved merge so the builder has it, then hand the rebaser's own
            # reasoning over as the failure context. A genuine irreconcilable contradiction
            # (markers still present) goes to `needs-human`.
            if route and route.release and not find_remaining_conflict_markers(workdir, conflicted_files):
                pushed, reason = finish_merge_and_push(workdir, conflicted_files, head_ref, repo_full_name)
                if not pushed:
                    _could_not_push(repo_full_name, pr_number, "The resolved-but-broken tree could not be pushed", reason)
                    return f"COULD_NOT_RESOLVE: resolved-but-broken tree could not be pushed for the builder ({reason})"
                post_comment(
                    repo_full_name, pr_number,
                    f"Attempted an automatic conflict resolution; rebaser verdict: "
                    f"**{token if token is not None else 'NONE'}**.\n\n"
                    f"<details><summary>Full reasoning</summary>\n\n{full_text}\n\n</details>",
                )
                fix_outcome = fix_broken_pr(
                    repo_full_name, pr_number, head_ref, pr_title,
                    findings=(
                        "A merge of the base branch into this PR was resolved textually, but the "
                        "merged tree is broken. The rebaser's own reasoning:\n\n" + (full_text or "")
                    ),
                )
                return f"COULD_NOT_RESOLVE: resolved-but-broken tree pushed, builder dispatched: {fix_outcome}"
            _could_not_resolve(repo_full_name, pr_number, f"Rebaser verdict: {token if token is not None else 'NONE'}\n\n{full_text}")
            return f"{token if token is not None else 'NONE'}: not pushed"

        left = remaining_marker_lines(workdir, conflicted_files)
        if left:  # the rebaser stopped short: one more pass at exactly what is left, before it goes to `needs-human`
            log(f"rebase: {repo_full_name}#{pr_number} -- {len(left)} conflict-marker line(s) left, one more pass")
            again = build_markers_left_brief(pr_title, left, workdir)
            settled = no_verdict.settle(
                pr_item, "rebaser", head,
                lambda timeout, result: _run_marking_work(workdir, again, repo_full_name, timeout, result))
            token, full_text = settled.value
            if settled.waiting:
                return settled.waiting
            left = remaining_marker_lines(workdir, conflicted_files)
            if token != "RESOLVED" or left:
                found = "\n".join(left) or "(no marker lines left)"
                _could_not_resolve(repo_full_name, pr_number, (
                    f"The rebaser left conflict-marker lines and a second pass at them did not finish (verdict "
                    f"{token if token is not None else 'NONE'}):\n\n{found}\n\n{full_text}"))
                return "RESOLVED: conflict markers left after a second pass, not pushed, needs-human"

        pushed, reason = finish_merge_and_push(workdir, conflicted_files, head_ref, repo_full_name)
        if pushed:
            apply_route("rebaser", "RESOLVED", repo_full_name, pr_number)
            # Progress, not an attempt: a PR on a busy file is rebased again and again through no fault of its own.
            # The cap on consecutive rebases (merge_order.hold_at_rebase_cap) bounds it instead.
            budget.record_progress(repo_full_name, pr_number, "RESOLVED: pushed", agent="rebaser")
            return "RESOLVED: pushed, awaiting re-check"

        from consumer.extensions import route_refused_pr

        routed = route_refused_pr(workdir, repo_full_name, pr_number, pr_title, "rebaser", reason, head_ref,
                                  context=f"merge of {base_ref} into {head_ref}")
        if routed:
            return f"RESOLVED: refused by the template-ownership guard, {routed}"
        if step_failed(reason):
            _could_not_push(repo_full_name, pr_number, "The resolved merge could not be pushed", reason)
            return f"RESOLVED: {reason}, not pushed, needs-human"
        # Not pushed, so no new head and no event: without a state the PR would be left with nothing to move it
        # (e.g. a pre-commit guard refused the merge commit).
        _could_not_resolve(repo_full_name, pr_number, f"The rebaser resolved the conflict, but the merge was not "
                                                      f"pushed: {reason}")
        return f"RESOLVED: {reason}, not pushed, needs-human"
    finally:
        cleanup(workdir)
