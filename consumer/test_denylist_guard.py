"""Guard: no deny-listed identifier appears in a tracked file's content or path.

The deny-list is a plain text file named by `$BIFFO_FLEET_DENYLIST`, kept outside the repo: one identifier
per line, `#` starts a comment, blank lines ignored, matched case-insensitively as a substring. The guard
is skipped when the variable is unset. A finding names the file, the line and the deny-list line number,
never the matched text (the deny-list's contents must not leak into logs). `CODEOWNERS` is exempt: it
legitimately names the owner. In the private checkout (one that still holds the export's private-only
paths) the live `enabled-repos.txt` is also left out of the tracked-tree test: the running poller reads it,
and scripts/export_public.py ships a neutral example in its place, which it scans. In the public tree
`enabled-repos.txt` is scanned like any other file.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
ENV_VAR = "BIFFO_FLEET_DENYLIST"
EXEMPT = frozenset({"CODEOWNERS"})
LIVE_ALLOW_LIST = "enabled-repos.txt"
PRIVATE_CHECKOUT_MARKERS = ("docs/implementation/", "design/implementation/")


def load_denylist(path: Path) -> list[tuple[int, str]]:
    """[(deny-list line number, lower-cased identifier)] for every non-blank, non-comment line."""
    out = []
    for n, raw in enumerate(path.read_text().splitlines(), 1):
        entry = raw.strip()
        if entry and not entry.startswith("#"):
            out.append((n, entry.lower()))
    return out


def scan(root: Path, files: list[str], denylist: list[tuple[int, str]]) -> list[str]:
    """Findings as 'file:line: deny-list line N'. Line 0 means the match is in the path itself."""
    findings = []
    for rel in files:
        if rel in EXEMPT:
            continue
        lowered_path = rel.lower()
        findings += [f"{rel}:0: deny-list line {n}" for n, ident in denylist if ident in lowered_path]
        path = root / rel
        if not path.is_file():
            continue
        try:
            text = path.read_text()
        except (UnicodeDecodeError, OSError):
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            lowered = line.lower()
            findings += [f"{rel}:{lineno}: deny-list line {n}" for n, ident in denylist if ident in lowered]
    return findings


def tracked_files() -> list[str]:
    out = subprocess.run(["git", "ls-files", "-z"], cwd=REPO, capture_output=True, text=True, check=True).stdout
    return [f for f in out.split("\0") if f]


def guarded_files(files: list[str]) -> list[str]:
    """The tracked files the guard scans here: all of them, less the live allow-list in the private checkout."""
    private = any(f.startswith(PRIVATE_CHECKOUT_MARKERS) for f in files)
    return [f for f in files if not (private and f == LIVE_ALLOW_LIST)]


class DenylistGuardTest(unittest.TestCase):
    @unittest.skipUnless(os.environ.get(ENV_VAR), f"{ENV_VAR} is not set")
    def test_no_tracked_file_or_path_carries_a_denied_identifier(self):
        denylist = load_denylist(Path(os.path.expanduser(os.environ[ENV_VAR])))
        findings = scan(REPO, guarded_files(tracked_files()), denylist)
        self.assertEqual(findings, [], "deny-listed identifier in a tracked file or path (file:line: deny-list line)")


class ScanTest(unittest.TestCase):
    """The scanner itself, against a throwaway tree and deny-list."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / "dirty.txt").write_text("fine\nowned by Example-Owner here\n")
        (self.root / "clean.txt").write_text("nothing to see\n")
        (self.root / "example-owner-notes.md").write_text("clean content\n")
        (self.root / "enabled-repos.txt").write_text("example-owner/repo\n")
        (self.root / "CODEOWNERS").write_text("* @example-owner\n")
        (self.root / "list.txt").write_text("# private names\n\nexample-owner\n")
        self.denylist = load_denylist(self.root / "list.txt")
        self.files = ["dirty.txt", "clean.txt", "example-owner-notes.md", "enabled-repos.txt", "CODEOWNERS"]

    def test_denylist_ignores_comments_and_blanks_and_keeps_line_numbers(self):
        self.assertEqual(self.denylist, [(3, "example-owner")])

    def test_a_file_containing_an_identifier_is_a_finding_with_file_line_and_list_line(self):
        self.assertIn("dirty.txt:2: deny-list line 3", scan(self.root, self.files, self.denylist))

    def test_a_file_without_one_passes(self):
        self.assertEqual(scan(self.root, ["clean.txt"], self.denylist), [])

    def test_a_path_match_is_a_finding_at_line_zero(self):
        self.assertEqual([f for f in scan(self.root, self.files, self.denylist) if f.startswith("example-owner-notes")],
                         ["example-owner-notes.md:0: deny-list line 3"])

    def test_exempt_files_are_not_scanned(self):
        self.assertEqual(scan(self.root, ["CODEOWNERS"], self.denylist), [])

    def test_the_allow_list_is_scanned_like_any_other_file(self):
        self.assertEqual(scan(self.root, ["enabled-repos.txt"], self.denylist), ["enabled-repos.txt:1: deny-list line 3"])

    def test_only_the_private_checkout_leaves_the_live_allow_list_out(self):
        public = ["enabled-repos.txt", "docs/index.md"]
        self.assertEqual(guarded_files(public), public)
        self.assertEqual(guarded_files([*public, "docs/implementation/a.md"]), ["docs/index.md", "docs/implementation/a.md"])

    def test_findings_never_contain_the_matched_text(self):
        for finding in scan(self.root, self.files, self.denylist):
            self.assertNotIn("Example-Owner".lower(), finding.split(":", 1)[1].lower())


if __name__ == "__main__":
    unittest.main()
