"""The `epic` flag (ADR-0020 path 7). An epic is an issue carrying `epic`, in one of the shared
issue states (consumer/issue_state.py): `needs-human` (a DECISION) for plan approval and for
validation, `waiting` on its milestones in between. There are no epic phase labels and no approval
label; transition() writes the state and consumer/epic.py moves it.

STATE_EPIC is a persistent identity marker (like the other identity flags) -- applied once by triage, left in place
for the issue's whole life.
"""
from __future__ import annotations

import inspect
import json
import subprocess

from consumer.credentials import env_for


def log(msg: str) -> None:
    print(msg, flush=True)


STATE_EPIC = "epic"


def _run(args: list[str], env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, env=env, capture_output=True, text=True)


def current_issue_labels(repo_full_name: str, issue_number: int) -> set[str] | None:
    result = _run(
        ["gh", "issue", "view", str(issue_number), "--repo", repo_full_name, "--json", "labels", "--jq", "[.labels[].name]"],
        env=env_for(repo_full_name),
    )
    if result.returncode != 0:
        return None
    try:
        return set(json.loads(result.stdout))
    except json.JSONDecodeError:
        return None


def mark_as_epic(repo_full_name: str, issue_number: int) -> bool:
    """Applies STATE_EPIC alone -- no state yet; triage dispatches the planner right after.
    Idempotent: `gh issue edit --add-label` on a label already present is a harmless no-op.
    """
    result = _run(
        ["gh", "issue", "edit", str(issue_number), "--repo", repo_full_name, "--add-label", STATE_EPIC],
        env=env_for(repo_full_name),
    )
    log(f"epic_state: {repo_full_name}#{issue_number} -> {STATE_EPIC} (caller: {inspect.stack()[1].function}, ok: {result.returncode == 0})")
    return result.returncode == 0
