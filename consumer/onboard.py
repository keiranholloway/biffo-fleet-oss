"""`biffo-fleet onboard owner/repo`: create the canonical labels in the repo and enable it.

Labels first, then the enabled list, so the poller never acts on a repo whose labels are missing. The
labels are the `labels` section of fleet-bounds.yml (consumer.labels.CANONICAL_LABELS, which
consumer/test_bounds.py keeps equal to it). The enabled list is edited where the config keeps it: the
file named by `[repos] enabled_file`, else the `[repos] enabled` array in config.toml.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import tomllib
from pathlib import Path
from typing import Callable

from consumer import config

REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9_.-]+$")
_STYLE = {  # name -> (colour, description); anything not listed gets the default
    "ready": ("0e8a16", "Ready for the fleet to pick up"),
    "fleet-in-progress": ("1d76db", "An agent is working on this"),
    "waiting": ("fbca04", "Waiting on a recorded condition"),
    "needs-human": ("d93f0b", "Needs a human decision"),
    "epic": ("5319e7", "Tracks a set of issues"),
    "closed-by-fleet": ("ededed", "Closed by the fleet"),
    "deploy-failure": ("b60205", "A deploy run failed"),
}
_DEFAULT_STYLE = ("ededed", "biffo-fleet label")


def canonical_labels() -> list[str]:
    from consumer.labels import CANONICAL_LABELS

    return sorted(CANONICAL_LABELS)


def _existing_labels(repo: str) -> set[str]:
    from consumer import gh_app

    token = gh_app.installation_token(repo.split("/", 1)[0])
    return {item["name"] for item in gh_app._api_list(f"/repos/{repo}/labels", token)}


def _create_label(repo: str, name: str, color: str, description: str) -> None:
    from consumer import gh_app

    token = gh_app.installation_token(repo.split("/", 1)[0])
    gh_app._api(f"/repos/{repo}/labels", token, "POST",
                {"name": name, "color": color, "description": description})


def _array_literal(items: list[str]) -> str:
    return "[" + ", ".join('"' + i.replace("\\", "\\\\").replace('"', '\\"') + '"' for i in items) + "]"


def set_toml_key(text: str, section: str, key: str, literal: str) -> str:
    """Set `key = literal` inside `[section]` of TOML `text`, replacing an existing (possibly multi-line)
    value or appending to the section (creating it when absent). Line-based, so comments survive."""
    lines = text.splitlines()
    header = re.compile(r"^\s*\[" + re.escape(section) + r"\]\s*(#.*)?$")
    start = next((i for i, ln in enumerate(lines) if header.match(ln)), None)
    if start is None:
        return text.rstrip("\n") + ("\n\n" if text.strip() else "") + f"[{section}]\n{key} = {literal}\n"
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if re.match(r"^\s*\[[A-Za-z0-9_.\"-]+\]\s*(#.*)?$", lines[i]):
            end = i
            break
    key_re = re.compile(r"^\s*" + re.escape(key) + r"\s*=")
    i = next((j for j in range(start + 1, end) if key_re.match(lines[j])), None)
    if i is None:
        lines.insert(start + 1, f"{key} = {literal}")
    else:
        j = i
        depth = lines[i].split("#", 1)[0].count("[") - lines[i].split("#", 1)[0].count("]")
        while depth > 0 and j + 1 < end:
            j += 1
            code = lines[j].split("#", 1)[0]
            depth += code.count("[") - code.count("]")
        lines[i:j + 1] = [f"{key} = {literal}"]
    return "\n".join(lines) + "\n"


def write_config(cfg_path: Path, text: str) -> None:
    """Replace the config with `text` in one step, refusing a text the loader would reject."""
    config.from_dict(tomllib.loads(text))
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    partial = cfg_path.with_name(cfg_path.name + ".tmp")
    partial.write_text(text)
    if cfg_path.exists():
        partial.chmod(cfg_path.stat().st_mode & 0o777)
    os.replace(partial, cfg_path)


def enable_repos(repos: list[str], cfg_path: Path) -> list[str]:
    """Add `repos` to the enabled list in a single write. Returns those that were not already enabled."""
    cfg = config.load(cfg_path)
    new = [r for r in dict.fromkeys(repos) if r not in cfg.enabled_repo_list()]
    if not new:
        return []
    if cfg.enabled_repos is None and cfg.enabled_repos_file is not None:
        path = cfg.enabled_repos_file
        existing = path.read_text() if path.exists() else ""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(existing + ("" if existing.endswith("\n") or not existing else "\n") + "\n".join(new) + "\n")
        return new
    current = sorted(cfg.enabled_repo_list())  # a config without a list: carry the shipped allow-list over
    text = cfg_path.read_text() if cfg_path.exists() else ""
    write_config(cfg_path, set_toml_key(text, "repos", "enabled", _array_literal([*current, *new])))
    return new


def enable_repo(repo: str, cfg_path: Path) -> str:
    """Add `repo` to the enabled list. Returns "enabled" or "already enabled"."""
    return "enabled" if enable_repos([repo], cfg_path) else "already enabled"


def create_labels(repo: str, existing: Callable[[str], set] = _existing_labels,
                  create: Callable[[str, str, str, str], None] = _create_label,
                  say: Callable[[str], None] = print) -> list[str]:
    """Create whichever canonical labels `repo` lacks. Returns the names created."""
    have = set(existing(repo))
    created = []
    for name in canonical_labels():
        if name in have:
            say(f"label {name}: present")
            continue
        color, description = _STYLE.get(name, _DEFAULT_STYLE)
        create(repo, name, color, description)
        say(f"label {name}: created")
        created.append(name)
    return created


def onboard(repo: str, cfg_path: Path | None = None,
            existing: Callable[[str], set] = _existing_labels,
            create: Callable[[str, str, str, str], None] = _create_label,
            say: Callable[[str], None] = print) -> int:
    if not REPO_RE.match(repo):
        print(f"onboard: {repo!r} is not owner/repo", file=sys.stderr)
        return 2
    cfg_path = cfg_path or config.config_path()
    try:
        create_labels(repo, existing, create, say)
        say(f"{repo}: {enable_repo(repo, cfg_path)}")
    except Exception as e:  # noqa: BLE001
        print(f"onboard: {e}", file=sys.stderr)
        return 1
    return 0
