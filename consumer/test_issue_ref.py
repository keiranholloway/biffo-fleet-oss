import unittest

from consumer.issue_ref import find_referenced_issue


class FindReferencedIssueTest(unittest.TestCase):
    def test_no_body_returns_none(self):
        self.assertIsNone(find_referenced_issue(None))
        self.assertIsNone(find_referenced_issue(""))

    def test_single_refs_is_found(self):
        self.assertEqual(find_referenced_issue("Some description.\n\nRefs #169\n"), 169)

    def test_case_insensitive(self):
        self.assertEqual(find_referenced_issue("refs #169"), 169)
        self.assertEqual(find_referenced_issue("REFS #169"), 169)

    def test_repeated_mentions_of_the_same_issue_still_resolve(self):
        self.assertEqual(find_referenced_issue("Refs #169.\n\nSee also Refs #169 above."), 169)

    def test_bare_hash_mentions_without_refs_keyword_are_ignored(self):
        # Guards against a body that mentions several issue numbers in running prose
        # with no "Refs" keyword on any of them: none of those should be mistaken
        # for the issue this PR addresses.
        self.assertIsNone(find_referenced_issue("See PR #164 and issue #189 for context."))

    def test_multiple_distinct_refs_is_ambiguous_and_returns_none(self):
        self.assertIsNone(find_referenced_issue("Refs #169. Also Refs #170."))

    def test_refs_pr_number_that_happens_to_look_like_an_issue_is_still_matched(self):
        # This function only extracts the number -- it cannot know whether #N is really
        # an issue or another PR; the caller (check_closure_from_merged_pr) is the one
        # that discovers that by trying to fetch it as an issue and failing gracefully.
        self.assertEqual(find_referenced_issue("Refs #2112"), 2112)


if __name__ == "__main__":
    unittest.main()


class QuotedIssueBodyTest(unittest.TestCase):
    QUOTED = "Refs #213\n\n## Defect\nRefs #182\n"

    def test_branch_resolves_to_its_issue(self):
        self.assertEqual(find_referenced_issue(self.QUOTED, "fleet/issue-213"), 213)

    def test_first_line_refs_wins_over_quoted_refs(self):
        self.assertEqual(find_referenced_issue(self.QUOTED), 213)

    def test_no_first_line_and_two_refs_is_none(self):
        self.assertIsNone(find_referenced_issue("text\nRefs #1\nRefs #2", "feature/x"))
