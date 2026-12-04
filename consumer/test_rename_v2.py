"""The "v2" rename: the code writes `fleet-in-progress` and still recognises the old name; the startup
migration renames the label only where needed and does nothing on a second run."""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from consumer import branding, config, issue_state, startup_migration
from consumer.model_state import ItemData, ModelState, classify
from consumer.transition import Item, _write_issue_locked

NEW, OLD = "fleet-in-progress", "fleet-v2-in-progress"


class LabelRecognitionTest(unittest.TestCase):
    def test_the_state_constant_is_the_new_name(self):
        self.assertEqual(issue_state.STATE_IN_PROGRESS, NEW)
        self.assertIn(NEW, issue_state.ALL_ISSUE_STATE_LABELS)
        self.assertNotIn(OLD, issue_state.ALL_ISSUE_STATE_LABELS)

    def test_both_names_count_as_in_progress(self):
        self.assertTrue(issue_state.is_in_progress({NEW}))
        self.assertTrue(issue_state.is_in_progress({OLD, "bug"}))
        self.assertFalse(issue_state.is_in_progress({"ready"}))
        self.assertFalse(issue_state.is_in_progress(None))

    def test_classifier_maps_an_old_label_item_to_working(self):
        for label in (NEW, OLD):
            self.assertEqual(classify(ItemData("issue", "open", [label]))[0], ModelState.WORKING)
        self.assertEqual(classify(ItemData("issue", "open", [NEW, OLD]))[0], ModelState.WORKING)

    def test_transition_writes_the_new_label_and_removes_the_old_one(self):
        calls = []

        def fake_run(args, env=None):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, "", "")

        seen = iter([{"ready", OLD}, {NEW}])
        with patch("consumer.transition._labels_of", side_effect=lambda item: next(seen)), \
             patch("consumer.issue_state._run", side_effect=fake_run), \
             patch("consumer.issue_state.log"), patch("consumer.transition.env_for", return_value={}):
            self.assertTrue(_write_issue_locked(Item("o/r", 1), NEW))
        args = calls[0]
        self.assertEqual(args[args.index("--add-label") + 1], NEW)
        self.assertEqual([args[i + 1] for i, a in enumerate(args) if a == "--remove-label"], sorted(["ready", OLD]))

    def test_in_progress_listing_unions_both_names(self):
        def fake_run(args, env=None):
            label = args[args.index("--label") + 1]
            rows = {NEW: [{"number": 1}], OLD: [{"number": 2}, {"number": 1}]}[label]
            return subprocess.CompletedProcess(args, 0, json.dumps(rows), "")

        with patch("consumer.issue_state._run", side_effect=fake_run), patch("consumer.issue_state.env_for", return_value={}):
            self.assertEqual(issue_state.in_progress_issue_numbers("o/r"), {1, 2})
            self.assertEqual(issue_state.in_progress_count("o/r"), 2)

    def test_footer_uses_one_constant(self):
        self.assertEqual(branding.PRODUCT_NAME, "biffo-fleet")


class FakeLabels:
    """A tiny stand-in for `gh label list|edit`: per-repo label sets, recording the renames."""

    def __init__(self, repos: dict[str, set[str]]):
        self.repos, self.renames = repos, []

    def __call__(self, args, env=None):
        repo = args[args.index("--repo") + 1]
        if args[:3] == ["gh", "label", "list"]:
            return subprocess.CompletedProcess(args, 0, json.dumps([{"name": n} for n in sorted(self.repos[repo])]), "")
        if args[:3] == ["gh", "label", "edit"]:
            old, new = args[3], args[args.index("--name") + 1]
            self.repos[repo].discard(old)
            self.repos[repo].add(new)
            self.renames.append((repo, old, new))
            return subprocess.CompletedProcess(args, 0, "", "")
        raise AssertionError(args)


class LabelMigrationTest(unittest.TestCase):
    def test_renames_only_where_needed_and_is_idempotent(self):
        gh = FakeLabels({
            "o/old": {OLD, "ready"},        # needs the rename
            "o/new": {NEW, "ready"},        # already migrated
            "o/none": {"ready"},            # never had it
            "o/both": {OLD, NEW},           # both: left alone
        })
        with patch.object(startup_migration, "_run", side_effect=gh), \
             patch.object(startup_migration, "env_for", return_value={}), patch.object(startup_migration, "log"):
            first = startup_migration.migrate_in_progress_label(gh.repos)
            second = startup_migration.migrate_in_progress_label(gh.repos)
        self.assertEqual(first, {"o/old": "renamed", "o/new": "skipped", "o/none": "skipped", "o/both": "both"})
        self.assertEqual(gh.renames, [("o/old", OLD, NEW)])  # exactly one edit, on the first run
        self.assertEqual(second["o/old"], "skipped")
        self.assertEqual(gh.repos["o/old"], {NEW, "ready"})

    def test_unreadable_label_list_changes_nothing(self):
        bad = subprocess.CompletedProcess([], 1, "", "boom")
        with patch.object(startup_migration, "_run", return_value=bad), \
             patch.object(startup_migration, "env_for", return_value={}), patch.object(startup_migration, "log"):
            self.assertEqual(startup_migration.migrate_in_progress_label(["o/r"]), {"o/r": "unreadable"})


class PathMigrationTest(unittest.TestCase):
    def test_moves_an_existing_default_dir_once(self):
        with tempfile.TemporaryDirectory() as home:
            home_p = Path(home)
            old = home_p / ".cache" / "biffo-fleet-v2"
            (old / "work").mkdir(parents=True)
            (old / "work" / "keep").write_text("x")
            new = home_p / ".cache" / "biffo-fleet"
            browser_new = home_p / ".local/share/biffo-fleet/browser"
            browser_old = home_p / ".local/share/biffo-fleet-v2/browser"
            legacy = [(new, new, old), (browser_new, browser_new, browser_old)]
            with patch.object(startup_migration, "_legacy_defaults", return_value=legacy), \
                 patch.object(startup_migration, "log"):
                first = startup_migration.migrate_default_paths()
                second = startup_migration.migrate_default_paths()
            self.assertEqual(len(first), 1)
            self.assertEqual(second, [])
            self.assertTrue((new / "work" / "keep").exists())
            self.assertFalse(old.exists())

    def test_an_explicitly_configured_path_is_left_alone(self):
        with tempfile.TemporaryDirectory() as home:
            old = Path(home) / "biffo-fleet-v2"
            old.mkdir()
            new = Path(home) / "biffo-fleet"
            configured = old  # the operator pinned the old path
            with patch.object(startup_migration, "_legacy_defaults", return_value=[(configured, new, old)]), \
                 patch.object(startup_migration, "log"):
                self.assertEqual(startup_migration.migrate_default_paths(), [])
            self.assertTrue(old.exists())

    def test_defaults_are_the_new_names(self):
        cfg = config.Config()
        self.assertEqual(cfg.cache_dir.name, "biffo-fleet")
        self.assertEqual(cfg.browser_dir.parent.name, "biffo-fleet")


if __name__ == "__main__":
    unittest.main()
