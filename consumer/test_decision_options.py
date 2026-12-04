import unittest

from consumer.decision_options import parse_decision_options

DECISION = "Decision: Which dedup window applies to a reopened report?\n\n"


def block(i, rec=False):
    mark = " **Recommended**" if rec else ""
    return f"### Option: Opt{i}{mark}\nChoosing {i} means thing {i}.\n\n"


def text(n, rec_at=(1,), decision=DECISION):
    return decision + "".join(block(i, i in rec_at) for i in range(1, n + 1)) + "VERDICT: OPTIONS"


class ParseDecisionOptionsTest(unittest.TestCase):
    def test_counts(self):
        for n, ok in [(1, False), (2, True), (3, True), (4, True), (5, False)]:
            with self.subTest(n=n):
                self.assertEqual(parse_decision_options(text(n)) is not None, ok)

    def test_fields(self):
        r = parse_decision_options(text(2, rec_at=(2,)))
        self.assertEqual(r.decision, "Which dedup window applies to a reopened report?")
        self.assertEqual([o.name for o in r.options], ["Opt1", "Opt2"])
        self.assertEqual([o.recommended for o in r.options], [False, True])
        self.assertNotIn("VERDICT", r.options[-1].body)

    def test_marker_in_body(self):
        t = DECISION + "### Option: A\nDo a.\n\n### Option: B\n**Recommended** Do b.\n"
        r = parse_decision_options(t)
        self.assertEqual([o.recommended for o in r.options], [False, True])

    def test_missing_recommended(self):
        self.assertIsNone(parse_decision_options(text(3, rec_at=())))

    def test_duplicate_recommended(self):
        self.assertIsNone(parse_decision_options(text(3, rec_at=(1, 2))))

    def test_missing_decision(self):
        self.assertIsNone(parse_decision_options(text(2, decision="")))

    def test_decision_after_options_not_accepted(self):
        self.assertIsNone(parse_decision_options(text(2, decision="") + "\nDecision: late"))

    def test_malformed(self):
        for bad in ["", "garbage", "### Option:\n", DECISION + "### Option:\n\n### Option: B\nx",
                    DECISION + "### Option: A\n\n### Option: B **Recommended**\nx",
                    DECISION + "### Option A\nx\n### Option B\ny", None]:
            with self.subTest(bad=bad):
                self.assertIsNone(parse_decision_options(bad))


if __name__ == "__main__":
    unittest.main()
