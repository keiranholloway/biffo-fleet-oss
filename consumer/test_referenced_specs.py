import unittest
from pathlib import Path
from unittest import mock

from consumer import referenced_specs as rs
from consumer.triage import build_triage_brief


class ExtractTests(unittest.TestCase):
    def test_cases(self):
        body = "Re-filed from #542. See also acme/other#7 and original: #9, again #542, self #558"
        self.assertEqual(rs.extract_references(body, "o/r", 558), [("o/r", 542), ("acme/other", 7), ("o/r", 9)])

    def test_cap(self):
        self.assertEqual(len(rs.extract_references("#1 #2 #3 #4 #5", "o/r")), 3)

    def test_none(self):
        self.assertEqual(rs.extract_references("", "o/r"), [])
        self.assertEqual(rs.extract_references("## Heading no refs", "o/r"), [])

    def test_truncates(self):
        out = rs.format_referenced_specs_section([{"repo": "o/r", "number": 1, "body": "x" * 50000}])
        self.assertLess(len(out), rs.MAX_BODY_CHARS + 300)


class FixtureTests(unittest.TestCase):
    def test_refiled_style(self):
        def fake(repo, n):
            return {"title": "Spec", "body": "REAL SPEC FR-INS-04 Done when: x", "state": "OPEN", "stateReason": ""} if n == 542 else None
        with mock.patch.object(rs, "fetch_issue", fake):
            section = rs.fetch_referenced_specs_section("example-org/example-service", 558, "v1 re-file of #542")
        brief = build_triage_brief("t", "v1 re-file of #542", Path("/w"), "", section)
        self.assertIn("Referenced specs (read-only context)", brief)
        self.assertIn("REAL SPEC FR-INS-04", brief)

    def test_no_refs_unchanged(self):
        self.assertEqual(rs.fetch_referenced_specs_section("o/r", 1, "nothing"), "")


if __name__ == "__main__":
    unittest.main()
