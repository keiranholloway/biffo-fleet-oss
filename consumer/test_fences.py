"""A block of an agent's message does not end at a comment inside a fenced code block (#1426)."""

from __future__ import annotations

import unittest

from consumer import (
    closure_gaps,
    cross_repo,
    decide,
    decision_options,
    deploy_watch,
    dev_dispatch,
    epic,
    fences,
    implement,
    live_done_when,
    precondition,
    prosecutor_defects,
    prosecutor_remaining_scope,
    triage,
)
from consumer.prosecutor_confidence import parse_confidence_block

CODE = "```sh\n# build\n### all\nmake\n```"


class FencesTest(unittest.TestCase):
    def test_only_a_closed_fence_is_blanked_and_positions_are_kept(self):
        text = "a\r\n````\n```\n# x\n````\n```\n# stray\n``` not a closer\n"
        seen = fences.mask(text)
        self.assertEqual(len(seen), len(text))
        self.assertEqual(seen.split(), ["a", "```", "#", "stray", "```", "not", "a", "closer"])

    def test_every_block_parser_reads_past_a_fenced_comment(self):
        title_and_body = f"Title\nRepo: o/r\n{CODE}\nafter"
        blocker = cross_repo.parse_elsewhere_blocks(f"### Out-of-scope blocker\n{title_and_body}\n\nVERDICT: X")
        self.assertEqual(blocker, [("o/r", "Title", f"{CODE}\nafter")])
        dispatch = dev_dispatch.parse_blocks(f"### Dev workflow dispatch\n{CODE}\nRepo: o/r\nWorkflow: a.yml")
        self.assertEqual((dispatch[0].repo, dispatch[0].workflow), ("o/r", "a.yml"))
        blocked = precondition.parse_blocked(f"### Blocked by\n{CODE}\nCondition: item(o/r#9)")
        self.assertEqual(blocked.value, ("o/r", 9))
        self.assertIn("after", parse_confidence_block(f"### Confidence\nHIGH\n{CODE}\nafter")[1])
        for extract, heading in (
            (triage.extract_ask, "### Ask"),
            (triage.extract_reserved_decision, "### Reserved decision"),
            (implement.extract_instances, implement.INSTANCES_HEADING),
            (implement.extract_post_merge_items, implement.POST_MERGE_HEADING),
            (decide.bounds_change_section, "### Bounds change"),
        ):
            with self.subTest(heading):
                self.assertEqual(extract(f"{heading}\n{CODE}\nafter\n### Next\nno"), f"{CODE}\nafter")
        self.assertEqual(closure_gaps.extract_gaps(f"### Gaps\n- a\n{CODE}\n- b\nVERDICT: X")[-1], "b")

    def test_a_header_quoted_in_a_fence_neither_cuts_a_block_nor_adds_one(self):
        def quoted(header):
            return f"```\n{header}\no/r\nx\n```\nafter"

        for name, parse, header, block in (
            ("elsewhere", cross_repo.parse_elsewhere_blocks, "### Out-of-scope blocker", "T\nRepo: o/r\n"),
            ("file in", cross_repo.parse_cross_repo_blocks, "### File in: o/r", "T\n"),
            ("dispatch", dev_dispatch.parse_blocks, "### Dev workflow dispatch", "Repo: o/r\n"),
            ("defect", prosecutor_defects.parse_defect_blocks, "### Unrelated defect found", "T\n"),
            ("scope", prosecutor_remaining_scope.parse_scope_blocks, "### Remaining scope", "T\n"),
            ("milestone", epic.parse_plan_comment, "### Milestone: A", ""),
        ):
            with self.subTest(name):
                found = parse(f"{header}\n{block}{quoted(header)}")
                self.assertEqual(len(found), 1)
                if name != "dispatch":  # a dispatch keeps only its fields
                    self.assertIn("after", str(found[0]))
        diagnosis = deploy_watch.parse_diagnosis_block(f"### Diagnosis: T\n{quoted('### Diagnosis: U')}")
        self.assertIn("after", diagnosis[1])
        options = decision_options.parse_decision_options(
            f"Decision: which?\n### Option: A {decision_options.RECOMMENDED_MARKER}\n{quoted('### Option: Z')}\n"
            "### Option: B\ny")
        self.assertEqual([o.name for o in options.options], ["A", "B"])
        self.assertIn("after", options.options[0].body)

    def test_a_header_quoted_in_a_blocks_code_starts_no_block(self):
        def quoting(header):
            return f"{header}\nOne\nRepo: o/r\n```\n{header}\nquoted\nbody\n```\nafter"

        for parse, header in (
            (cross_repo.parse_cross_repo_blocks, "### File in: o/r"),
            (cross_repo.parse_elsewhere_blocks, "### Out-of-scope blocker"),
            (prosecutor_remaining_scope.parse_scope_blocks, "### Remaining scope"),
            (prosecutor_defects.parse_defect_blocks, "### Unrelated defect found"),
            (epic.parse_plan_comment, "### Milestone: m"),
        ):
            with self.subTest(header):
                blocks = parse(quoting(header))
                self.assertEqual(len(blocks), 1)
                self.assertIn("after", blocks[0][-1])
        diagnosis = deploy_watch.parse_diagnosis_block(quoting("### Diagnosis: d"))
        self.assertIn("after", diagnosis[1])
        options = decision_options.parse_decision_options(
            "Decision: which?\n### Option: a **Recommended**\n```\n### Option: q\n```\n### Option: b\ny"
        )
        self.assertEqual([o.name for o in options.options], ["a", "b"])

    def test_a_blocker_ends_at_a_verdict_line_only_when_nothing_of_it_follows(self):
        text = "### Out-of-scope blocker\nT\nRepo: o/r\nend with:\nVERDICT: DONE\nfix it"
        for tail in ("", "\n\nVERDICT: X", "\n\n### PR title\nx"):
            with self.subTest(tail):
                body = cross_repo.parse_elsewhere_blocks(text + tail)[0][2]
                self.assertEqual(body, "end with:\nVERDICT: DONE\nfix it")

    def test_own_evidence_reads_past_a_tilde_fence(self):
        found = live_done_when._own_evidence(
            "### Own evidence\n- a -- evidence: ran\n~~~\n# out\n~~~\n- b -- evidence: y"
        )
        self.assertEqual([item for item, _ in found], ["a", "b"])

    def test_a_block_quoted_whole_in_a_fence_still_ends_at_its_end(self):
        text = "```\n### Ask\nwhich?\nVERDICT: NOT_READY\n```"
        self.assertEqual(triage.extract_ask(text), "which?")
        text = f"```\n{implement.INSTANCES_HEADING}\n- a\n### Next\n```"
        self.assertEqual(implement.extract_instances(text), "- a")


if __name__ == "__main__":
    unittest.main()
