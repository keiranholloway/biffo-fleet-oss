#!/usr/bin/env python3
"""Gather the changelog fragments into a release section of CHANGELOG.md.

    python3 scripts/gather_changelog.py 1.2.3

Every change adds its own `changelog.d/<issue>.<added|changed|fixed>.md`, so that open pull requests never
share lines. This writes a `## [1.2.3]` section below `## [Unreleased]` from those fragments, together
with anything already listed under `## [Unreleased]`, empties that list and deletes the fragments.
Nothing is written or deleted unless every fragment is valid. Stdlib only.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_release import ROOT, SEMVER

FRAGMENT_DIR = "changelog.d"
FRAGMENT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*\.(added|changed|fixed)\.md$")
# Keep a Changelog's order. A section under another name is kept, after these.
SECTION_ORDER = ("Added", "Changed", "Deprecated", "Removed", "Fixed", "Security")
UNRELEASED = re.compile(r"^## \[Unreleased\][ \t]*\n", re.MULTILINE)


def _newest_first(path: Path) -> list:
    return [
        (1, int(p), "") if p.isdigit() else (0, 0, p)
        for p in re.split(r"(\d+)", path.name)
    ]


def read_fragments(root: Path = ROOT) -> tuple[list[tuple[Path, str, str]], list[str]]:
    """Return ([(path, section, text)], problems) for the files in `changelog.d/`."""
    found, bad = [], []
    directory = root / FRAGMENT_DIR
    paths = (
        sorted(directory.iterdir(), key=_newest_first, reverse=True)
        if directory.is_dir()
        else []
    )
    for path in paths:
        if path.name == "README.md" or path.name.startswith("."):
            continue
        rel = f"{FRAGMENT_DIR}/{path.name}"
        match = FRAGMENT_NAME.match(path.name)
        if not match or not path.is_file():
            bad.append(f"{rel}: not named <issue>.<added|changed|fixed>.md")
            continue
        text = path.read_text(encoding="utf-8").strip("\n").rstrip()
        if not text.startswith("- ") or re.search(r"^#", text, re.MULTILINE):
            bad.append(
                f"{rel}: must be a markdown list starting with '- ', without headings"
            )
            continue
        found.append((path, match.group(1).capitalize(), text))
    return found, bad


def _split_sections(body: str) -> tuple[str, dict[str, list[str]]]:
    """Split a release section's body into the text before its first `###` and {name: [blocks]}."""
    parts = re.split(r"^### +(.+?)[ \t]*$", body, flags=re.MULTILINE)
    sections: dict[str, list[str]] = {}
    for name, text in zip(parts[1::2], parts[2::2]):
        if text.strip():
            sections.setdefault(name, []).append(text.strip("\n").rstrip())
    return parts[0].strip(), sections


def gather(version: str, root: Path = ROOT) -> list[str]:
    """Write the `## [version]` section and delete the fragments. Return the problems; empty means done."""
    if not SEMVER.match(version):
        return [
            f"{version!r} is not a semantic version (MAJOR.MINOR.PATCH, without a leading v)"
        ]
    fragments, bad = read_fragments(root)
    if bad:
        return bad
    path = root / "CHANGELOG.md"
    changelog = path.read_text(encoding="utf-8")
    if re.search(rf"^## \[{re.escape(version)}\]", changelog, re.MULTILINE):
        return [f"CHANGELOG.md already has a '## [{version}]' section"]
    heading = UNRELEASED.search(changelog)
    if not heading:
        return ["CHANGELOG.md has no '## [Unreleased]' heading"]
    following = re.compile(r"^## ", re.MULTILINE).search(changelog, heading.end())
    end = following.start() if following else len(changelog)

    intro, listed = _split_sections(changelog[heading.end() : end])
    sections: dict[str, list[str]] = {}
    for _, name, text in fragments:
        sections.setdefault(name, []).append(text)
    for name, blocks in listed.items():
        sections.setdefault(name, []).extend(blocks)
    if not sections and not intro:
        return ["nothing to release: no fragments and nothing under '## [Unreleased]'"]

    order = [n for n in SECTION_ORDER if n in sections] + [
        n for n in sections if n not in SECTION_ORDER
    ]
    blocks = [f"## [{version}]", *([intro] if intro else [])]
    blocks += [f"### {name}\n\n" + "\n".join(sections[name]) for name in order]
    release = "\n\n".join(blocks) + "\n"
    rest = changelog[end:]
    path.write_text(
        changelog[: heading.end()] + "\n" + release + (f"\n{rest}" if rest else ""),
        encoding="utf-8",
    )
    for fragment, _, _ in fragments:
        fragment.unlink()
    return []


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    found = gather(argv[0])
    for p in found:
        print(f"changelog gathering failed: {p}", file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
