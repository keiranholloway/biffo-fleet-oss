#!/usr/bin/env python3
"""Reject a pull request that edits CHANGELOG.md, unless it is a release.

    python3 scripts/check_changelog_edit.py BASE

Compares the commit BASE with HEAD. Entries belong in `changelog.d/` fragments, so that open pull requests
never share lines. A release is the one change that may edit CHANGELOG.md: it adds the `## [version]` section
for HEAD's `project.version`. Stdlib only.
"""

from __future__ import annotations

import re
import subprocess
import sys
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_release import ROOT


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, check=True, stdout=subprocess.PIPE, encoding="utf-8"
    ).stdout


def problems(base: str, root: Path = ROOT) -> list[str]:
    if not _git(root, "diff", "--name-only", base, "HEAD", "--", "CHANGELOG.md"):
        return []
    version = tomllib.loads(_git(root, "show", "HEAD:pyproject.toml"))["project"][
        "version"
    ]
    section = re.compile(rf"^## \[{re.escape(version)}\]", re.MULTILINE)
    before, after = (
        _git(root, "show", f"{ref}:CHANGELOG.md") for ref in (base, "HEAD")
    )
    if section.search(after) and not section.search(before):
        return []
    message = (
        "this change edits CHANGELOG.md and is not a release (it adds no section for "
        f"project.version {version}). Restore CHANGELOG.md to the base branch's version and put the "
        "entry in a new file, changelog.d/<issue>.<added|changed|fixed>.md (see changelog.d/README.md)"
    )
    return [message]


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    found = problems(argv[0])
    for p in found:
        print(f"changelog check failed: {p}", file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
