import unittest

from consumer.model_state import (UNMAPPABLE, ItemData, ModelState, Reference, classify,
                                  item_condition)

W = ModelState.WAITING


def issue(*labels, comments=(), refs=(), state="open", markers=()):
    return ItemData("issue", state, labels, comments, markers, refs)


def pr(*labels, comments=(), state="open", markers=(), rebase=False, refs=()):
    return ItemData("pr", state, labels, comments, markers, refs, rebase)


class MappingTest(unittest.TestCase):
    def test_ready(self):
        self.assertEqual(classify(issue("ready"))[0], ModelState.READY)

    def test_in_progress(self):
        self.assertEqual(classify(issue("fleet-in-progress"))[0], ModelState.WORKING)

    def test_an_issue_waiting_on_its_pr_waits_on_it(self):
        st, conds, _ = classify(issue("waiting", refs=[Reference("#5", "open", "wait")]))
        self.assertEqual((st, conds), (W, [item_condition("#5")]))

    def test_waiting(self):
        st, conds, _ = classify(issue("waiting", refs=[Reference("#4", "open", "wait"), Reference("repo#9", "closed", "wait")]))
        self.assertEqual(st, W)
        self.assertEqual(conds, [item_condition("#4"), item_condition("repo#9")])

    def test_needs_human_decision(self):
        for head in ("Reserved-decision options proposed -- labelled needs-human",
                     "Epic decomposition proposal"):
            self.assertEqual(classify(issue("needs-human", comments=["x", head]))[0], ModelState.DECISION)

    def test_needs_human_unmappable_with_first_line(self):
        st, _, reasons = classify(issue("needs-human", comments=["Blocker class: FLEET FAULT"]))
        self.assertIs(st, UNMAPPABLE)
        self.assertIn("Blocker class: FLEET FAULT", reasons[0])

    def test_a_pr_is_in_the_issue_states(self):
        self.assertEqual(classify(pr("waiting"))[0], W)
        self.assertEqual(classify(pr("needs-human", comments=["Reserved-decision options proposed"]))[0], ModelState.DECISION)
        self.assertEqual(classify(pr(rebase=True))[0], ModelState.WORKING)  # WORKING carries no label
        self.assertEqual(classify(pr())[0], ModelState.NEW)

    def test_a_retired_pr_hold_label_is_no_state(self):
        for lab in ("blocked-checks", "checks-failed", "blocked-behind", "blocked-conflict", "no-progress", "blocked"):
            self.assertEqual(classify(pr(lab))[0], ModelState.NEW)

    def test_epic(self):
        kids = [Reference("#2", "open", "wait"), Reference("#3", "closed", "wait")]
        st, conds, _ = classify(issue("epic", "waiting", refs=kids))
        self.assertEqual((st, len(conds)), (W, 2))
        self.assertEqual(classify(issue("epic", "needs-human", comments=["Epic decomposition proposal"]))[0],
                         ModelState.DECISION)

    def test_no_label_and_closed(self):
        self.assertEqual(classify(issue())[0], ModelState.NEW)
        self.assertEqual(classify(issue("ready", state="closed"))[0], ModelState.DONE)

    def test_ambiguous_labels(self):
        st, _, reasons = classify(issue("ready", "fleet-in-progress"))
        self.assertIs(st, UNMAPPABLE)
        self.assertIn("ambiguous", reasons[0])

    def test_pure_inputs_not_mutated(self):
        item = issue("ready")
        self.assertEqual(classify(item), classify(item))


class StuckFormsTest(unittest.TestCase):
    """Each stuck form as the classifier sees it (time-based forms are the collector's)."""

    def test_s1_in_progress_is_working(self):
        self.assertEqual(classify(issue("fleet-in-progress"))[0], ModelState.WORKING)

    def test_s3_record_marker_on_merged_pr_is_done(self):
        self.assertEqual(classify(pr(state="closed",
                                     markers=["fleet-record"]))[0], ModelState.DONE)

    def test_s5_epic_without_state_is_new_and_planned_by_the_migration(self):
        self.assertEqual(classify(issue("epic"))[0], ModelState.NEW)

    def test_s7_no_state_label_after_refused_cycle(self):
        st, _, _ = classify(issue(comments=["Refused: cycle would exceed label length"]))
        self.assertEqual(st, ModelState.NEW)

    def test_s8_epic_approved_and_deploy_failure_do_not_map(self):
        self.assertEqual(classify(issue("epic-approved", "deploy-failure"))[0], ModelState.NEW)

    def test_s9_needs_human_unknown_heading(self):
        st, _, reasons = classify(issue("needs-human", comments=["## Something new"]))
        self.assertIs(st, UNMAPPABLE)
        self.assertIn("## Something new", reasons[0])

    def test_s10_repeated_heading_does_not_change_state(self):
        c = ["Same heading"] * 3
        self.assertEqual(classify(issue("ready", comments=c))[0], ModelState.READY)


if __name__ == "__main__":
    unittest.main()
