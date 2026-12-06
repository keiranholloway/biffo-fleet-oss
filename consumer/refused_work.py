"""Work a pre-push hook refused, or a killed run left unfinished, is kept; a refusal's failing tests are named.

An implementer's DONE whose push the repo's pre-push gate refuses used to lose both: the work directory was
deleted when the dispatch ended, and the output named no failing test (the hook prints a check's tail, and
`failing_identifiers()` knew only pytest and unittest). The next attempt started from nothing and carried nothing.

- `save()` writes the checkout's commits ahead of the default branch to a `git bundle` under the fleet state
  directory, keyed by repo and issue. Nothing is pushed and no gate is skipped.
- `restore()` is called by the next attempt's checkout; `delete()` when a PR opens or the issue closes.
- A run that ends without a verdict (killed at its time limit, say) leaves its work unfinished in the checkout.
  `after_run()` marks the checkout, so unfinished_note() tells the next run there, and saves the work (uncommitted
  changes too) to the same bundle. Without this the retry was not told whose the changes were, and the second kill
  deleted them, so the next dispatch started from nothing and ran out of time again.
- `name_failing_tests()` re-runs the failed check's own command in the checkout when the hook output names a
  check but no identifiers, bounded by the push timeout, and returns the identifiers from its full output.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from consumer import config, precondition
from consumer.dispatch import run_bounded


def log(msg: str) -> None:
    print(msg, flush=True)


def bundle_dir() -> Path:
    return Path(os.environ.get("FLEET_STATE_DIR") or config.get().state_dir) / "refused-work"


def bundle_path(repo: str, issue_number: int) -> Path:
    return bundle_dir() / f"{repo.replace('/', '__')}#{issue_number}.bundle"


def save(workdir: Path, repo: str, issue_number: int, default_branch: str, env: dict | None = None) -> Path | None:
    """Bundles the commits ahead of `origin/<default_branch>`. None when there are none or git refuses."""
    try:
        ahead = run_bounded(["git", "rev-list", "--count", f"origin/{default_branch}..HEAD"], cwd=workdir, env=env)
        if ahead.returncode != 0 or not (ahead.stdout or "").strip().isdigit() or int(ahead.stdout.strip()) == 0:
            return None
        path = bundle_path(repo, issue_number)
        path.parent.mkdir(parents=True, exist_ok=True)
        made = run_bounded(["git", "bundle", "create", str(path), "HEAD", f"^origin/{default_branch}"],
                           cwd=workdir, env=env)
        if made.returncode != 0:
            log(f"refused_work: could not bundle {repo}#{issue_number}: {made.stderr}")
            return None
        return path
    except Exception as e:  # noqa: BLE001 -- keeping the work is best-effort, never a new failure
        log(f"refused_work: could not save the work of {repo}#{issue_number}: {e!r}")
        return None


# The subject of the throwaway commit that carries uncommitted changes through a bundle; restore() undoes it.
UNFINISHED_SUBJECT = "fleet: unfinished work of a run without a verdict"
# Inside .git, so it is never committed: the checkout holds the work of a run that reached no verdict.
UNFINISHED_MARKER = "fleet-unfinished"


def _git(workdir: Path, env: dict | None, *args: str) -> str:
    done = run_bounded(["git", *args], cwd=workdir, env=env)
    if done.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {done.stderr}")
    return (done.stdout or "").strip()


def _is_checkout(workdir: Path) -> bool:
    # Never let git search upwards: the commands below would then move some other repository's HEAD.
    return (Path(workdir) / ".git").is_dir()


def mark_unfinished(workdir: Path) -> None:
    if _is_checkout(workdir):
        (Path(workdir) / ".git" / UNFINISHED_MARKER).touch()


def after_run(workdir: Path, repo: str, number: int, base_branch: str, env: dict | None, cause: str | None) -> None:
    """Called after each run of an agent that writes in `workdir`. `cause` names why it reached no verdict (None: it
    reached one). Never raises."""
    try:
        if not _is_checkout(workdir):
            return
        if cause is None:
            (Path(workdir) / ".git" / UNFINISHED_MARKER).unlink(missing_ok=True)
            return
        mark_unfinished(workdir)
        save_unfinished(workdir, repo, number, base_branch, env)
    except Exception as e:  # noqa: BLE001 -- keeping the work is best-effort, never a new failure
        log(f"refused_work: could not keep the unfinished work of {repo}#{number}: {e!r}")


def save_unfinished(workdir: Path, repo: str, number: int, base_branch: str, env: dict | None = None) -> Path | None:
    """save() including the uncommitted changes. The checkout's HEAD and files are left as they were."""
    head = _git(workdir, env, "rev-parse", "HEAD")
    _git(workdir, env, "add", "-A")
    try:
        tree = _git(workdir, env, "write-tree")
        if tree != _git(workdir, env, "rev-parse", "HEAD^{tree}"):
            # commit-tree runs no hook: unfinished work need not pass one.
            commit = _git(workdir, env, "-c", "user.name=fleet", "-c", "user.email=fleet@localhost",
                          "commit-tree", tree, "-p", head, "-m", UNFINISHED_SUBJECT)
            _git(workdir, env, "reset", "-q", "--soft", commit)
        return save(workdir, repo, number, base_branch, env)
    finally:
        _git(workdir, env, "reset", "-q", head)


def unfinished_note(workdir: Path, timeout: int) -> str:
    """The brief section for a run in a checkout that holds unfinished work; "" otherwise."""
    if not (Path(workdir) / ".git" / UNFINISHED_MARKER).exists():
        return ""
    return ("\n\n## Unfinished work in this checkout\n\nAn earlier run of you on this task ended without a verdict "
            "(most likely killed at its time limit). Its changes are already in this checkout, uncommitted or as "
            "local commits (`git status`, `git diff HEAD`, `git log`). They are your own work and nothing else is "
            "writing here. Do not start again and do not redo what is there: check what is missing, finish it, and "
            f"end with your verdict line. This run is killed after {timeout} seconds.\n")


def restore(workdir: Path, repo: str, issue_number: int, branch: str, env: dict | None = None,
            only_onto_head: bool = False) -> bool:
    """Checks `branch` out at the saved work: its commits, and uncommitted changes as uncommitted again. True when it
    did; the checkout is left as it was otherwise. only_onto_head=True (a PR's branch) refuses work that was not
    built on the checkout's current HEAD, so commits pushed since are never dropped."""
    path = bundle_path(repo, issue_number)
    try:
        if not path.exists():
            return False
        fetched = run_bounded(["git", "fetch", str(path), "HEAD"], cwd=workdir, env=env)
        if fetched.returncode != 0:
            log(f"refused_work: could not read the saved work of {repo}#{issue_number}: {fetched.stderr}")
            return False
        if only_onto_head:
            built_on = run_bounded(["git", "merge-base", "--is-ancestor", "HEAD", "FETCH_HEAD"], cwd=workdir, env=env)
            if built_on.returncode != 0:
                if built_on.returncode != 1:  # not "not built on it": the saved work is kept for a later run
                    log(f"refused_work: could not read whether the saved work of {repo}#{issue_number} is built on "
                        f"HEAD (git exit {built_on.returncode}): not restored")
                return False
        out = run_bounded(["git", "checkout", "-B", branch, "FETCH_HEAD"], cwd=workdir, env=env)
        if out.returncode != 0:
            return False
        subject = run_bounded(["git", "log", "-1", "--format=%s"], cwd=workdir, env=env)
        if (subject.stdout or "").strip() == UNFINISHED_SUBJECT:
            _git(workdir, env, "reset", "-q", "HEAD~1")
            mark_unfinished(workdir)
        return True
    except Exception as e:  # noqa: BLE001
        log(f"refused_work: could not restore the work of {repo}#{issue_number}: {e!r}")
        return False


def exists(repo: str, issue_number: int) -> bool:
    return bundle_path(repo, issue_number).exists()


def delete(repo: str, issue_number: int) -> None:
    try:
        bundle_path(repo, issue_number).unlink(missing_ok=True)
    except OSError as e:
        log(f"refused_work: could not delete the saved work of {repo}#{issue_number}: {e!r}")


# ------------------------------------------------------------------ naming the failing tests

_CHECK_LINE = re.compile(
    r"^\s*(?:✗|✖|×|\[FAILED\]|FAILED:?|FAIL:?|error:?)\s+(?:check\s+)?[`'\"]?([A-Za-z][\w:-]*)[`'\"]?\s*$",
    re.IGNORECASE | re.MULTILINE)
_CHECK_LABEL = re.compile(r"^\s*(?:check|failed check)s?:\s*[`'\"]?([A-Za-z][\w:-]*)[`'\"]?\s*$",
                          re.IGNORECASE | re.MULTILINE)
_PACKAGE = re.compile(r"(@[\w.-]+/[\w.-]+)")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_KNOWN_CHECKS = ("test", "tests", "typecheck", "lint", "build")


def failed_check(output: str) -> str | None:
    """The name of the check the hook output says failed (`test`), or None."""
    text = _ANSI.sub("", output or "")
    for rx in (_CHECK_LINE, _CHECK_LABEL):
        for m in rx.finditer(text):
            name = m.group(1).lower()
            if name in _KNOWN_CHECKS:
                return "test" if name == "tests" else name
    return None


def check_command(workdir: Path, check: str, output: str) -> list[str] | None:
    """The command that runs `check` alone in the checkout, or None when it cannot be told.
    A package the hook output names (`@biffo/cli`) is run through `pnpm --filter`."""
    if (workdir / "package.json").exists():
        pkg = _PACKAGE.search(_ANSI.sub("", output or ""))
        return ["pnpm", *(["--filter", pkg.group(1)] if pkg else []), "run", check]
    if check == "test" and (workdir / "scripts" / "test.sh").exists():
        return ["bash", "scripts/test.sh"]
    return None


def name_failing_tests(workdir: Path, hook_output: str, timeout: int, env: dict | None = None) -> list[str]:
    """The failing identifiers for a refusal whose output names none: the hook output's own when it has them,
    else those in the full output of one re-run of the failed check. [] when nothing could be named."""
    ids = precondition.failing_identifiers(hook_output)
    if ids:
        return ids
    check = failed_check(hook_output)
    cmd = check_command(workdir, check, hook_output) if check else None
    if not cmd:
        return []
    try:
        res = run_bounded(cmd, cwd=workdir, env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        log(f"refused_work: re-run of `{' '.join(cmd)}` timed out after {timeout}s")
        return []
    except Exception as e:  # noqa: BLE001
        log(f"refused_work: re-run of `{' '.join(cmd)}` failed to start: {e!r}")
        return []
    return precondition.failing_identifiers(_ANSI.sub("", f"{res.stdout or ''}\n{res.stderr or ''}"))
