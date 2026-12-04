"""Builds the "Available in this environment" section of an agent brief: which Playwright
browsers are installed on this workstation and which live credential classes are present.
Reports presence only -- never a secret value, path contents, or token text.
"""
from __future__ import annotations

import functools
import os
from pathlib import Path

from consumer import credentials, extensions

BROWSERS = ("chromium", "firefox", "webkit")


def browsers_path() -> Path:
    override = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if override and override != "0":
        return Path(override)
    return Path.home() / ".cache" / "ms-playwright"


def installed_browsers(path: Path | None = None) -> list[str]:
    """Browsers with an install directory (ms-playwright/<browser>-<revision>)."""
    root = path if path is not None else browsers_path()
    try:
        names = [p.name for p in root.iterdir() if p.is_dir()]
    except OSError:
        return []
    return [b for b in BROWSERS if any(n == b or n.startswith(b + "-") for n in names)]


def _nonempty_file(path: Path | None) -> bool:
    try:
        return path is not None and path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def credential_classes(repo_full_name: str | None) -> dict[str, bool]:
    """Class name -> present, for the repo's owner. Never reads secret contents."""
    if not repo_full_name:
        return {}
    owner = credentials.owner_of(repo_full_name)
    classes = {
        "GitHub token": owner in credentials.KNOWN_OWNERS,
        "CloudWatch read-only AWS credentials": _nonempty_file(credentials.CLOUDWATCH_CREDENTIAL_FILES.get(owner)),
    }
    classes.update(extensions.environment_brief_lines(repo_full_name))  # e.g. the biffo extension's live-test row
    return classes


def build_environment_section(repo_full_name: str | None = None, browsers_dir: Path | None = None) -> str:
    browsers = installed_browsers(browsers_dir)
    lines = ["Available in this environment:"]
    if browsers:
        lines.append(f"- Playwright browsers: {', '.join(browsers)}")
    else:
        lines.append("- Playwright browsers: none installed")
    creds = credential_classes(repo_full_name)
    if creds:
        for name, present in creds.items():
            lines.append(f"- {name}: {'present' if present else 'not present'}")
    return "\n".join(lines)


FAIL_FIRST_RULE = (
    "Fail-first or 'before the fix' checks must never run a command that mutates GitHub or AWS; "
    "if a guard is under test, stub the mutation. This session's `gh` is a read-only wrapper "
    "(mutating calls are refused with exit 97) and git push is unavailable."
)


def with_safety_rule(fn):
    """Decorator for brief builders: appends FAIL_FIRST_RULE to the returned brief."""
    @functools.wraps(fn)
    def wrapper(*a, **k):
        return f"{fn(*a, **k)}\n\n{FAIL_FIRST_RULE}"
    return wrapper
