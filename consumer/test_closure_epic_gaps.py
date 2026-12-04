import unittest
from pathlib import Path

from consumer import closure

MS = [("o/r#344", "Link fetching", "Fetch and ingest public page text for link items.")]


class EpicGapCoverageTest(unittest.TestCase):
    def test_gap_matching_open_milestone_is_covered(self):
        self.assertEqual(closure._covering_milestone("Link fetching not implemented", MS), "o/r#344")

    def test_unrelated_gap_is_not_covered(self):
        self.assertIsNone(closure._covering_milestone("Google Drive picker missing", MS))

    def test_brief_lists_open_milestones(self):
        brief = closure.build_closure_brief("Epic", "body", Path("/w"), open_milestones=MS)
        self.assertIn("o/r#344: Link fetching", brief)
        self.assertIn("Never report a gap", brief)


if __name__ == "__main__":
    unittest.main()
