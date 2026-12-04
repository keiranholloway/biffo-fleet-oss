#!/usr/bin/env python3
"""Check a release tag against the tree it names.

    python3 scripts/check_release.py v1.2.3

Passes only when the tag is a semantic version `vMAJOR.MINOR.PATCH[-prerelease]`, `pyproject.toml`'s
`project.version` is that version, and CHANGELOG.md has a `## [version]` section for it. Stdlib only.
"""
from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(-[0-9A-Za-z.-]+)?$")


def problems(tag: str, root: Path = ROOT) -> list[str]:
    version = tag.removeprefix("v")
    if not tag.startswith("v") or not SEMVER.match(version):
        return [f"tag {tag!r} is not a semantic version tag (vMAJOR.MINOR.PATCH)"]
    out = []
    declared = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
    if declared != version:
        out.append(f"pyproject.toml version is {declared}, the tag says {version}")
    changelog = (root / "CHANGELOG.md").read_text()
    if not re.search(rf"^## \[{re.escape(version)}\]", changelog, re.MULTILINE):
        out.append(f"CHANGELOG.md has no '## [{version}]' section")
    return out


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    found = problems(argv[0])
    for p in found:
        print(f"release check failed: {p}", file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
