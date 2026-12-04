import unittest

from consumer.prosecutor_confidence import parse_confidence_block


class ParseConfidenceBlockTest(unittest.TestCase):
    def test_high(self):
        text = "reasoning\n\n### Confidence\nHIGH\nCould not run e2e; code is simple.\n\nVERDICT: UNVERIFIED"
        self.assertEqual(parse_confidence_block(text), ("HIGH", "Could not run e2e; code is simple."))

    def test_low(self):
        self.assertEqual(parse_confidence_block("### Confidence\nlow\nwhy")[0], "LOW")

    def test_stops_at_next_header(self):
        text = "### Confidence\nHIGH\nreason\n### Remaining scope\nt\nb"
        self.assertEqual(parse_confidence_block(text), ("HIGH", "reason"))

    def test_missing_or_unparseable_is_none(self):
        self.assertIsNone(parse_confidence_block(None))
        self.assertIsNone(parse_confidence_block("no block"))
        self.assertIsNone(parse_confidence_block("### Confidence\nMAYBE\nwhy"))
        self.assertIsNone(parse_confidence_block("### Confidence\n"))

    def test_duplicate_blocks_is_none(self):
        self.assertIsNone(parse_confidence_block("### Confidence\nHIGH\na\n### Confidence\nLOW\nb"))
