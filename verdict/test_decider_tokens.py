"""biffo-fleet#1282: a decider's finished proposal is not discarded because its last line, `VERDICT: OPTIONS`,
was left off. Rows from the five runs of 2026-12-06 that wrote full proposals with no verdict line."""
import unittest

from verdict.decider_tokens import extract


class DeciderVerdictTest(unittest.TestCase):
    ROWS = (
        ("the verdict line", "Decision: x\n\n### Option: A\nbody\n\nVERDICT: OPTIONS", "OPTIONS"),
        ("option blocks, no verdict line", "Decision: x\n\n### Option: A\nbody\n\n### Option: B **Recommended**\nb", "OPTIONS"),
        ("a No proposal line, no verdict line", "No proposal: the owner already answered.", "OPTIONS"),
        ("a checklist, no verdict line", "You need to: grant the permission.\n1. Open settings.", "OPTIONS"),
        ("prose only", "I changed nothing and am deliberately giving no verdict.", None),
        ("an option named only in prose", "There is no real ### Option: here, only a sentence.", None),
        ("empty", "", None),
    )

    def test_rows(self):
        for name, text, want in self.ROWS:
            with self.subTest(name):
                self.assertEqual(extract(text), want)


if __name__ == "__main__":
    unittest.main()
