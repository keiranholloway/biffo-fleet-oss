"""The single agent runner: points `claude` at the packaged agent brief and permission settings.

Replaces the per-agent bin/run_<agent>.sh scripts. Works from a clone (the repo root holds `.claude/` and `bin/`)
and from an installed package (the wheel carries them under `consumer/_data`).

    python -m consumer.runner <agent> <brief text> <output-json-path> <subject-dir>
    biffo-fleet agent <agent> <brief text> <output-json-path> <subject-dir>

The agent always runs from the fleet's own home (never from <subject-dir>): its definition and permission settings
live there. <subject-dir> is the separately checked-out repository the agent works on; --add-dir grants access to it
without changing claude's cwd. A nonzero claude exit is not an error here: the captured output is what the caller
reads, and only "no output at all" fails.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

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
_CLONE_ROOT = Path(__file__).resolve().parent.parent.parent
_PACKAGED_ROOT = Path(__file__).resolve().parent.parent / "_data"


def agent_home() -> Path:
    """The directory holding `.claude/agents`, `.claude/settings` and `bin/agent-gh`: the clone root when running
    from a clone, the packaged data directory when installed."""
    if (_CLONE_ROOT / ".claude" / "agents").is_dir():
        return _CLONE_ROOT
    return _PACKAGED_ROOT


def claude_command(agent: str, brief: str, subject_dir: str, home: Path | None = None) -> list[str]:
    home = home or agent_home()
    return [
        "claude", "-p", brief,
        "--agent", agent,
        "--permission-mode", "bypassPermissions",
        "--settings", str(home / ".claude" / "settings" / f"{agent}.settings.json"),
        "--add-dir", subject_dir,
        "--output-format", "json",
        "--max-turns", MAX_TURNS,
        "--append-system-prompt", TMP_INSTRUCTION,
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
    with open(out, "wb") as sink, open("/dev/null", "rb") as devnull:
        try:
            subprocess.run(claude_command(agent, brief, subject_dir, home), cwd=home, stdin=devnull,
                           stdout=sink, stderr=subprocess.STDOUT, check=False)
        except OSError as e:
            print(f"runner: could not start claude: {e}", file=sys.stderr)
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
