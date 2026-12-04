import re
import unittest
from pathlib import Path

PLANNER = Path(__file__).resolve().parent.parent / ".claude" / "agents" / "planner.md"


class PlannerFormatTest(unittest.TestCase):
    def test_format_section_asks_for_labelled_done_when_lines(self):
        text = PLANNER.read_text()
        fmt = text.split("## What a good milestone looks like")[1].split("## Already-open issues")[0]
        self.assertIn("Done when (pre-merge):", fmt)
        self.assertIn("Verified after merge (fleet-owned):", fmt)
        self.assertIn("Live done when:", fmt)
        self.assertNotIn("<one paragraph", fmt)


if __name__ == "__main__":
    unittest.main()
