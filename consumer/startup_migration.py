"""Once-per-start migrations for the "v2" rename. Both are idempotent: they act only where the old
name exists and the new one doesn't, so a second run changes nothing.

- migrate_default_paths(): the default cache and browser directories moved from `biffo-fleet-v2` to
  `biffo-fleet`. An existing old directory is renamed on first start, only while the configured path is the
  new default (a path the operator set explicitly is never touched) and the new one doesn't exist.
- migrate_in_progress_label(repos): renames the repo label `fleet-v2-in-progress` to `fleet-in-progress`
  where the old exists and the new doesn't. A GitHub label rename keeps every item's assignment. Where both
  exist nothing is renamed (items under the old name are still recognised by issue_state).
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Iterable

from consumer import config
from consumer.credentials import env_for
from consumer.issue_state import OLD_IN_PROGRESS, STATE_IN_PROGRESS


def log(msg: str) -> None:
    print(msg, flush=True)


def _legacy_defaults() -> list[tuple[Path, Path, Path]]:
    """(configured path, new default, old default) for each default path that was renamed."""
    cfg = config.get()
    expand = os.path.expanduser
    return [
        (cfg.cache_dir, Path(expand("~/.cache/biffo-fleet")), Path(expand("~/.cache/biffo-fleet-v2"))),
        (cfg.browser_dir, Path(expand("~/.local/share/biffo-fleet/browser")),
         Path(expand("~/.local/share/biffo-fleet-v2/browser"))),
    ]


def migrate_default_paths() -> list[str]:
    """Rename each legacy default directory to its new name. Returns one line per directory moved."""
    moved = []
    for configured, new, old in _legacy_defaults():
        if configured != new or new.exists() or not old.is_dir():
            continue
        try:
            new.parent.mkdir(parents=True, exist_ok=True)
            old.rename(new)
        except OSError as e:
            log(f"startup-migration: could not move {old} -> {new}: {e}")
            continue
        log(f"startup-migration: moved {old} -> {new}")
        moved.append(f"{old} -> {new}")
    return moved


def _run(args: list[str], env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, env=env, capture_output=True, text=True)


def _repo_labels(repo: str) -> set[str] | None:
    res = _run(["gh", "label", "list", "--repo", repo, "--limit", "500", "--json", "name"], env=env_for(repo))
    if res.returncode != 0:
        return None
    try:
        return {r["name"] for r in json.loads(res.stdout) if isinstance(r, dict) and "name" in r}
    except (json.JSONDecodeError, KeyError, TypeError):
        return None


def migrate_in_progress_label(repos: Iterable[str]) -> dict[str, str]:
    """repo -> "renamed" | "skipped" | "both" | "failed" | "unreadable". Never raises for a repo."""
    out: dict[str, str] = {}
    for repo in sorted(repos):
        try:
            names = _repo_labels(repo)
            if names is None:
                out[repo] = "unreadable"
            elif OLD_IN_PROGRESS not in names:
                out[repo] = "skipped"
            elif STATE_IN_PROGRESS in names:
                out[repo] = "both"
                log(f"startup-migration: {repo} has both {OLD_IN_PROGRESS} and {STATE_IN_PROGRESS}; not renaming")
            else:
                res = _run(["gh", "label", "edit", OLD_IN_PROGRESS, "--repo", repo, "--name", STATE_IN_PROGRESS],
                           env=env_for(repo))
                out[repo] = "renamed" if res.returncode == 0 else "failed"
                log(f"startup-migration: {repo} label {OLD_IN_PROGRESS} -> {STATE_IN_PROGRESS}: {out[repo]}")
        except Exception as e:  # noqa: BLE001 -- one repo never blocks the rest
            out[repo] = "failed"
            log(f"startup-migration: {repo}: {e!r}")
    return out
