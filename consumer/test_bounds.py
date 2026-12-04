"""The bounds guard: fails on any code item missing from fleet-bounds.yml and on any stale
manifest entry (see consumer/bounds.py). Fixtures copy the real tree into a temp dir, grow
one vocabulary by one member, and prove the guard names it."""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest

from consumer import bounds

ROOT = bounds.REPO_ROOT


class RealTreeTest(unittest.TestCase):
    def test_code_and_manifest_agree(self):
        found = bounds.problems(ROOT)
        self.assertEqual(found, [], "\n" + "\n".join(found))

    def test_manifest_round_trips(self):
        data = bounds.snapshot(ROOT)
        self.assertEqual(bounds.parse_manifest(bounds.dump_manifest(data)), data)

    def test_numeric_ceilings_present(self):
        m = bounds.load_manifest(ROOT)
        self.assertNotIn("max_dependency_chain", m)
        self.assertIsInstance(m["max_recheck_attempts"], int)


class FixtureTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = os.path.join(self.tmp, "repo")
        shutil.copytree(ROOT, self.root, ignore=shutil.ignore_patterns(".git", "__pycache__", ".local", "webhook-venv"))
        self.assertEqual(bounds.problems(self.root), [], "fixture tree must start clean")

    def edit(self, rel, fn):
        path = os.path.join(self.root, rel)
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        new = fn(text)
        self.assertNotEqual(new, text, "fixture edit changed nothing")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(new)

    def append(self, rel, text):
        self.edit(rel, lambda t: t + text)

    def assertFails(self, *needles):
        found = bounds.problems(self.root)
        self.assertEqual(len(found), len(needles), found)
        for msg, needle in zip(found, needles):
            self.assertIn(needle, msg)
            self.assertIn("add it to fleet-bounds.yml through a bounds-change PR (owner sign-off), "
                          "or express it with an existing member", msg)

    def test_new_label(self):
        self.append("consumer/triage.py", "\n\ndef _x(r, n):\n    transition(Item(r, n), \"brand-new-state\")\n")
        found = bounds.problems(self.root)
        self.assertTrue(any("'brand-new-state'" in p and p.startswith("labels:") for p in found), found)
        self.assertTrue(all("add it to fleet-bounds.yml" in p for p in found))

    def test_new_label_constant(self):
        self.append("consumer/labels.py", "\nNEW_MARKER_LABEL = \"sneaky\"\n")
        self.assertFails("'sneaky'")

    def test_new_marker(self):
        self.append("consumer/triage.py", "\nNEW_MARKER = \"<!-- shiny-new-marker -->\"\n")
        self.assertFails("'shiny-new-marker'")

    def test_new_verdict_token(self):
        self.edit("verdict/triage_tokens.py", lambda t: t.replace('"VERIFY")', '"VERIFY", "SHRUG")', 1))
        self.assertFails("'triage:SHRUG'")

    def test_new_fleet_switch(self):
        self.append("consumer/triage.py", "\nimport os as _os\n_NEW = _os.environ.get(\"FLEET_BRAND_NEW_SWITCH\")\n")
        self.assertFails("'FLEET_BRAND_NEW_SWITCH'")

    def test_new_agent_file(self):
        with open(os.path.join(self.root, ".claude", "agents", "newcomer.md"), "w") as fh:
            fh.write("# newcomer\n")
        self.assertFails("'newcomer'")

    def test_new_handler(self):
        self.edit("consumer/poll.py", lambda t: t.replace(
            '    if event_type == "push":\n',
            '    if event_type == "release":\n        return None\n    if event_type == "push":\n', 1))
        self.assertFails("'release/*'")

    def test_new_check_primitive(self):
        self.edit("consumer/checks.py", lambda t: t.replace(
            'CHECKS = {', 'CHECKS = {\n    "novel_check": file_exists,', 1))
        self.assertFails("'novel_check'")

    def test_stale_manifest_entry(self):
        path = os.path.join(self.root, bounds.MANIFEST_NAME)
        with open(path, encoding="utf-8") as fh:
            m = bounds.parse_manifest(fh.read())
        m["labels"].append("ghost-label")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(bounds.dump_manifest(m))
        found = bounds.problems(self.root)
        self.assertEqual(len(found), 1, found)
        self.assertIn("'ghost-label'", found[0])
        self.assertIn("stale entry", found[0])


if __name__ == "__main__":
    unittest.main()
