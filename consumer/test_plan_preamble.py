import json
import os
import unittest
from unittest.mock import MagicMock, patch

from consumer import closure, epic, live_done_when, open_pr_dependency, owner_only
from consumer.extensions.biffo import template_routing
from consumer.plan_preamble import shared_preamble_section, without_shared_preamble

INSTRUCTION = "Port every page from example-owner/source-repo at the head of its `main`."
OWNER_SENTENCE = "This is an owner action with no code to build, so do not dispatch an implementer."
# Everything a body's readers act on, none of which may count from above the first milestone.
ROUTING_PREAMBLE = (
    f"{INSTRUCTION}\n\n{OWNER_SENTENCE}\n\n"
    "Depends-on: M1\nRepo: o/other\nExisting: #9\n\n"
    "## Done when\n- the live end-to-end run passes on dev, see PR #77\n\n"
    "Verified after merge (fleet-owned): the pagination widget is deployed\n\n"
    "```\nan unclosed fence"
)
MILESTONES = (
    "### Milestone: A\nBuild A.\nDone when (pre-merge): a test passes.\n\n"
    "### Milestone: B\nBuild B.\nDepends-on: M1\n\n"
    "### Milestone: C\nBuild C.\nRepo: o/other\n\nVERDICT: PLAN"
)


def plan(preamble: str) -> str:
    return epic.format_plan_comment(f"{preamble}\n\n{MILESTONES}" if preamble else MILESTONES)


class Filing(unittest.TestCase):
    def approve(self, plan_comment: str):
        """({title: (repo, body)}, the waits recorded) for an approval of `plan_comment`."""
        filed, numbers = {}, iter(range(101, 120))

        def gh(args, **_):
            self.assertEqual(args[:3], ["gh", "issue", "create"])
            repo, title, body = (args[args.index(flag) + 1] for flag in ("--repo", "--title", "--body"))
            filed[title] = (repo, body)
            return MagicMock(returncode=0, stdout=f"https://github.com/{repo}/issues/{next(numbers)}\n", stderr="")

        with (
            patch("consumer.epic.current_issue_labels", return_value={"epic", "needs-human"}),
            patch("consumer.epic.epic_decision_phase", return_value=epic.PHASE_PLAN),
            patch("consumer.epic.find_latest_plan_comment", return_value=plan_comment),
            patch("consumer.epic._issue_text", return_value=""),
            patch("consumer.epic.load_enabled_repos", return_value={"o/r", "o/other"}),
            patch("consumer.epic.env_for", return_value=dict(os.environ)),
            patch("consumer.epic._run", side_effect=gh),
            patch("consumer.epic.post_issue_comment"),
            patch("consumer.waiting.wait_or_keep", return_value=True) as wait,
        ):
            epic.process_plan_approval("o/r", 4)
        return filed, [(c.args[0], c.args[1]) for c in wait.call_args_list]

    def test_every_filed_body_carries_the_shared_instruction_also_in_another_repo(self):
        filed, _ = self.approve(plan(INSTRUCTION))
        self.assertEqual([repo for repo, _ in filed.values()], ["o/r", "o/r", "o/other"])
        for _, body in filed.values():
            self.assertIn(f"> {INSTRUCTION}", body)
        self.assertIn("from the plan of o/r#4,", filed["C"][1])
        self.assertTrue(filed["C"][1].startswith("Part of o/r#4\n\n"))

    def test_the_fleets_boilerplate_is_not_filed(self):
        owner_posted = (
            f"{epic.PLAN_COMMENT_MARKER} -- reply **Approved** to create these milestones as real issues, "
            f"or comment with a question or a requested change to leave this open.\n\n{INSTRUCTION}\n\n"
            f"{MILESTONES}"
        )
        for comment in (plan(INSTRUCTION), owner_posted, owner_posted.replace("\n", "\r\n")):
            filed, _ = self.approve(comment)
            for _, body in filed.values():
                self.assertIn(INSTRUCTION, body)
                for boilerplate in ("Your action", epic.PLAN_COMMENT_MARKER, "**Approved**"):
                    self.assertNotIn(boilerplate, body)

    def test_a_plan_with_no_preamble_files_unchanged_bodies(self):
        filed, _ = self.approve(plan(""))
        self.assertEqual(
            {title: body for title, (_, body) in filed.items() if title != "C"},
            {
                "A": "Part of #4\n\nBuild A.\nDone when (pre-merge): a test passes.",
                "B": "Part of #4\n\nBuild B.",
            },
        )
        self.assertTrue(filed["C"][1].startswith("Part of o/r#4\n\nBuild C."))
        self.assertNotIn("Shared instructions", filed["C"][1])

    def test_a_preamble_changes_no_dependency_repo_or_owner_only_status(self):
        plain, plain_waits = self.approve(plan(""))
        filed, waits = self.approve(plan(ROUTING_PREAMBLE))
        self.assertEqual(waits, plain_waits)
        self.assertEqual({t: r for t, (r, _) in filed.items()}, {t: r for t, (r, _) in plain.items()})
        self.assertEqual(epic.parse_plan_existing(plan(ROUTING_PREAMBLE), "o/r"), {})
        for title, (_, body) in filed.items():
            before = plain[title][1]
            self.assertIn(INSTRUCTION, body)
            self.assertFalse(owner_only.is_owner_only(body))
            self.assertEqual(owner_only._DEPENDS_ON.findall(body), owner_only._DEPENDS_ON.findall(before))
            self.assertEqual(live_done_when.classify_issue_body(body), live_done_when.classify_issue_body(before))
            self.assertEqual(live_done_when.live_lines(body), live_done_when.live_lines(before))
            for read in (
                live_done_when.has_done_when_section,
                live_done_when.is_live_only,
                live_done_when.is_live_only_body,
            ):
                self.assertEqual(read(body), read(before), read.__name__)
            self.assertEqual(
                live_done_when.needs_live_retriage(title, body), live_done_when.needs_live_retriage(title, before)
            )
            self.assertFalse(open_pr_dependency.issue_references_pr(title, body, 77))
            self.assertIsNone(closure._covering_milestone("pagination widget", [("o/r#101", title, body)]))


class Section(unittest.TestCase):
    def test_only_the_section_is_removed_whatever_the_line_endings(self):
        body = f"Part of #4\n\n{shared_preamble_section(ROUTING_PREAMBLE, '#4')}Build A.\n\n> a quote of its own"
        for text in (body, body.replace("\n", "\r\n")):
            own = without_shared_preamble(text)
            self.assertNotIn(INSTRUCTION, own)
            self.assertEqual(" ".join(own.split()), "Part of #4 Build A. > a quote of its own")

    def test_a_bare_marker_line_keeps_the_instruction_under_it(self):
        text = f"## {epic.PLAN_COMMENT_MARKER}\n{INSTRUCTION}\n\n### Milestone: A\nx"
        self.assertEqual(epic.parse_plan_preamble(text), INSTRUCTION)


class OpenItemMatching(unittest.TestCase):
    """An open milestone matches by its own text, never by the shared section every milestone carries."""

    SHARED = "Record the source commit sha in ports.json for release v9.9.9 and update docs/shared.md."

    def rows(self, own: str):
        body = f"Part of #4\n\n{shared_preamble_section(self.SHARED, '#4')}{own}"
        return [{"number": 101, "title": "A", "body": body, "state": "OPEN"}]

    def test_covering_item(self):
        for own, expected in (("Build the login page.", None), (self.SHARED, "o/r#101")):
            with (
                patch("consumer.waiting._gh_json", return_value=self.rows(own)),
                patch("consumer.closure.trusted_issues", side_effect=lambda rows, **_: rows),
            ):
                found = closure._covering_item("o/r", 9, "the source commit sha recorded in ports.json")
            self.assertEqual(found, expected, own)

    def test_release_prerequisite(self):
        for own, expected in (("Build the login page.", []), (self.SHARED, ["#101"])):
            listing = MagicMock(returncode=0, stdout=json.dumps(self.rows(own)), stderr="")
            with (
                patch("consumer.open_pr_dependency._run", return_value=listing),
                patch("consumer.open_pr_dependency.env_for", return_value={}),
                patch("consumer.open_pr_dependency.trusted_issues", side_effect=lambda rows, **_: rows),
            ):
                found = open_pr_dependency.resolve_release_prerequisites("o/r", 9, "", ["release v9.9.9"])
            self.assertEqual(found, expected, own)

    def test_release_prerequisite_named_by_the_items_own_context(self):
        context = f"{shared_preamble_section('Release v9.9.9 is tracked in #50.', '#4')}Build the login page."
        with (
            patch("consumer.open_pr_dependency._run", return_value=MagicMock(returncode=0, stdout="[]", stderr="")),
            patch("consumer.open_pr_dependency.env_for", return_value={}),
            patch("consumer.open_pr_dependency._view_issue") as view,
        ):
            found = open_pr_dependency.resolve_release_prerequisites("o/r", 9, context, ["release v9.9.9"])
        self.assertEqual(found, [])
        view.assert_not_called()

    def test_template_issue_naming_paths(self):
        for own, expected in (("Build the login page.", None), (self.SHARED, 101)):
            with (
                patch.object(template_routing, "_list_template_issues", return_value=self.rows(own)),
                patch.object(template_routing, "trusted_issues", side_effect=lambda rows, **_: rows),
            ):
                self.assertEqual(template_routing.find_issue_naming_paths(["docs/shared.md"]), expected, own)


class LastMilestone(unittest.TestCase):
    def test_the_verdict_line_and_the_planners_footer_are_not_part_of_it(self):
        posted = epic.format_plan_comment("### Milestone: A\nBuild A.\n\nVERDICT: PLAN")
        for text in (posted, posted.replace("\n", "\r\n"), f"{posted}\n"):
            self.assertEqual(epic.parse_plan_comment(text), [("A", "Build A.")])

    def test_a_footer_like_line_inside_a_milestone_is_kept(self):
        body = "Sign the comment\n(via the tool's planner)\nthen post it."
        posted = epic.format_plan_comment(f"### Milestone: A\n{body}\n\nVERDICT: PLAN")
        self.assertEqual(epic.parse_plan_comment(posted), [("A", body)])


class GapMilestone(unittest.TestCase):
    def test_a_gap_milestone_carries_the_plans_preamble(self):
        with (
            patch("consumer.epic.find_latest_plan_comment", return_value=plan(INSTRUCTION)),
            patch("consumer.epic.env_for", return_value=dict(os.environ)),
            patch(
                "consumer.epic._run",
                return_value=MagicMock(returncode=0, stdout="https://github.com/o/r/issues/120\n", stderr=""),
            ) as run,
            patch("consumer.epic.post_issue_comment"),
            patch("consumer.waiting.wait_or_keep", return_value=True),
        ):
            epic.file_gap_milestone("o/r", 4, "Epic #4 gap: X", "Missing X.", "The closer")
        args = run.call_args.args[0]
        self.assertIn(f"> {INSTRUCTION}", args[args.index("--body") + 1])


if __name__ == "__main__":
    unittest.main()
