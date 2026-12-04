"""Shared handling for a failed `gh issue create` that follows an agent run.

The agent run is the expensive part; when the write fails, the title/body and gh's own
stderr must not vanish. preserve_failed_filing() logs the repo, gh's error and the
issue text, and writes title+body to a durable file under the consumer's state directory
(FLEET_STATE_DIR, default ~/.biffo-fleet-state/failed-filings) so the issue can be rebuilt.
Never raises.
"""
from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path

from consumer import config


def state_dir() -> Path:
    return Path(os.environ.get("FLEET_STATE_DIR", config.get().state_dir)) / "failed-filings"


def log(msg: str) -> None:
    print(msg, flush=True)


def preserve_failed_filing(site: str, repo_full_name: str, title: str, body: str,
                           result: subprocess.CompletedProcess) -> Path | None:
    """Logs and persists a failed filing. Returns the file path, or None if it couldn't be written."""
    stderr = (result.stderr or "").strip()
    path: Path | None = None
    try:
        directory = state_dir()
        directory.mkdir(parents=True, exist_ok=True)
        slug = re.sub(r"[^A-Za-z0-9._-]+", "_", repo_full_name)
        path = directory / f"{int(time.time() * 1000)}-{site}-{slug}.md"
        path.write_text(
            f"repo: {repo_full_name}\nsite: {site}\ngh exit code: {result.returncode}\n"
            f"gh stderr: {stderr}\n\n# {title}\n\n{body}\n"
        )
    except OSError as exc:
        log(f"{site}: could not write failed-filing file: {exc}")
        path = None
    log(
        f"{site}: gh issue create failed for {repo_full_name} (exit {result.returncode}): {stderr}\n"
        f"{site}: preserved issue text ({'saved to ' + str(path) if path else 'file write failed'})\n"
        f"title: {title}\nbody:\n{body}"
    )
    return path
