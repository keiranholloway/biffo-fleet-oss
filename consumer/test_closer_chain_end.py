"""A closer's pending wait on an item whose chain of waits ends at `needs-human` says so in the record's text."""

import unittest

from consumer import waiting
from consumer.test_waiting import REPO, FakeGitHub
from consumer.transition import Item

END = "o/other#225, which needs a person"


class RecordingGitHub(FakeGitHub):
    """FakeGitHub that also keeps each item's record comment as it would be written."""

    def __init__(self, issues):
        super().__init__(issues)
        self.bodies = {}

    def find_record(self, item):
        body = self.bodies.get((item.repo, item.number))
        return (1, waiting.parse_record(body)) if body else super().find_record(item)

    def write_record(self, item, cid, targets, reason, **extras):
        self.bodies[(item.repo, item.number)] = waiting.format_record(targets, reason, **extras)
        return super().write_record(item, cid, targets, reason, **extras)


def chain(last_labels):
    """o/r#1 <- o/other#228 <- o/other#231 <- o/other#416 <- o/other#225."""
    waits = {"labels": ["waiting"]}
    return {
        ("o/r", 1): {},
        ("o/other", 228): {**waits, "targets": [("o/other", 231)]},
        ("o/other", 231): {**waits, "targets": [("o/other", 416)]},
        ("o/other", 416): {**waits, "targets": [("o/other", 225)]},
        ("o/other", 225): {"labels": last_labels},
    }


class ChainEndTest(unittest.TestCase):
    def wait(self, issues, targets, reason=waiting.CLOSER_PENDING_REASON, **kw):
        with RecordingGitHub(issues) as gh:
            self.assertTrue(waiting.wait_on(Item(REPO, 1), targets, reason, **kw))
        return gh.bodies[("o/r", 1)]

    def test_a_closer_wait_whose_chain_ends_at_needs_human_names_that_item(self):
        body = self.wait(chain(["needs-human"]), ["o/other#228"])
        self.assertIn(f"o/other#228 ends at {END}", body)
        self.assertEqual(waiting.parse_record(body)["human_end"], {"o/other#228": ["o/other#225"]})

    def test_a_named_item_itself_at_needs_human_is_the_end(self):
        body = self.wait(chain(["needs-human"]), ["o/other#225"])
        self.assertIn(f"o/other#225 ends at {END}", body)

    def test_a_chain_that_does_not_end_at_needs_human_is_recorded_as_before(self):
        body = self.wait(chain(["ready"]), ["o/other#228"])
        self.assertEqual(body, waiting.format_record([("o/other", 228)], waiting.CLOSER_PENDING_REASON))

    def test_a_wait_the_closer_did_not_name_is_recorded_as_before(self):
        body = self.wait(chain(["needs-human"]), ["o/other#228"], "named by triage")
        self.assertNotIn("needs a person", body)

    def test_a_closed_item_ends_the_chain_without_a_person(self):
        issues = chain(["needs-human"])
        issues[("o/other", 416)]["state"] = "closed"
        self.assertNotIn("needs a person", self.wait(issues, ["o/other#228"]))

    def test_the_note_goes_with_its_target_and_stays_through_other_writes(self):
        body = self.wait(chain(["needs-human"]), ["o/other#228"])
        rec = waiting.parse_record(body)
        kept = waiting.format_record(rec["targets"], rec["reason"], **waiting._extras(rec))
        self.assertIn(END, kept)
        self.assertNotIn("needs a person", waiting.format_record([], rec["reason"], **waiting._extras(rec)))


if __name__ == "__main__":
    unittest.main()
