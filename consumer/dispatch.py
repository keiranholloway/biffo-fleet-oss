"""Given a verified pull_request webhook event, run the prosecutor against it and post
the verdict back to the PR as a comment. Checkout, dispatch and extraction are each a
single subprocess call out to the scripts this repo already has and already proved
correct (consumer/runner/, bin/extract_verdict.py) -- this module's only job is
orchestration, not reimplementing any of that logic.
"""
from __future__ import annotations
from consumer.branding import PRODUCT_NAME

import sys
import json
import os
import re
import signal
import shutil
import subprocess
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

from consumer import config, could_not_run, fleet_events, missing_tool, pool, review_round, run_item, usage_limit
from consumer.environment_brief import with_safety_rule
from consumer.credentials import agent_env_for, env_for
from consumer.tmp_hygiene import agent_tmp_env, make_fleet_dir, remove_dir, is_npx_rename_fault
from consumer.environment_brief import build_environment_section
from consumer.issue_ref import find_referenced_issue
from consumer.owner_comments import owner_input
from consumer.pool import agent_slot, work_slot
from consumer.prosecutor_defects import dispatch_prosecutor_defects
from consumer.prosecutor_remaining_scope import dispatch_prosecutor_remaining_scope

# This orchestrator's own checkout -- where consumer/runner/, the prosecutor's agent
# definition, and its permission settings all live. Deliberately distinct from `workdir`
# below (the separately cloned repo actually under test): letting those two diverge is
# what makes prosecuting a repo OTHER than this one possible at all -- see
# .claude/agents/prosecutor.md's "Where the code actually lives".
ORCHESTRATOR_HOME = Path(__file__).resolve().parent.parent


# Wall-clock cap on every `claude -p` dispatch. Comfortably under the SQS queue's 1200s
# VisibilityTimeout even after install_dependencies()'s own 300s allowance plus
# checkout/comment overhead. On expiry the agent is killed and logged; a run without a
# verdict is routed by consumer/no_verdict.py.
AGENT_TIMEOUT_SECONDS = 600
# The ceiling for a run given more time: the SQS 1200s VisibilityTimeout minus
# install_dependencies()'s 300s allowance.
AGENT_TIMEOUT_CEILING_SECONDS = 900

# Per-repo override of the agent wall-clock cap, for repos whose own verification genuinely
# needs longer (a repo's gate can include a pg-test lane of up to 960s). Keyed by
# owner/repo; any repo not listed gets AGENT_TIMEOUT_SECONDS. Kept under the SQS 1200s
# VisibilityTimeout minus install_dependencies()'s 300s allowance -- never raise it globally.
AGENT_TIMEOUT_OVERRIDES = dict(config.get().agent_timeouts)  # [agents.timeouts] in the config


def agent_timeout_for(repo_full_name: str) -> int:
    return AGENT_TIMEOUT_OVERRIDES.get(repo_full_name, AGENT_TIMEOUT_SECONDS)


def log(msg: str) -> None:
    print(msg, flush=True)


def run_bounded(args: list[str], cwd: Path | None = None, env: dict | None = None, timeout: int | None = None) -> subprocess.CompletedProcess:
    """subprocess.run() semantics, except that on timeout the child's whole process group
    is SIGKILLed (the runner's `claude` is a grandchild subprocess.run alone would orphan),
    then subprocess.TimeoutExpired is raised for the caller to handle. An agent run (`python -m consumer.runner`)
    first takes an agent slot (pool.agent_slot()), so only agents are bounded by FLEET_MAX_CONCURRENCY, and runs in
    its own memory-capped scope (_run_bounded()): an OOM kill raises AgentMemoryExceeded, a TimeoutExpired. The end
    of every agent run is read for a usage limit (usage_limit.end_of_run()): such a run raises pool.UsageLimited. Any
    other run that ended is noted in the run journal (run_journal.record())."""
    if _is_agent_run(args):
        item, run_id = run_item.current(), run_item.new_run_id()  # the item this run is for, known here for certain
        with agent_slot(), agent_tmp_env(env) as agent_env:
            run_item.tag_env(agent_env, item, run_id)  # the runner's usage record carries them too
            run_item.tag_deadline(agent_env, timeout)  # set once the slot is held: the timeout starts below
            try:
                result = _run_bounded(args, cwd, agent_env, timeout)
            except subprocess.TimeoutExpired:
                _note_agent_run(args, fleet_events.INTERRUPTED, item, run_id)
                _end_of_agent_run(args)
                _journal_agent_run(args)
                raise
            try:
                _end_of_agent_run(args)
            except BaseException:  # pool.UsageLimited: the run was cut short by a pause
                _note_agent_run(args, fleet_events.INTERRUPTED, item, run_id)
                raise
            if result.returncode == 0:  # else the runner got no output at all: no run to note
                _journal_agent_run(args)
            _note_agent_run(args, _agent_run_outcome(args, result), item, run_id)
            return result
    if _runs_repo_hooks(args):
        # The poller itself has no TMPDIR, so a repo's pre-commit/pre-push gate (pytest basetemp, node/tsx compile
        # caches) wrote to shared /tmp. Give it the same per-run TMPDIR and shared bounded caches as an agent.
        with agent_tmp_env(env) as hook_env:
            return _run_bounded(args, cwd, hook_env, timeout)
    return _run_bounded(args, cwd, env, timeout)


def _end_of_agent_run(args: list[str]) -> None:
    if len(args) > 5 and args[1] == "-m":  # <python> -m <runner module> agent brief output dir
        usage_limit.end_of_run(args[5])


def _agent_run_outcome(args: list[str], result: subprocess.CompletedProcess) -> str:
    """How an agent run that ended is told in fleet-metrics.json: a verdict line in its output, or none."""
    if result.returncode != 0 or len(args) <= 5:
        return fleet_events.NO_VERDICT
    return fleet_events.verdict_outcome(args[5])


def _note_agent_run(args: list[str], outcome: str, item: tuple[str, int] | None = None, run_id: str | None = None) -> None:
    """Notes the run's outcome, its item and its run id in the fleet event log (consumer/fleet_events.py). Never
    raises."""
    try:
        if len(args) > 3 and args[1] == "-m":  # <python> -m <runner module> agent ...
            run_item.note_run(item, args[3], run_id or "")
            fleet_events.run(args[3], outcome, *(item or (None, None)), run_id=run_id)
    except Exception as e:  # noqa: BLE001 -- must never change how the run itself is handled
        log(f"dispatch: could not note the {outcome} run in the event log: {e!r}")


def _journal_agent_run(args: list[str]) -> None:
    from consumer import run_journal  # lazy: run_journal imports the runner

    if len(args) > 3 and args[1] == "-m":  # <python> -m <runner module> agent ...
        run_journal.record(args[3])


def _runs_repo_hooks(args: list[str]) -> bool:
    """`git commit` / `git push` (optionally after `-C dir` or `-c k=v`): they run the repo's own hooks."""
    if not args or args[0] != "git":
        return False
    rest = list(args[1:])
    while len(rest) >= 2 and rest[0] in ("-C", "-c"):
        rest = rest[2:]
    return bool(rest) and rest[0] in ("commit", "push")


def _is_agent_run(args: list[str]) -> bool:
    if len(args) > 3 and args[1:3] == ["-m", "consumer.runner"]:  # the single agent runner (consumer/runner/)
        return True
    return len(args) > 1 and args[0] == "sh" and "/bin/run_" in str(args[1]) and str(args[1]).endswith(".sh")


# Each agent runs in its own transient systemd user scope, capped at AGENT_MEMORY_MAX and stopped when the agent
# ends, so a runaway kills only its own agent and nothing it started outlives it. An unbounded
# pipeline in an agent (for example `yes y | cmd | tail`) can grow `tail` to many GB inside the poller's cgroup; the
# kernel OOM-killer then stops the poller unit and every agent's work is lost. Claude Code's background commands and
# `pg_ctl`'s postgres run in their own sessions, so killpg() alone left them running after their agent had gone.
# A hard cap only: MemoryHigh below it, with no swap, throttles a process indefinitely instead of killing it (seen on
# this host: a scope stalled between the two limits for minutes).
# Every scope sits in AGENT_SLICE, whose own MemoryMax (set on the host, ~/.config/systemd/user/fleet-agents.slice)
# caps all agents together: FLEET_MAX_CONCURRENCY=8 x 4G would be 32G on a 30G machine shared with the owner's
# sessions. A slice with no unit file is created with no limit, so the scopes still run.
AGENT_MEMORY_MAX = "4G"
AGENT_SLICE = "fleet-agents.slice"
_SCOPE_PROPERTIES = (f"--slice={AGENT_SLICE}", "-p", f"MemoryMax={AGENT_MEMORY_MAX}", "-p", "MemorySwapMax=0", "-p", "OOMPolicy=stop",
                     "-p", "TimeoutStopSec=10")
_BUS_ENV = ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
_scopes_available: bool | None = None


class AgentMemoryExceeded(subprocess.TimeoutExpired):
    """The agent's scope was OOM-killed at AGENT_MEMORY_MAX. A TimeoutExpired, so every agent call site's
    handling of a killed run applies; killed() words the outcome."""

    def __str__(self) -> str:
        return f"agent exceeded its {AGENT_MEMORY_MAX} memory cap and was killed"


def killed(agent: str, e: subprocess.TimeoutExpired) -> str:
    """The failure detail for an agent run that run_bounded() killed: its memory cap, or its wall-clock cap."""
    if isinstance(e, AgentMemoryExceeded):
        return f"(the {agent} exceeded its {AGENT_MEMORY_MAX} memory cap and was killed)"
    return f"(the {agent} timed out and was killed)"


def kill_reason(e: subprocess.TimeoutExpired, timeout) -> str:
    """killed() for a log line: why run_bounded() killed the agent."""
    if isinstance(e, AgentMemoryExceeded):
        return f"exceeded its {AGENT_MEMORY_MAX} memory cap -- killed"
    return f"timed out after {timeout}s -- killed"


def _bus_env(env: dict | None) -> dict:
    """`env` (or ours) plus the user-bus variables systemd-run needs, when the caller's env dropped them."""
    out = dict(os.environ if env is None else env)
    for key in _BUS_ENV:
        if key not in out and key in os.environ:
            out[key] = os.environ[key]
    return out


def _own_service() -> str | None:
    """The systemd service this poller runs in (from /proc/self/cgroup), so agent scopes stop with it."""
    try:
        path = Path("/proc/self/cgroup").read_text().strip().rsplit("/", 1)[-1]
    except OSError:
        return None
    return path if path.endswith(".service") else None


def _scopes_work() -> bool:
    """Whether a capped user scope can be started here, probed once per process. False (logged once) without
    systemd-run or a user bus, e.g. in tests or CI: agents then run unscoped, bounded by killpg() alone."""
    global _scopes_available
    if _scopes_available is None:
        probe = None
        if shutil.which("systemd-run"):
            try:
                probe = subprocess.run(["systemd-run", "--user", "--scope", "--quiet", *_SCOPE_PROPERTIES, "--", "true"],
                                       env=_bus_env(None), capture_output=True, text=True, timeout=30)
            except (OSError, subprocess.TimeoutExpired):
                probe = None
        _scopes_available = probe is not None and probe.returncode == 0
        if not _scopes_available:
            why = "no systemd-run" if probe is None else (probe.stderr or "").strip()[:200]
            log(f"dispatch: agents run without a memory-capped scope ({why})")
    return _scopes_available


def _scope_unit(args: list[str]) -> str:
    if len(args) > 3 and args[1] == "-m":  # python -m <runner module> <agent> ... (see _is_agent_run)
        kind = str(args[3])
    else:
        kind = Path(str(args[1])).stem.removeprefix("run_")
    return f"fleet-agent-{kind}-{uuid.uuid4().hex[:12]}"


def _systemctl(*args: str) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(["systemctl", "--user", *args], env=_bus_env(None), capture_output=True, text=True,
                              timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _end_scope(unit: str) -> bool:
    """Stops the agent's scope (killing whatever it left running) and clears it. True when it was OOM-killed."""
    shown = _systemctl("show", "-p", "Result", "--value", f"{unit}.scope")
    oom = shown is not None and shown.stdout.strip() == "oom-kill"
    _systemctl("stop", f"{unit}.scope")  # exit 5 (not loaded) when it already ended cleanly
    _systemctl("reset-failed", f"{unit}.scope")
    return oom


def _run_bounded(args, cwd, env, timeout) -> subprocess.CompletedProcess:
    unit = None
    if _is_agent_run(args) and _scopes_work():
        unit = _scope_unit(args)
        part_of = _own_service()
        scope = ["systemd-run", "--user", "--scope", "--quiet", f"--unit={unit}", *_SCOPE_PROPERTIES,
                 *(["-p", f"PartOf={part_of}"] if part_of else []), "--"]
        command, env = scope + list(args), _bus_env(env)
    else:
        command = args
    with subprocess.Popen(command, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, start_new_session=True) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.kill()
            proc.communicate()
            if unit is not None:
                _end_scope(unit)
            raise
    if unit is not None and _end_scope(unit):
        log(f"dispatch: {unit} exceeded its {AGENT_MEMORY_MAX} memory cap and was killed")
        raise AgentMemoryExceeded(args, timeout or 0, output=stdout, stderr=stderr)
    return subprocess.CompletedProcess(args, proc.returncode, stdout, stderr)


def _run(args: list[str], cwd: Path | None = None, env: dict | None = None, timeout: int | None = None) -> subprocess.CompletedProcess:
    return run_bounded(args, cwd=cwd, env=env, timeout=timeout)


_JS_MANIFESTS = ("pnpm-lock.yaml", "yarn.lock", "package-lock.json", "package.json")


def _has_js_manifest(d: Path) -> bool:
    return any((d / n).exists() for n in _JS_MANIFESTS)


def _ci_install_dirs(workdir: Path) -> list[Path]:
    """Directories named by a `working-directory` on a CI job/step that runs an install."""
    import re
    dirs: list[Path] = []
    wf_dir = workdir / ".github" / "workflows"
    try:
        files = sorted([*wf_dir.glob("*.yml"), *wf_dir.glob("*.yaml")])
    except OSError:
        return dirs
    install_re = re.compile(r"\b(pnpm|npm|yarn)\s+(install|ci|i)\b")
    wd_re = re.compile(r"^\s*(?:-\s*)?working-directory:\s*['\"]?([^'\"\s#]+)")
    for f in files:
        try:
            lines = f.read_text(errors="ignore").splitlines()
        except OSError:
            continue
        # Job-level defaults / step-level working-directory: the nearest preceding
        # working-directory at or before an install line, within the same file.
        current: str | None = None
        for line in lines:
            m = wd_re.match(line)
            if m:
                current = m.group(1)
            if install_re.search(line) and current:
                dirs.append(Path(current))
        # A working-directory may also follow the `run:` line within the same step.
        for i, line in enumerate(lines):
            if install_re.search(line):
                for nxt in lines[i + 1:i + 4]:
                    m = wd_re.match(nxt)
                    if m:
                        dirs.append(Path(m.group(1)))
                        break
    return dirs


def detect_install_dir(workdir: Path) -> Path:
    """Where CI installs the JS package: the root when it has a JS manifest, else the
    working-directory of a CI install job, else an apps/*/ package. Falls back to the root."""
    if _has_js_manifest(workdir):
        return workdir
    root = workdir.resolve()
    for rel in _ci_install_dirs(workdir):
        if rel.is_absolute() or ".." in rel.parts:
            continue
        cand = workdir / rel
        if cand.is_dir() and _has_js_manifest(cand) and cand.resolve().is_relative_to(root):
            return cand
    apps = workdir / "apps"
    if apps.is_dir():
        for sub in sorted(apps.iterdir()):
            if sub.is_dir() and (sub / "pnpm-lock.yaml").exists():
                return sub
        for sub in sorted(apps.iterdir()):
            if sub.is_dir() and _has_js_manifest(sub):
                return sub
    return workdir


def detect_install_command(workdir: Path) -> list[str] | None:
    """Picks the install command a real CI run for this repo would use, from whichever
    lockfile is actually present in detect_install_dir(). None for a repo with no
    package.json at all -- forcing an install there would just fail loudly for no reason.
    """
    workdir = detect_install_dir(workdir)
    if (workdir / "pnpm-lock.yaml").exists():
        return ["pnpm", "install", "--frozen-lockfile"]
    if (workdir / "yarn.lock").exists():
        return ["yarn", "install", "--frozen-lockfile"]
    if (workdir / "package-lock.json").exists():
        return ["npm", "ci"]
    if (workdir / "package.json").exists():
        return ["npm", "install"]
    return None


def _references_org_scope(workdir: Path, scope: str) -> bool:
    needle = f"@{scope}/"
    for name in ("package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock"):
        f = workdir / name
        try:
            if f.is_file() and needle in f.read_text(errors="ignore"):
                return True
        except OSError:
            continue
    return False


def configure_private_registry(workdir: Path, repo_full_name: str, env: dict | None) -> dict | None:
    """When the checkout's package.json/lockfile references a package scoped to the repo's
    owner (e.g. @org/ui), write a checkout-local .npmrc routing that scope to GitHub
    Packages with auth read from NODE_AUTH_TOKEN, set NODE_AUTH_TOKEN (from the owner's
    token) in the returned env, and exclude .npmrc via .git/info/exclude so it is never
    committed. Returns env unchanged when no org-scoped package is referenced.
    (Python: no private-index packages are used today, so no pip equivalent exists.)
    """
    from consumer.credentials import owner_of, set_node_auth_token
    owner = owner_of(repo_full_name)
    if not _references_org_scope(workdir, owner):
        return env
    (workdir / ".npmrc").write_text(
        f"@{owner}:registry=https://npm.pkg.github.com\n"
        "//npm.pkg.github.com/:_authToken=${NODE_AUTH_TOKEN}\n"
    )
    exclude = workdir / ".git" / "info" / "exclude"
    try:
        exclude.parent.mkdir(parents=True, exist_ok=True)
        existing = exclude.read_text() if exclude.exists() else ""
        if ".npmrc" not in existing.splitlines():
            with exclude.open("a") as fh:
                if existing and not existing.endswith("\n"):
                    fh.write("\n")
                fh.write(".npmrc\n")
    except OSError:
        pass
    new_env = dict(os.environ if env is None else env)
    set_node_auth_token(new_env, repo_full_name)
    return new_env


def install_dependencies(workdir: Path, env: dict | None = None, timeout: int = 300, repo_full_name: str | None = None,
                         number: int | None = None, output: list[str] | None = None) -> str:
    """Best-effort: an agent that can't run tests/typecheck can only ever report
    UNVERIFIED/COULD_NOT_COMPLETE, however correct its actual fix is -- agents have been
    blocked on nothing more than a missing `npm ci`. Never blocks the checkout on a failed install: a private-registry auth gap or a slow install degrades to "no
    deps installed" (the status quo before this existed), not a failed dispatch. The
    returned status is stated in the agent's own brief so it knows upfront whether it can
    trust test/typecheck output, rather than discovering a broken toolchain mid-task.

    The install holds one of the poller's FLEET_MAX_CONCURRENCY slots, like an agent: every caller installs before
    its agent starts, so without it N events would run N installs at once.

    Raises pool.AgentDeferred when no work may start (drain, usage pause, no disk headroom), and
    missing_tool.ToolMissing when the package manager itself is not installed: that is reported on
    `repo_full_name`#`number` and the work is deferred, as no run of it could use the repo's toolchain.

    `output`, when given, receives what a failed install printed.
    """
    command = detect_install_command(workdir)
    if command is None:
        return "no package manifest found -- install skipped"
    install_dir = detect_install_dir(workdir)
    if repo_full_name:
        try:
            env = configure_private_registry(workdir, repo_full_name, env)
        except Exception as e:
            print(f"install_dependencies: private registry setup failed: {e}", flush=True)
    try:
        # Per-run TMPDIR (removed afterwards) and the shared bounded caches, as for an agent run: otherwise the
        # install's temp files and a pnpm store on a /tmp checkout land in shared /tmp, unbounded.
        with work_slot(), agent_tmp_env(env) as install_env:
            result = _run(command, cwd=install_dir, env=install_env, timeout=timeout)
    except subprocess.TimeoutExpired:
        return f"`{' '.join(command)}` timed out after {timeout}s -- proceeding without installed deps"
    except FileNotFoundError as e:
        if not missing_tool.is_missing(e, command):
            raise
        missing_tool.stop(command, repo_full_name, number)
    if result.returncode != 0:
        if output is not None:
            output.append(f"{result.stdout}\n{result.stderr}")
        return f"`{' '.join(command)}` failed (exit {result.returncode}) -- proceeding without installed deps"
    return f"`{' '.join(command)}` succeeded"


def checkout_pr(repo_full_name: str, head_sha: str) -> Path:
    """Clones repo_full_name into a fresh temp directory and checks out head_sha.

    Caller owns cleanup on a SUCCESSFUL return (see cleanup() below). On any failure
    during checkout itself, this function cleans up its own partially-created tempdir
    before re-raising -- a caller's try/finally never starts until this function returns,
    so it can't be relied on to clean up a workdir that never made it back. Without this,
    empty, permanently abandoned tempdirs accumulate and exhaust the temp filesystem's inodes,
    across every checkout_* function in this pipeline.

    Every checkout gets its own directory, so concurrent dispatches for different PRs
    never collide. Uses the correct GH_TOKEN for this repo's owner
    (consumer/credentials.py) -- never the ambient process environment, which only ever
    worked by accident when every repo touched shared one owner.
    """
    env = env_for(repo_full_name)
    workdir = make_fleet_dir("prosecutor-")
    try:
        clone = _run(["gh", "repo", "clone", repo_full_name, str(workdir)], env=env)
        if clone.returncode != 0:
            raise RuntimeError(f"checkout_pr: clone failed: {clone.stderr}")
        fetch = _run(["git", "fetch", "origin", head_sha], cwd=workdir, env=env)
        if fetch.returncode != 0:
            raise RuntimeError(f"checkout_pr: fetch of {head_sha} failed: {fetch.stderr}")
        checkout = _run(["git", "checkout", "--quiet", head_sha], cwd=workdir, env=env)
        if checkout.returncode != 0:
            raise RuntimeError(f"checkout_pr: checkout of {head_sha} failed: {checkout.stderr}")
        return workdir
    except Exception:
        cleanup(workdir)
        raise


def process_failure_detail(result: subprocess.CompletedProcess) -> str:
    """Combines stdout and stderr for a failed subprocess into one detail string. Found
    the need for this live: a repo's own pre-push hook printed the actual failing check
    (e.g. "verify failed: <check>") to STDOUT and only its own generic wrapper message
    ("blocked by the local gate above") to stderr -- surfacing stderr alone silently
    dropped the one line that actually explains the failure.
    """
    return "\n".join(part.strip() for part in (result.stdout, result.stderr) if part and part.strip())


_PUSH_REF_STATUS = re.compile(r"^\s*!\s+\[(rejected|remote rejected)\]\s+(\S+ -> \S+)\s+\((.+)\)\s*$", re.M)


def push_failure_detail(result: subprocess.CompletedProcess) -> str:
    """A failed `git push`: git's own verdict first, then everything it and the pre-push hook printed. git writes
    the hook's output before its verdict, so the first line used to be the hook's banner whatever the cause:
    a non-fast-forward rejection (after a hook that PASSED) read "git push failed: verify -
    the checks CI runs, before the push"."""
    text = process_failure_detail(result)
    err = result.stderr or ""
    status = _PUSH_REF_STATUS.search(err)
    if status:
        kind, ref, why = status.groups()
        if why in ("non-fast-forward", "fetch first"):
            cause = f"rejected ({why}): {ref} -- the remote branch has commits this push does not have"
        elif why == "stale info":
            cause = f"rejected (stale info): {ref} -- the remote branch moved since it was read"
        else:
            cause = f"{kind} ({why}): {ref}"
    elif "failed to push some refs" in err and "fatal:" not in err:
        cause = "the repo's pre-push hook refused the push (its output follows)"
    else:
        return text
    return f"{cause}\n\n{text}"


_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_HOOK_PROGRESS = re.compile(r"^\s*\[(STARTED|COMPLETED|SKIPPED)\]")
_HOOK_VERDICT = re.compile(r"^\s*(✗|✖|×|\[FAILED\]|error\b|Error\b|fatal:|husky - )")


def commit_failure_detail(result: subprocess.CompletedProcess) -> str:
    """A failed `git commit`: the hook's verdict first, then the rest of what it printed, without lint-staged's
    progress lines or colour codes. lint-staged prints its progress before any other hook runs, so the first line
    used to be its banner whatever the cause: a rebaser commit rejected by the commit-msg
    hook's core-ownership guard ("✗ This change edits template-owned paths") after lint-staged had PASSED, read
    "git commit failed: [STARTED] Backing up original state..." -- and so did every stall cause built from it."""
    lines = [l.rstrip() for l in _ANSI.sub("", process_failure_detail(result)).splitlines()]
    lines = [l for l in lines if l.strip() and not _HOOK_PROGRESS.match(l)]
    verdict = [l for l in lines if _HOOK_VERDICT.match(l)]
    return "\n".join(verdict + [l for l in lines if l not in verdict]) or process_failure_detail(result)


# A commit or push site's failure reason that is the fleet's own git step or its environment failing, as opposed to a
# hook or a server rule refusing the change itself (step_failed()).
PUSH_SETUP_FAILED = "git push failed: the push environment could not be set up:"
GIT_STEP_FAILED = "git step failed:"
_STEP_PREFIXES = ("git add failed:", "git status failed:", "git rev-list failed:", "gh pr create failed:",
                  GIT_STEP_FAILED, PUSH_SETUP_FAILED)
# git's own reasons a commit cannot be made, whatever it holds
_COMMIT_FAULT = re.compile(r"^(Author identity unknown|(fatal|error): .*(Unable to create '.*\.lock'|"
                           r"unable to auto-detect email address|No space left on device))", re.MULTILINE)
_REF_REFUSAL = re.compile(r"(?:remote )?rejected \((.*?)\)(?::|$)")  # push_failure_detail()'s cause line
_CONTENT_REFUSAL = re.compile(r"declined|rule violation")  # a server hook or repository rule refused what was pushed
_TRANSPORT_FAULT = re.compile(r"^(fatal|error|ssh|send-pack|remote): .*(unable to access|"
                              r"Could not read from remote repository|Authentication failed|could not read Username|"
                              r"Could not resolve host|RPC failed|remote end hung up|unexpected disconnect|"
                              r"Connection (timed out|refused|reset)|Repository not found)", re.MULTILINE)


def step_failed(reason: str) -> bool:
    """A commit/push site's failure `reason` is a fault in the fleet's own git step or environment: never a question
    about the item's scope or approach (escalate.step_fault()). False when a commit hook, the pre-push hook or a server
    rule refused the change, and for a reason that says neither."""
    reason = reason or ""
    if reason.startswith(_STEP_PREFIXES):
        return True
    step, _, text = reason.partition(": ")
    if step not in ("git commit failed", "git push failed"):
        return False
    if is_npx_rename_fault(text):
        return True
    if step == "git commit failed":
        return bool(_COMMIT_FAULT.search(text))
    cause = (text.splitlines() or [""])[0]
    if cause.startswith("the repo's pre-push hook refused"):
        return False
    ref = _REF_REFUSAL.match(cause)
    if ref:  # a moved branch, a locked ref, a missing permission
        return not _CONTENT_REFUSAL.search(ref[1])
    return bool(_TRANSPORT_FAULT.search(text))


DISPATCH_STATUS_FILENAME = "fleet-dispatch.json"  # lives in <workdir>/.git/, never tracked


def untrack_dispatch_status(run, workdir: Path, env: dict | None) -> None:
    """Drops every tracked copy of the fleet's old .fleet-dispatch.json (root and vendored
    subdirectories) from the next commit. Shared by every fleet commit site; `run` is that
    module's own _run."""
    run(["git", "rm", "-q", "-r", "--cached", "--ignore-unmatch", "--", ":(glob)**/.fleet-dispatch.json"], cwd=workdir, env=env)


def write_dispatch_status(workdir: Path, repo_full_name: str, number: int | str | None, stage: str) -> None:
    """Records what this checkout is actually being used for, inside the checkout's own
    directory -- the one thing a watcher can find reliably, via the running
    `claude` process's own `--add-dir` flag (a real, named argument, not a guess).

    Replaces reverse-engineering repo/number/stage by regex-matching raw `ps` command
    lines. That approach breaks the moment a live agent's own
    prompt text happens to contain a substring an old regex reads as a dispatch
    invocation -- a watcher script was reporting garbled snippets pulled out of
    prosecutor/closer prompt text instead of the real repo/PR/stage, sometimes for every
    row at once. A prompt is arbitrary free text; nothing in it should ever be load-
    bearing for what a WATCHER trusts.

    Best-effort and silent on failure -- this is purely observability, and must never be
    able to block or fail the actual dispatch it's describing.
    """
    try:
        status = {
            "repo": repo_full_name,
            "number": number,
            "stage": stage,
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        (workdir / ".git" / DISPATCH_STATUS_FILENAME).write_text(json.dumps(status))
    except (OSError, TypeError):  # TypeError: a caller's workdir that is not a Path
        pass


def cleanup(workdir: Path) -> None:
    remove_dir(workdir)


def agent_output_path(prefix: str) -> Path:
    """A dedicated tempdir + path for one agent's captured --output-format json output --
    deliberately NEVER a path inside the checked-out subject repo (`workdir`). Writing it there goes wrong:
    build.py/implement.py/rebase.py once all wrote their output
    file straight into `workdir` (e.g. `workdir / "builder-output.json"`), and their own
    `git add -A` + commit picked it up -- builder-output.json, implementer-output.json and
    rebaser-output.json all ended up committed to the base branch. The other four agents
    (prosecutor, closer, triage, planner) never commit, so the same mistake in their own
    code was invisible until this fix, not merely a difference in behaviour to preserve.
    Caller cleans up the returned path's parent directory itself (matching `cleanup()`'s
    existing shape) once done reading from it.
    """
    return make_fleet_dir(f"{prefix}-output-") / f"{prefix}-output.json"


def read_result_text(output_path: Path) -> str:
    """The prosecutor's full final message, straight from its captured JSON output.

    The need for this is practical: a webhook-triggered
    run can come back BROKEN with no way to see why, because only the bare token was ever
    posted anywhere and the checkout (holding the only copy of the raw output) had
    already been deleted by the time anyone looked. It must never be lost.
    """
    try:
        payload = json.loads(output_path.read_text())
    except (json.JSONDecodeError, OSError):
        return "(could not read the prosecutor's raw output)"
    result = payload.get("result")
    return result if isinstance(result, str) else "(no 'result' field in captured output)"


def run_prosecution(workdir: Path, brief: str, repo_full_name: str, timeout: int | None = None,
                    result: dict | None = None) -> tuple[str | None, str]:
    """Runs consumer/runner/ and bin/extract_verdict.py from ORCHESTRATOR_HOME,
    pointing the prosecutor at `workdir` (the checked-out subject repo) as a separate,
    explicit argument -- never by relying on `workdir` itself carrying a copy of this
    tooling, which is true for this repo but would not be for any other.

    Runs with the correct GH_TOKEN for repo_full_name's owner in its environment -- the
    prosecutor's own Bash tool calls, if any touch gh/git, must never fall back to
    whatever token happens to be ambient. Also carries read-only CloudWatch Logs/Metrics
    credentials for the same owner, when configured (agent_env_for) -- some claims cite a
    live symptom on a deployed instance, and reading what the issue quotes is not the
    same as checking it.

    Returns (token, full_text). `token` is None if none was found -- the run then has no
    verdict, never a default one. It is still counted: decide._no_progress() routes it by
    consumer/no_verdict.py (one retry at the same head, then the PR waits on a fleet gap).
    `full_text` is always returned, even when nothing else worked, so a caller always has
    real reasoning to show -- never just a bare token nobody can act on.

    `timeout` overrides the repo's wall-clock cap. When there is no token and `result` is
    given, result["cause"] names why (one of no_verdict.CAUSES).
    """
    from consumer import no_verdict  # lazy: no_verdict imports this module

    result = {} if result is None else result
    timeout = timeout or agent_timeout_for(repo_full_name)
    output_path = agent_output_path("prosecutor")
    try:
        try:
            run = _run(
                [sys.executable, "-m", "consumer.runner", "prosecutor", brief, str(output_path), str(workdir)],
                cwd=ORCHESTRATOR_HOME,
                env=agent_env_for(repo_full_name),
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as e:
            log(f"dispatch: prosecutor {kill_reason(e, timeout)}")
            result["cause"] = no_verdict.cause_of_kill(e)
            return None, killed("prosecutor", e)
        if run.returncode != 0 or not output_path.exists():
            result["cause"] = no_verdict.NO_OUTPUT
            return None, "(the prosecutor produced no output at all)"

        full_text = read_result_text(output_path)

        extract = _run(
            ["python3", str(ORCHESTRATOR_HOME / "bin" / "extract_verdict.py"), "prosecutor", str(output_path)],
            cwd=ORCHESTRATOR_HOME,
        )
        if extract.returncode != 0:
            result["cause"] = no_verdict.NO_VERDICT_LINE
            return None, full_text
        return extract.stdout.strip(), full_text
    finally:
        cleanup(output_path.parent)


def post_comment(repo_full_name: str, pr_number: int, body: str) -> bool:
    result = _run(
        ["gh", "pr", "comment", str(pr_number), "--repo", repo_full_name, "--body", body],
        env=env_for(repo_full_name),
    )
    return result.returncode == 0


def format_comment(token: str | None, full_text: str, changes_requested: bool = False) -> str:
    verdict_line = f"Prosecutor verdict: **{token}**" if token is not None else "Prosecutor verdict: **NONE** (no progress -- see reasoning below)"
    if changes_requested:
        verdict_line += ", but **changes requested**: not ready to merge while that review is open"
    return (
        f"{verdict_line}\n\n"
        f"<details><summary>Full reasoning</summary>\n\n{full_text}\n\n</details>\n\n"
        f"(via {PRODUCT_NAME}'s webhook-triggered pipeline)"
    )


def _changes_requested(repo_full_name: str, pr_number: int) -> bool:
    """A reviewer's request for changes is open on the PR. False when it cannot be read: decide() reads it again
    before anything is merged."""
    from consumer import decide  # lazy: decide imports this module

    try:
        state = decide.read_merge_state(repo_full_name, pr_number)
        if state is not decide.COULD_NOT_READ and state[1] == "CHANGES_REQUESTED":
            return True
        standing = decide.standing_rejections(repo_full_name, pr_number)  # no decision where no review is required
    except Exception as e:  # noqa: BLE001 -- the line is context: never the reason a verdict is not posted
        log(f"dispatch: could not read the reviews of {repo_full_name}#{pr_number}: {e!r}")
        return False
    return standing is not decide.COULD_NOT_READ and bool(standing)


def fetch_issue(repo_full_name: str, issue_number: int) -> dict | None:
    """Same shape as closure.fetch_issue() (a {"title", "body"} dict, or None on any
    failure); duplicated here because closure.py imports this module, so importing it
    back would be circular."""
    result = _run(
        ["gh", "issue", "view", str(issue_number), "--repo", repo_full_name, "--json", "title,body"],
        env=env_for(repo_full_name),
    )
    if result.returncode != 0:
        return None
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def fetch_claim_text(repo_full_name: str, pr_title: str, pr_body: str | None) -> str:
    """The claim to verify: the referenced issue's own title and body when the PR names
    one (`Refs #N`) and it can be fetched, else the PR title alone (the reference is not an issue, or has no text).
    Raises only a deferral (pool.AgentDeferred) when the issue could not be read: the prosecutor is never given the
    PR title as the claim over an issue that is there but unread."""
    from consumer import closure  # lazy: closure imports this module
    from consumer.reads import COULD_NOT_READ

    issue_number = find_referenced_issue(pr_body)
    if issue_number is None:
        return pr_title
    issue = closure.fetch_issue(repo_full_name, issue_number, strict=True)
    if issue is COULD_NOT_READ:
        pool.defer(f"{repo_full_name}#{issue_number}: the issue the PR refers to could not be read", pool.RecordUnread)
    if not isinstance(issue, dict):
        return pr_title
    title = (issue.get("title") or "").strip()
    body = (issue.get("body") or "").strip()
    if not title and not body:
        return pr_title
    return f"{title}\n\n{body}".strip()


OWNER_CONTRADICTION_RULE = (
    "\n\nThe linked issue carries owner decisions (above). An owner comment overrides the "
    "issue body where they conflict, so judge the claim against the DECIDED scope, not the "
    "superseded text. If the PR implements something a newer owner comment explicitly "
    "dropped or replaced (or omits what it decided), the verdict is BROKEN, and your "
    "reason must name that contradiction."
)


def pr_owner_input_section(repo_full_name: str, pr_number: int) -> str:
    """The owner's input on the PR and its linked issue (owner_input()) as a brief section, with the
    precedence and contradiction rule, or "" when there is none. Raises only a deferral (pool.AgentDeferred, as
    owner_input()'s pool.RecordUnread for input it could not read), which must reach the handler: an agent never
    runs on a brief that is missing the owner's input."""
    try:
        from consumer.transition import Item

        section = owner_input(Item(repo_full_name, pr_number, "pr")).section()
        return f"{section}{OWNER_CONTRADICTION_RULE}" if section else ""
    except pool.AgentDeferred:
        raise
    except Exception:
        return ""


@with_safety_rule
def build_brief(pr_title: str, workdir: Path, install_status: str = "", issue_text: str | None = None, repo_full_name: str | None = None, owner_comments_text: str = "",
                ci_evidence: str = "") -> str:
    """The claim being verified is the referenced issue's own text (title and body,
    passed as `issue_text`) when one is available; otherwise it falls back to the PR's
    title alone. Either way the prosecutor is given a minimal, structured statement of
    the claim, never the diff itself. See prosecutor.md's own "What you are deliberately not
    given" for why the diff stays off-limits regardless.

    Scoping the brief this way is the actual fix for a real gap: an
    unscoped "verify the whole repo" brief treats every pre-existing issue as equally
    blocking, so a trivial, correct one-line PR got BROKEN over an unrelated bug it never
    touched.

    Also states the subject repo's absolute path -- required now that the prosecutor's own
    working directory is this orchestrator's checkout, not the repo under test (see
    prosecutor.md's "Where the code actually lives").

    States explicitly that the claim is a PROBLEM the PR claims to have fixed, not a
    target state to confirm still holds literally -- this was misread repeatedly: the claim text (an issue's
    own title+body, or a PR title) is almost always phrased as a symptom/defect report
    ("X is dropped", "Y is behind Z"), and the prosecutor's own correct investigative work
    -- confirming the described defect no longer exists in this checkout -- was then
    mapped to the WRONG verdict word each time: "the claim does not hold" read as BROKEN
    (the literal proposition is false) instead of SURVIVES (the defect this claim
    describes is fixed, which is the good outcome). The reasoning was right every time;
    only the final verdict choice inverted. This sentence exists to close that gap at the
    source, not to keep re-rolling non-deterministic prosecutions until one reads it right.

    `ci_evidence` is the PR head's check runs and the named tests' results there (ci_evidence.pr_head_ci_evidence).
    """
    from consumer.abilities import brief_section

    claim = issue_text if issue_text and issue_text.strip() else pr_title
    status_line = f"\n\nDependency install status: {install_status}" if install_status else ""
    return (
        f'The repository to verify is checked out at: {workdir}\n\n'
        f'Verify this specific claim: "{claim}". This claim describes a PROBLEM the PR '
        "claims to have fixed -- it is almost always phrased as a symptom or defect "
        "(\"X is dropped\", \"Y is missing\", \"Z is behind\"), not as the state you should "
        "confirm still holds literally. If your investigation shows the described problem "
        "no longer exists in this checkout, that is a SUCCESSFUL fix: verdict SURVIVES (or "
        "SURVIVES-INCOMPLETE if it's only partially addressed) -- never BROKEN. Reserve "
        "BROKEN for when the described problem is STILL present, or the fix introduces a "
        "new, real failure. "
        "Judge your verdict on whether the PROBLEM is resolved, not on whether the claim's "
        "own wording remains an accurate description of the current state. If you find a "
        "real, separate defect that is clearly unrelated to this claim, it must not by "
        "itself turn an otherwise-sound claim into BROKEN, and it must not by itself "
        "downgrade an otherwise-fully-verified claim to SURVIVES-INCOMPLETE either -- a clean SURVIVES "
        "stands on the claim's own merits alone. Report the unrelated defect as its own "
        "structured block instead, in this exact format, so a deterministic step can file "
        "it for real without guessing:\n\n"
        "### Unrelated defect found\n"
        "<a short, specific title for the new issue>\n"
        "Severity: <Critical, High, Standard or Low (ADR-0021), alone on this line>\n"
        "<the body to file there -- state the actual defect, not just a restatement of "
        "this claim's own text>\n\n"
        "One block per distinct defect found, if there's more than one. Before writing a block, search the "
        "open issues for one with the same cause; if one exists, put `Same cause as #N` on its own line in "
        "the block's body and the finding is added there instead of filed. Name the cause in the title.\n\n"
        "If (and only if) your verdict is SURVIVES-INCOMPLETE, you must also state exactly "
        "what is still missing in exactly one block of this format, so a deterministic step "
        "can file a follow-up issue for it:\n\n"
        "### Remaining scope\n"
        "<a short, specific title for the follow-up issue>\n"
        "Kind: <code, live-only or owner-only, alone on this line: code when something must be "
        "changed in the repo; live-only when all that is left is a live measurement or "
        "observation after deploy/merge; owner-only when only an owner action remains. A "
        "suggestion for how to proceed is not code scope unless the original Done-when asks for it>\n"
        "<the body to file there -- precisely what part of the claim is still unaddressed, "
        "standing alone with no need to read your other reasoning>\n\n"
        "If (and only if) your verdict is UNVERIFIED, you must also state your confidence "
        "in exactly one block of this format:\n\n"
        "### Confidence\n"
        "<HIGH or LOW, alone on this line>\n"
        "<the reason -- what specifically you could not check, and why you are (or are "
        "not) nonetheless confident the change is correct>"
        f"{brief_section('prosecutor')}"
        f"{status_line}"
        f"{owner_comments_text}"
        f"{ci_evidence}"
        f"\n\n{build_environment_section(repo_full_name)}"
    )


def prosecute_pr(repo_full_name: str, pr_number: int, head_sha: str, pr_title: str, pr_body: str | None = None, result: dict | None = None,
                 scope_rerun: bool = False) -> str | None:
    """The whole pipeline for one PR event: checkout, dispatch, extract, comment, clean up.

    Always posts a comment, with the prosecutor's full reasoning -- not just a bare token
    -- whether or not a verdict was actually reached. Returns the verdict token (or None
    when no verdict was reached) regardless of whether posting the comment itself succeeded -- a failed
    comment is the caller's to notice and log, never silently swallowed, but must not be
    confused with "no verdict was reached".

    If `result` is given, the raw prosecutor text is stored in result["full_text"] so the
    caller can hand it to the confidence parser for decide(); with no verdict, result["cause"]
    says why. A run that follows one without a verdict on this head gets more time
    (no_verdict.run_timeout()); a run that reaches a verdict clears that count (no_verdict.forget()).
    With the retry on this head already used up nothing is launched: result["waiting"] says the PR now waits
    (no_verdict.held_without_a_run()), and None is returned.
    `scope_rerun` marks decide()'s second run for a missing remaining scope, whose runs without a verdict are
    counted apart (no_verdict.SCOPE_RERUN): only its own verdict, or one other than SURVIVES-INCOMPLETE, clears
    that count.

    Also dispatches any unrelated-defect blocks the prosecutor found (see
    consumer/prosecutor_defects.py) -- deliberately AFTER posting the verdict comment,
    and deliberately never gated on the token: an unrelated defect is worth recording
    whether the claim itself came back SURVIVES, BROKEN, or anything else, and this must
    never influence -- or be influenced by -- the merge decision a caller makes with the
    returned token.
    """
    from consumer import no_verdict  # lazy: no_verdict imports this module
    from consumer.transition import Item

    item = Item(repo_full_name, pr_number, "pr")
    held = no_verdict.held_without_a_run(item, no_verdict.SCOPE_RERUN if scope_rerun else "prosecutor", head_sha)
    if held:
        if result is not None:
            result["waiting"] = held
        return None
    workdir = checkout_pr(repo_full_name, head_sha)
    write_dispatch_status(workdir, repo_full_name, pr_number, "prosecuting")
    try:
        install_status = install_dependencies(workdir, env_for(repo_full_name), repo_full_name=repo_full_name,
                                              number=pr_number)
        claim = fetch_claim_text(repo_full_name, pr_title, pr_body)
        owner_comments_text = pr_owner_input_section(repo_full_name, pr_number)
        from consumer.ci_evidence import pr_head_ci_evidence  # lazy: ci_evidence imports this module

        ci = pr_head_ci_evidence(repo_full_name, head_sha, claim)
        with run_item.working_on(repo_full_name, pr_number):  # the prosecutor's run is for this PR
            token, full_text = run_prosecution(workdir, build_brief(pr_title, workdir, install_status, claim, repo_full_name, owner_comments_text,
                                                                    ci_evidence=ci), repo_full_name,
                                               timeout=max(no_verdict.run_timeout(item, key, head_sha)
                                                           for key in ("prosecutor", no_verdict.SCOPE_RERUN)),
                                               result=result)
        # Before the merge decision and whatever the verdict (none included): it never changes it.
        could_not_run.report(repo_full_name, pr_number, full_text, "prosecutor")
        if token is not None:
            no_verdict.forget_after_verdict(item, "prosecutor")
            if scope_rerun or token != "SURVIVES-INCOMPLETE":
                no_verdict.forget_after_verdict(item, no_verdict.SCOPE_RERUN)
        if token == "BROKEN":
            second: dict = {}
            overridden, closer_text = verify_broken_verdict_independently(
                repo_full_name, claim, workdir, install_status, owner_comments_text,
                pr_number=pr_number, head_sha=head_sha, result=second)
            if second.get("waiting"):
                # The second opinion got no verdict twice: the PR waits, and BROKEN is not acted on.
                if result is not None:
                    result["waiting"] = second["waiting"]
                post_comment(repo_full_name, pr_number, format_comment(token, f"{full_text}\n\n---\n\n{second['waiting']}"))
                dispatch_prosecutor_defects(repo_full_name, pr_number, full_text, review_round.sources_of(pr_body))
                return None
            if overridden:
                token = "SURVIVES"
                full_text = (
                    f"{full_text}\n\n---\n\n"
                    "**Independent closer check overrode this BROKEN verdict to SURVIVES**: "
                    "the closer, asked the same question in its own \"has this need been "
                    "met\" framing (not the prosecutor's \"attack and disprove\" framing), "
                    f"independently confirmed the described problem is resolved.\n\n{closer_text}"
                )
        if result is not None:
            result["full_text"] = full_text
        rejected = token in ("SURVIVES", "SURVIVES-INCOMPLETE", "UNVERIFIED") and _changes_requested(
            repo_full_name, pr_number)
        post_comment(repo_full_name, pr_number, format_comment(token, full_text, rejected))
        dispatch_prosecutor_defects(repo_full_name, pr_number, full_text, review_round.sources_of(pr_body))
        dispatch_prosecutor_remaining_scope(repo_full_name, pr_number, full_text, claim, find_referenced_issue(pr_body),
                                            review_round.sources_of(pr_body))
        return token
    finally:
        cleanup(workdir)


def verify_broken_verdict_independently(repo_full_name: str, claim: str, workdir: Path, install_status: str = "", owner_comments_text: str = "",
                                        *, pr_number: int, head_sha: str, result: dict | None = None) -> tuple[bool, str]:
    """When the prosecutor's own verdict is BROKEN, get a second, independently-framed
    opinion from the closer before trusting it -- mirrors triage.py's own LOOKS_DONE ->
    closer pattern exactly, for the same reason: the prosecutor's own
    "attack and disprove" framing repeatedly misread a claim describing an already-fixed
    problem as BROKEN, even though its own investigation correctly found the problem gone.
    The closer's framing ("has this need been met") is naturally free of that ambiguity --
    a genuinely independent second check, not a re-roll of the same question.

    Reuses the SAME checkout the prosecutor already made (no second checkout_pr() call) --
    both are asking about the same commit.

    Local import of consumer.closure: closure.py already imports from this module
    (checkout_pr, cleanup, write_dispatch_status, ...), so a module-level import here
    would be circular.

    Returns (overridden, closer_text): overridden is True only on a clean CLOSE-shaped
    confirmation from the closer -- anything else (NOT_CLOSE, UNVERIFIED, no verdict)
    leaves the original BROKEN verdict standing. Fails toward keeping the block, never
    toward silently overriding a real defect.

    A closer run without a verdict is routed by no_verdict.settle() on the PR; when it leaves
    the PR waiting, result["waiting"] says so.
    """
    from consumer import no_verdict
    from consumer.closure import basis_gate, build_closure_brief, run_closure_check
    from consumer.transition import Item

    brief = build_closure_brief(
        "Claim under independent review (prosecutor verdict: BROKEN)", claim, workdir, install_status,
        owner_comments_text=owner_comments_text,
    )
    with run_item.triggered_by(run_item.BROKEN_REVIEW):
        settled = no_verdict.settle(
            Item(repo_full_name, pr_number, "pr"), "closer", head_sha,
            lambda timeout, run: run_closure_check(workdir, brief, repo_full_name, timeout=timeout, result=run))
    if settled.waiting and result is not None:
        result["waiting"] = settled.waiting
    token, full_text = basis_gate(*settled.value)  # a CLOSE on unobserved items never overrides a BROKEN
    return token == "CLOSE", full_text
