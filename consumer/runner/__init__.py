"""The single agent runner: points `claude` at the packaged agent brief and permission settings.

Replaces the per-agent bin/run_<agent>.sh scripts. Works from a clone (the repo root holds `.claude/` and `bin/`)
and from an installed package (the wheel carries them under `consumer/_data`).

    python -m consumer.runner <agent> <brief text> <output-json-path> <subject-dir>
    biffo-fleet agent <agent> <brief text> <output-json-path> <subject-dir>

The agent always runs from the fleet's own home (never from <subject-dir>): its definition and permission settings
live there. <subject-dir> is the separately checked-out repository the agent works on; --add-dir grants access to it
without changing claude's cwd. A nonzero claude exit is not an error here: the captured output is what the caller
reads, and only "no output at all" fails.

A run is one turn: nothing wakes an agent after its final message. Claude Code's background commands are therefore
switched off (CLAUDE_ENV), so an agent cannot start a watcher and end its turn to wait for it, with no verdict.
A run is also killed at its deadline (dispatch.run_bounded()'s timeout, passed as run_item.ENV_DEADLINE), and the
agent is told when that is (deadline_instruction()): told only "wait with a foreground command", a verifier slept
toward a scheduled run past its kill time twice in a row and ended with no verdict (biffo-fleet#1329).
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from consumer import run_item, usage

AGENTS = ("builder", "closer", "decider", "implementer", "planner", "prosecutor", "rebaser", "triage", "verifier")
MAX_TURNS = "100"
# Agents choose literal /tmp/<name> paths in their own commands (/tmp/up, /tmp/src-is, /tmp/pm), which TMPDIR,
# CLAUDE_CODE_TMPDIR and PYTEST_DEBUG_TEMPROOT do not catch. /tmp is a small tmpfs shared by every agent, so the
# runner appends this instruction to the agent's system prompt: scratch goes under the per-run $TMPDIR (removed
# with the run, under the work root on the caches' filesystem).
TMP_INSTRUCTION = (
    "Scratch files: never write to a literal /tmp path (such as /tmp/foo). /tmp is a small shared tmpfs. "
    "Put every scratch file, clone, download and build directory under \"$TMPDIR\" (e.g. mktemp -d, or "
    "\"$TMPDIR/name\"); it is a per-run directory that is removed when your run ends."
)
ONE_TURN_INSTRUCTION = (
    "Your run is a single turn: nothing wakes you after your final message. Never end it to wait for something. "
    "Wait with a foreground command only for something due well before your run's deadline; otherwise "
    "finish now and report what you could not check, and when it is due, in your required final format."
)
# Said to every agent here, the one place all of them pass through. 4G = dispatch.AGENT_MEMORY_MAX and two =
# bin/tmp_guard.py MAX_HEAVY_JOBS (consumer/test_tmp_guard.py holds them together).
HEAVY_JOBS_INSTRUCTION = (
    "Memory: your whole run, with every command it starts, shares a 4G memory cap, and going over it kills the run. "
    "Run at most two heavy jobs (dependency installs, builds, test suites) at a time, e.g. with `xargs -P 2`."
)
# Time kept back from a wait for the agent to write its final message before the kill.
DEADLINE_RESERVE_SECONDS = 120
# The total wait an agent is allowed when its deadline is not known (a run started outside run_bounded()).
UNKNOWN_DEADLINE_WAIT_SECONDS = 120


def deadline_instruction(deadline: float | None, now: float | None = None) -> str:
    """The sentence that tells an agent when its run is killed, or, with no known deadline, how long it may wait."""
    if deadline is None:
        return (f"Your run's deadline is not known: never wait (sleep, a polling loop) more than "
                f"{UNKNOWN_DEADLINE_WAIT_SECONDS} seconds in total.")
    now = time.time() if now is None else now
    at = datetime.fromtimestamp(deadline, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    minutes = max(0, int((deadline - now) // 60))
    return (f"Your run's deadline: it is killed at {at} (about {minutes} minutes from now), and a killed run keeps "
            f"nothing, not even what you found. Never start a wait (sleep, a polling loop, a long command) that cannot "
            f"end at least {DEADLINE_RESERVE_SECONDS // 60} minutes before then: that time is for your final message. "
            f"Something due later is not yours to wait for: report it as not due yet, with when it is due.")
# Claude Code's own switch: no `run_in_background`, and a slow command is not moved to the background.
CLAUDE_ENV = {"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1"}
_CLONE_ROOT = Path(__file__).resolve().parent.parent.parent
_PACKAGED_ROOT = Path(__file__).resolve().parent.parent / "_data"


def agent_home() -> Path:
    """The directory holding `.claude/agents`, `.claude/settings` and `bin/agent-gh`: the clone root when running
    from a clone, the packaged data directory when installed."""
    if (_CLONE_ROOT / ".claude" / "agents").is_dir():
        return _CLONE_ROOT
    return _PACKAGED_ROOT


def claude_command(agent: str, brief: str, subject_dir: str, home: Path | None = None,
                   deadline: float | None = None) -> list[str]:
    home = home or agent_home()
    return [
        "claude", "-p", brief,
        "--agent", agent,
        "--permission-mode", "bypassPermissions",
        "--settings", str(home / ".claude" / "settings" / f"{agent}.settings.json"),
        "--add-dir", subject_dir,
        "--output-format", "json",
        "--max-turns", MAX_TURNS,
        "--append-system-prompt",
        f"{TMP_INSTRUCTION}\n\n{HEAVY_JOBS_INSTRUCTION}\n\n{ONE_TURN_INSTRUCTION} {deadline_instruction(deadline)}",
    ]


def run_agent(agent: str, brief: str, output_path: str, subject_dir: str) -> int:
    if agent not in AGENTS:
        print(f"runner: unknown agent {agent!r} (one of {', '.join(AGENTS)})", file=sys.stderr)
        return 2
    home = agent_home()
    if not (home / ".claude" / "agents" / f"{agent}.md").is_file():
        print(f"runner: no agent brief for {agent!r} under {home}", file=sys.stderr)
        return 2
    out = Path(output_path)
    launch_id = usage.record_start(agent, out)  # a kill at a cap takes this process with it
    with open(out, "wb") as sink, open("/dev/null", "rb") as devnull:
        try:
            subprocess.run(claude_command(agent, brief, subject_dir, home, run_item.deadline_from_env(os.environ)), cwd=home, stdin=devnull,
                           env={**os.environ, **CLAUDE_ENV}, stdout=sink, stderr=subprocess.STDOUT, check=False)
        except OSError as e:
            print(f"runner: could not start claude: {e}", file=sys.stderr)
    usage.record_usage(agent, out, launch_id=launch_id)
    if not out.exists() or out.stat().st_size == 0:
        print(f"runner: claude produced no output at all ({agent})", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 4:
        print("usage: python -m consumer.runner <agent> <brief text> <output-json-path> <subject-dir>", file=sys.stderr)
        return 2
    return run_agent(*args)
