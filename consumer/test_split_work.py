"""An issue too large for one implementer run is split into ordered issues, once (#1353)."""
from __future__ import annotations

import unittest
from unittest.mock import patch

from consumer import pool, split_work, waiting
from consumer.test_implementer_gaps_elsewhere import (
    GAPS,
    REPO,
    ImplementerGapsElsewhereTest,
)
from consumer.transition import Item

SPLIT = ("Too large for one run.\n\n"
         "### Part\nLabels check\nNeeds: none\nPort the labels check.\nDone when: its tests pass.\n\n"
         "### Part\nThe data file\nNeeds: 1\nWrite reliability.json.\n\n"
         "### Part\nThe page\nNeeds: 1, 2\nPort the page.\n\n"
         "VERDICT: COULD_NOT_COMPLETE")
PART_BODY = f"text\n\nPart 1 of 3 the fleet split from https://github.com/{REPO}/issues/1. Build only this part."


class ParseTest(unittest.TestCase):
    def test_parts_with_their_order(self):
        self.assertEqual(split_work.parse_parts(SPLIT), [
            ("Labels check", [], "Port the labels check.\nDone when: its tests pass."),
            ("The data file", [1], "Write reliability.json."),
            ("The page", [1, 2], "Port the page.")])

    def test_no_part_is_not_a_split(self):
        self.assertIsNone(split_work.parse_parts("I could not do it.\n\nVERDICT: COULD_NOT_COMPLETE"))

    def test_a_split_that_cannot_be_filed_says_why(self):
        def part(title="A", needs="Needs: none", body="do it"):
            return f"### Part\n{title}\n{needs}\n{body}\n\n"
        for name, text, why in (
                ("one part", part(), "2 to 6"),
                ("too many", "".join(part(str(n)) for n in range(7)), "2 to 6"),
                ("needs a later part", part(needs="Needs: 2") + part("B"), "not an earlier one"),
                ("needs itself", part() + part("B", "Needs: 2"), "not an earlier one"),
                ("needs in prose", part() + part("B", "Needs: the first"), "neither"),
                ("no needs line", part() + part("B", "do this", "and that"), "`Needs:` line"),
                ("no description", part() + part("B", body=""), "`Needs:` line"),
                ("same title", part() + part("a"), "same title")):
            with self.subTest(name):
                self.assertIn(why, split_work.parse_parts(text))

    def test_a_comment_in_a_fenced_block_does_not_end_a_part(self):
        body = "run:\n```sh\n# build\n## all\n### of it\nVERDICT: x\nmake\n```\n~~~\n# more\n~~~\nDone when: ok"
        parts = split_work.parse_parts(f"### Part\nA\nNeeds: none\n{body}\n\n### Part\nB\nNeeds: 1\ndo\n\nVERDICT: X")
        self.assertEqual(parts, [("A", [], body), ("B", [1], "do")])

    def test_a_heading_that_would_cut_a_part_short_refuses_the_split(self):
        good = "### Part\nB\nNeeds: none\ndo\n\n"
        cut = "### Part\nA\nNeeds: none\ndo\n{}\n- a\n\n"
        for heading in ("# build", "## Notes", "### Done when"):
            for text in (cut.format(heading) + good, good + cut.format(heading),
                         good + cut.format("```sh\n" + heading)):  # a fence never closed hides nothing
                with self.subTest(heading, text=text):
                    refused = split_work.parse_parts(text)
                    self.assertIn("cut short at the heading", refused)
                    self.assertIn(heading, refused)
        self.assertIn("cut short", split_work.parse_parts(cut.format("### PR title") + good))  # not the last part

    def test_a_part_header_in_a_fenced_block_does_not_split_a_part(self):
        body = "write:\n```\n### Part\nExample\nNeeds: none\nx\n```\nDone when: ok"
        nested = "````md\n```sh\nmake\n```\n### Part\n````"
        parts = split_work.parse_parts(f"### Part\nA\nNeeds: none\n{body}\n\n### Part\nB\nNeeds: 1\n{nested}")
        self.assertEqual(parts, [("A", [], body), ("B", [1], nested)])

    def test_fences_that_do_not_pair_never_hide_a_part(self):
        a, b = "### Part\nA\nNeeds: none\n{}\n\n", "### Part\nB\nNeeds: none\n{}\n\n"
        c = "### Part\nC\nNeeds: none\ndo\n"
        for name, text in (
                ("unclosed, then a block with a language", a.format("```\nx") + b.format("```sh\nmake\n```") + c),
                ("unclosed, then a bare block", a.format("```\nx") + b.format("```\nmake\n```") + c),
                ("stray before the first part", "```\n\n" + a.format("```\nmake\n```") + b.format("do") + c)):
            with self.subTest(name):
                self.assertIn("do not pair up", split_work.parse_parts(text))

    def test_a_verdict_line_inside_a_part_refuses_the_split(self):
        good = "### Part\nB\nNeeds: none\ndo\n\n"
        cut = "### Part\nA\nNeeds: none\nend with:\nVERDICT: DONE\n{}\n"
        for name, text in (("not the last part", cut.format("Done when: ok") + good),
                           ("at the end of an earlier part", cut.format("") + good),
                           ("last part", good + cut.format("Done when: ok") + "\nVERDICT: X"),
                           ("before the real verdict", good + cut.format("") + "VERDICT: X")):
            with self.subTest(name):
                self.assertIn("at the line `VERDICT: DONE`", split_work.parse_parts(text))
        self.assertEqual(len(split_work.parse_parts(SPLIT + "\n\n### PR title\nx")), 3)

    def test_a_part_header_in_a_fenced_block_is_part_of_the_body(self):
        body = "emit:\n```\n### Part\nX\nNeeds: none\nz\n```\nDone when: ok"
        parts = split_work.parse_parts(f"### Part\nA\nNeeds: none\n{body}\n\n### Part\nB\nNeeds: 1\ndo")
        self.assertEqual(parts, [("A", [], body), ("B", [1], "do")])

    def test_a_stray_fence_does_not_hide_a_later_header(self):
        def part(title, body):
            return f"### Part\n{title}\nNeeds: none\n{body}\n\n"
        for name, fenced in (("tagged", "```sh\nmake\n```"), ("bare", "```\nmake\n```")):
            with self.subTest(name):
                text = part("A", "```\ndo") + part("B", fenced) + part("C", "do")
                self.assertIn("do not pair up", split_work.parse_parts(text))
        self.assertEqual(len(split_work.parse_parts(part("A", "```\ndo") + part("B", "do"))), 2)

    def test_parts_all_inside_a_fence_are_refused_not_ignored(self):
        for fence in ("```", "````"):
            with self.subTest(fence):
                self.assertIn("inside a code block", split_work.parse_parts(f"{fence}\n{SPLIT}\n{fence}"))
        self.assertIsNone(split_work.parse_parts("the format:\n```\n### Part\n```"))

    def test_the_fleets_own_blocks_may_follow_the_last_part(self):
        for heading in ("### PR title", "### Instances of this cause", "### Out-of-scope blocker"):
            with self.subTest(heading):
                parts = split_work.parse_parts(SPLIT.replace("VERDICT:", f"{heading}\nx\n\nVERDICT:"))
                self.assertEqual(parts[-1], ("The page", [1, 2], "Port the page."))


class RouteTest(unittest.TestCase):
    """route(): what is filed and what waits on what."""

    def _route(self, filed=(118, 119, 120), existing=None, body="body", text=SPLIT, waits=True):
        with patch("consumer.prosecutor_remaining_scope.find_existing_fork", return_value=existing), \
                patch("consumer.cross_repo.file_cross_repo_issue", side_effect=list(filed)) as file, \
                patch("consumer.cross_repo.post_issue_comment", return_value=True) as comment, \
                patch("consumer.waiting.wait_or_keep", return_value=waits) as wait, \
                patch("consumer.closure._fleet_step_failed", return_value="NOT_CLOSE: failed") as fault:
            return split_work.route(REPO, 7, body, text), file, wait, comment, fault

    def test_the_parts_are_filed_in_order_and_the_issue_waits_on_all_of_them(self):
        (outcome, refused), file, wait, comment, fault = self._route()
        refs = [f"{REPO}#{n}" for n in (118, 119, 120)]
        self.assertEqual(refused, "")
        self.assertIn("split into", outcome)
        self.assertEqual([c.args[3] for c in file.call_args_list], ["Labels check", "The data file", "The page"])
        self.assertTrue(split_work.is_part(file.call_args_list[0].args[4]))
        self.assertIn(f"Depends-on: {refs[0]}, {refs[1]}", file.call_args_list[2].args[4])
        self.assertEqual([c.args[:2] for c in wait.call_args_list], [
            (Item(REPO, 119), refs[:1]), (Item(REPO, 120), refs[:2]), (Item(REPO, 7), refs)])
        self.assertEqual(wait.call_args.args[2], waiting.CLOSER_PENDING_REASON)  # then the closer checks the whole
        self.assertIn(refs[2], comment.call_args.args[2])
        fault.assert_not_called()

    def test_a_part_is_never_split_again(self):
        (outcome, refused), file, wait, _, _ = self._route(body=PART_BODY)
        self.assertIsNone(outcome)
        self.assertIn("not split again", refused)
        file.assert_not_called()
        wait.assert_not_called()

    def test_a_failed_filing_is_a_fleet_fault_naming_what_was_filed(self):
        (outcome, _), _, _, comment, fault = self._route(filed=(118, None))
        self.assertIn("failed", outcome)
        self.assertIn(f"{REPO}#118", fault.call_args.args[4])
        comment.assert_not_called()

    def test_a_wait_that_cannot_be_recorded_is_a_fleet_fault(self):
        (_, _), file, _, _, fault = self._route(waits=False)
        self.assertEqual(file.call_count, 2)  # stops at the first part whose wait is refused
        fault.assert_called_once()

    def test_a_part_with_the_issues_own_title_never_waits_on_itself(self):
        (_, _), file, wait, _, fault = self._route(existing=7)
        file.assert_not_called()
        wait.assert_not_called()
        fault.assert_called_once()

    def test_parts_already_filed_are_reused(self):
        with patch("consumer.prosecutor_remaining_scope.find_existing_fork", side_effect=[118, 119, 120]), \
                patch("consumer.cross_repo.file_cross_repo_issue") as file, \
                patch("consumer.waiting.wait_or_keep", return_value=True):
            refs, failed = split_work.file_parts(REPO, 7, split_work.parse_parts(SPLIT))
        self.assertEqual((len(refs), failed), (3, ""))
        file.assert_not_called()

    def test_unreadable_open_issues_file_nothing_and_defer(self):
        with patch("consumer.prosecutor_remaining_scope.find_existing_fork", return_value=split_work.COULD_NOT_READ), \
                patch("consumer.cross_repo.file_cross_repo_issue") as file, self.assertRaises(pool.RecordUnread):
            split_work.file_parts(REPO, 7, split_work.parse_parts(SPLIT))
        pool.clear_deferred()
        file.assert_not_called()


class ImplementTest(unittest.TestCase):
    """implement_issue() takes the split on the first attempt, and only where it is offered."""
    _run = ImplementerGapsElsewhereTest._run

    def test_a_split_ends_the_run_with_no_retry_and_no_fault(self):
        with patch("consumer.split_work.file_parts", return_value=([f"{REPO}#118", f"{REPO}#119"], "")):
            outcome, m = self._run(SPLIT, None)
        m["run"].assert_called_once()
        m["fail"].assert_not_called()
        self.assertEqual(m["wait"].call_args.args[:2], (Item(REPO, 2416), [f"{REPO}#118", f"{REPO}#119"]))
        self.assertIn("split into", outcome)

    def test_a_refused_split_is_retried_with_the_reason(self):
        _, m = self._run(SPLIT.replace("Needs: 1, 2", "Needs: 9"), None)
        self.assertEqual(m["run"].call_count, 2)
        self.assertIn("The split was not filed: part 3 needs", m["run"].call_args_list[1].args[1])
        m["file"].assert_not_called()

    def test_requeued_gaps_are_never_split(self):
        _, m = self._run(SPLIT, GAPS)
        m["file"].assert_not_called()
        self.assertNotIn("### Part", m["run"].call_args_list[0].args[1])

    def test_the_brief_offers_a_split_except_on_a_part(self):
        with patch("consumer.implement.agent_timeout_for", return_value=600):
            _, m = self._run("no", None)
        self.assertIn("### Part", m["run"].call_args_list[0].args[1])
        self.assertIn("about 10 minutes", m["run"].call_args_list[0].args[1])
        self.assertEqual(split_work.brief(PART_BODY, 10), "")


if __name__ == "__main__":
    unittest.main()
