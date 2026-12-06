"""Changelog fragments (`changelog.d/`): two branches adding one each merge cleanly, the release
gathering script turns them into the `## [X.Y.Z]` section that `check_release.py` accepts, and CI
rejects any other edit of `CHANGELOG.md` (`check_changelog_edit.py`)."""

import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent


def load(name):
    spec = importlib.util.spec_from_file_location(name, REPO / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gather_changelog = load("gather_changelog")
check_release = load("check_release")
check_changelog_edit = load("check_changelog_edit")

CHANGELOG = """# Changelog

## [Unreleased]

### Fixed

- Listed fix, over
  two lines.

### Changed

- Listed change.

### Fixed

- Second listed fix.

## [0.1.0]

First release.
"""


class Scratch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.write("CHANGELOG.md", CHANGELOG)
        self.write("pyproject.toml", '[project]\nversion = "0.2.0"\n')
        self.write("changelog.d/README.md", "# Changelog fragments\n")

    def write(self, rel, text):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def names(self):
        return sorted(p.name for p in (self.root / "changelog.d").iterdir())

    def git(self, *args):
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.com",
        }
        proc = subprocess.run(
            ["git", *args],
            cwd=self.root,
            check=False,
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(proc.returncode, 0, f"git {args}: {proc.stdout}{proc.stderr}")

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)


class MergeTest(Scratch):
    def test_two_branches_that_each_add_a_fragment_merge_into_main(self):
        self.git("init", "-q", "-b", "main")
        self.commit("base")
        for issue in (11, 12):
            self.git("checkout", "-q", "-b", f"issue-{issue}", "main")
            self.write(f"changelog.d/{issue}.fixed.md", f"- Fix for {issue}.\n")
            self.commit(f"issue {issue}")
        self.git("checkout", "-q", "main")
        for issue in (11, 12):
            self.git("merge", "-q", "--no-ff", "--no-edit", f"issue-{issue}")
        self.assertEqual(self.names(), ["11.fixed.md", "12.fixed.md", "README.md"])
        self.assertEqual(gather_changelog.gather("0.2.0", self.root), [])
        self.assertEqual(check_release.problems("v0.2.0", self.root), [])


class GatherTest(Scratch):
    def test_fragments_and_listed_entries_become_the_release_section(self):
        self.write("changelog.d/9.fixed.md", "- Fix nine.\n")
        self.write("changelog.d/100.fixed.md", "- Fix hundred,\n  over two lines.\n\n")
        self.write("changelog.d/12.added.md", "- New thing.\n- Another new thing.\n")
        self.assertTrue(check_release.problems("v0.2.0", self.root))
        self.assertEqual(gather_changelog.gather("0.2.0", self.root), [])
        self.assertEqual(
            (self.root / "CHANGELOG.md").read_text(),
            """# Changelog

## [Unreleased]

## [0.2.0]

### Added

- New thing.
- Another new thing.

### Changed

- Listed change.

### Fixed

- Fix hundred,
  over two lines.
- Fix nine.
- Listed fix, over
  two lines.
- Second listed fix.

## [0.1.0]

First release.
""",
        )
        self.assertEqual(self.names(), ["README.md"])
        self.assertEqual(check_release.problems("v0.2.0", self.root), [])

    def test_the_next_release_is_gathered_above_the_last(self):
        self.assertEqual(gather_changelog.gather("0.2.0", self.root), [])
        self.write("changelog.d/13-followup.changed.md", "- Later change.\n")
        self.assertEqual(gather_changelog.gather("0.3.0-rc.1", self.root), [])
        self.assertIn(
            "## [Unreleased]\n\n## [0.3.0-rc.1]\n\n### Changed\n\n- Later change.\n\n## [0.2.0]\n",
            (self.root / "CHANGELOG.md").read_text(),
        )

    def refused(self, version):
        before = (self.root / "CHANGELOG.md").read_text(), self.names()
        found = gather_changelog.gather(version, self.root)
        self.assertEqual(
            ((self.root / "CHANGELOG.md").read_text(), self.names()), before
        )
        self.assertTrue(found)
        return "\n".join(found)

    def test_a_bad_fragment_is_refused_and_nothing_is_touched(self):
        for name, text in (
            ("14.fix.md", "- x\n"),
            ("notes.txt", "- x\n"),
            ("14.fixed.md", ""),
            ("14.fixed.md", "No list.\n"),
            ("14.fixed.md", "- x\n\n## [9.9.9]\n"),
        ):
            with self.subTest(name=name, text=text):
                self.write("changelog.d/1.fixed.md", "- Good.\n")
                self.write(f"changelog.d/{name}", text)
                self.assertIn(f"changelog.d/{name}", self.refused("0.2.0"))
                (self.root / "changelog.d" / name).unlink()

    def test_a_bad_or_released_version_is_refused(self):
        self.write("changelog.d/1.fixed.md", "- Good.\n")
        self.assertIn("semantic version", self.refused("v0.2.0"))
        self.assertIn("already has", self.refused("0.1.0"))

    def test_an_empty_release_is_refused(self):
        self.write("CHANGELOG.md", "# Changelog\n\n## [Unreleased]\n\n## [0.1.0]\n")
        self.assertIn("nothing to release", self.refused("0.2.0"))

    def test_the_command_runs_as_documented(self):
        scripts = self.root / "scripts"
        scripts.mkdir()
        for name in ("gather_changelog.py", "check_release.py"):
            shutil.copy2(REPO / "scripts" / name, scripts / name)
        self.write("changelog.d/1.added.md", "- Thing.\n")
        for argv in (
            ["scripts/gather_changelog.py", "0.2.0"],
            ["scripts/check_release.py", "v0.2.0"],
        ):
            proc = subprocess.run(
                [sys.executable, *argv],
                cwd=self.root,
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)


class ChangelogEditTest(Scratch):
    """The pull request is checked as CI sees it: its merge into main, compared with main (HEAD^1)."""

    def setUp(self):
        super().setUp()
        self.write("pyproject.toml", '[project]\nversion = "0.1.0"\n')
        self.git("init", "-q", "-b", "main")
        self.commit("base")
        self.git("checkout", "-q", "-b", "pr")

    def merged(self):
        self.commit("pr")
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--no-ff", "--no-edit", "pr")
        return check_changelog_edit.problems("HEAD^1", self.root)

    def edit_changelog(self, old, new):
        self.assertIn(old, CHANGELOG)
        self.write("CHANGELOG.md", CHANGELOG.replace(old, new))

    def assertRejected(self, found):
        self.assertEqual(len(found), 1, found)
        self.assertIn("changelog.d/<issue>", found[0])

    def test_a_fragment_passes(self):
        self.write("changelog.d/1.fixed.md", "- Fix.\n")
        self.assertEqual(self.merged(), [])

    def test_an_entry_added_to_the_changelog_is_rejected(self):
        self.edit_changelog("- Listed change.", "- Mine.\n- Listed change.")
        self.assertRejected(self.merged())

    def test_a_section_for_another_version_is_rejected(self):
        self.edit_changelog("## [0.1.0]", "## [0.2.0]\n\n## [0.1.0]")
        self.assertRejected(self.merged())

    def test_a_version_bump_with_a_hand_edit_is_rejected(self):
        self.write("pyproject.toml", '[project]\nversion = "0.2.0"\n')
        self.edit_changelog("First release.", "The first release.")
        self.assertRejected(self.merged())

    def test_a_gathered_release_passes(self):
        self.write("pyproject.toml", '[project]\nversion = "0.2.0"\n')
        self.assertEqual(gather_changelog.gather("0.2.0", self.root), [])
        self.assertEqual(self.merged(), [])

    def test_a_changelog_edit_on_main_is_not_charged_to_an_open_pull_request(self):
        self.write("changelog.d/1.fixed.md", "- Fix.\n")
        self.commit("pr work")
        self.git("checkout", "-q", "main")
        self.edit_changelog("First release.", "The first release.")
        self.commit("main moves")
        self.git("checkout", "-q", "pr")
        self.write("changelog.d/2.fixed.md", "- More.\n")
        self.assertEqual(self.merged(), [])

    def test_the_command_exits_non_zero_on_a_rejected_edit_or_an_unreadable_base(self):
        scripts = self.root / "scripts"
        scripts.mkdir()
        for name in ("check_changelog_edit.py", "check_release.py"):
            shutil.copy2(REPO / "scripts" / name, scripts / name)
        self.edit_changelog("- Listed change.", "- Mine.")
        self.assertRejected(self.merged())
        for base, said in (("HEAD^1", "changelog check failed"), ("no-such-ref", "")):
            proc = subprocess.run(
                [sys.executable, "scripts/check_changelog_edit.py", base],
                cwd=self.root,
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 1, proc.stderr)
            self.assertIn(said, proc.stderr)

    def test_ci_runs_it_in_the_required_unit_suite_check(self):
        workflow = yaml.safe_load(
            (REPO / ".github" / "workflows" / "ci.yml").read_text()
        )
        steps = workflow["jobs"]["unit-suite"]["steps"]
        checkout = next(s for s in steps if "checkout" in s.get("uses", ""))
        self.assertEqual(checkout["with"]["fetch-depth"], 2)
        runs = [s.get("run") for s in steps]
        command = (
            "uv run --no-project --python 3.13 scripts/check_changelog_edit.py HEAD^1"
        )
        self.assertIn(command, runs)
        # The runner's own python3 may predate tomllib, so the job brings its interpreter.
        before = steps[: runs.index(command)]
        self.assertTrue(any("setup-uv" in s.get("uses", "") for s in before))


class ThisRepoTest(unittest.TestCase):
    def test_the_committed_fragments_are_valid(self):
        self.assertEqual(gather_changelog.read_fragments(REPO)[1], [])

    def test_the_committed_tree_gathers_into_a_release_that_passes_the_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy2(REPO / "CHANGELOG.md", root / "CHANGELOG.md")
            shutil.copytree(REPO / "changelog.d", root / "changelog.d")
            (root / "pyproject.toml").write_text('[project]\nversion = "999.0.0"\n')
            # So there is something to release just after a release has emptied the tree.
            (root / "changelog.d" / "0.fixed.md").write_text("- Example.\n")
            self.assertEqual(gather_changelog.gather("999.0.0", root), [])
            self.assertEqual(check_release.problems("v999.0.0", root), [])


if __name__ == "__main__":
    unittest.main()
