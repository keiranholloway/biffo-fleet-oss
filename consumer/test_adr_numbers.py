"""Each ADR in design/ADR has its own number, so a reference to "ADR-NNNN" names exactly one record."""

from __future__ import annotations

import re
import unittest
from collections import defaultdict
from pathlib import Path

ADR_DIR = Path(__file__).resolve().parent.parent / "design" / "ADR"


class AdrNumbersTest(unittest.TestCase):
    def test_no_two_adrs_share_a_number(self):
        by_number = defaultdict(list)
        for path in sorted(ADR_DIR.glob("*.md")):
            by_number[path.name.split("-", 1)[0]].append(path.name)
        self.assertTrue(by_number, f"no ADRs found in {ADR_DIR}")
        self.assertEqual(
            {n: names for n, names in by_number.items() if len(names) > 1}, {}
        )

    def test_each_heading_carries_the_number_in_its_file_name(self):
        for path in sorted(ADR_DIR.glob("*.md")):
            with self.subTest(path.name):
                heading = path.read_text(encoding="utf-8").partition("\n")[0]
                number = re.match(r"\d{4}(?=-)", path.name)
                self.assertIsNotNone(
                    number, "file name does not start with a four-digit number"
                )
                self.assertTrue(
                    heading.startswith(f"# ADR-{number.group()}: "), heading
                )


if __name__ == "__main__":
    unittest.main()
