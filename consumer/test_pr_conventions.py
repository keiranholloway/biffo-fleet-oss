"""PRs the fleet opens follow the target repo's title and PR-template conventions (biffo-fleet#1408)."""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from consumer import config, decide, implement, pr_conventions

TEMPLATE = "## What and why\n<!-- say -->\n\n## Target branch\n\n## How it was tested"
FILLED = "## What and why\nFixes the README.\n\n## Target branch\ndev\n\n## How it was tested\nread it"


def done(rc=0, stdout="", stderr=""):
    return subprocess.CompletedProcess([], rc, stdout, stderr)


class Title(unittest.TestCase):
    def test_a_prefixed_issue_title_is_not_prefixed_again(self):
        title, _ = implement.build_pr_title_and_body(7, "docs(readme): explain setup", "b")
        self.assertEqual(title, "docs(readme): explain setup")
        self.assertEqual(implement.build_pr_title_and_body(7, "Add search", "b")[0], "feat: Add search")

    def test_configured_format(self):
        conventions = pr_conventions.Conventions(title_format="{type}: {subject} (#{issue}) [{title}]")
        self.assertEqual(conventions.title("", "fix: a {issue}", 7), "fix: a {issue} (#7) [fix: a {issue}]")

    def test_title_written_to_the_contributing_guide_is_kept(self):
        conventions = pr_conventions.Conventions(guide="CONTRIBUTING.md")
        self.assertEqual(conventions.title("[APP-7] Add search", "Add search", 7), "[APP-7] Add search")
        self.assertEqual(conventions.title("", "Add search", 7), "feat: Add search")


class Body(unittest.TestCase):
    def test_the_body_follows_the_template_and_does_not_copy_the_issue(self):
        conventions = pr_conventions.Conventions(template=TEMPLATE)
        _, body = implement.build_pr_title_and_body(7, "t", "ISSUE TEXT", conventions=conventions, written_body=FILLED)
        self.assertTrue(body.startswith("Refs #7\n\n## What and why\n"))
        self.assertIn("## How it was tested\nread it", body)
        self.assertNotIn("ISSUE TEXT", body)

    def test_an_unfilled_or_partial_template_keeps_every_section(self):
        for written in ("", "## What and why\nonly this"):
            body = pr_conventions.filled_template(TEMPLATE, written)
            self.assertIn("## Target branch", body)
            self.assertIn("did not fill in", body)

    def test_no_closing_keyword_stays_live_anywhere_in_the_title_or_body(self):
        owner = [{"body": "resolves #3", "url": "u", "author": {"login": "o"}}]
        title, body = implement.build_pr_title_and_body(
            7, "t", "Closed: o/r#2", "- fixes #4", owner, "fix #1 crash", "Fixes https://github.com/o/r/issues/5",
            "- close GH-6", written_body="")
        self.assertEqual(title, "feat: fix `#1` crash")
        for part in ("resolves `#3`", "Closed: `o/r#2`", "fixes `#4`",
                     "Fixes `https://github.com/o/r/issues/5`", "close `GH-6`"):
            self.assertIn(part, body)
        self.assertEqual(pr_conventions.neutralise_closing(body), body)
        _, body = implement.build_pr_title_and_body(
            7, "t", "", conventions=pr_conventions.Conventions(template=TEMPLATE), written_body=f"{FILLED}\nCloses #7")
        self.assertIn("Closes `#7`", body)


class MessagePastedIntoTheBody(unittest.TestCase):
    """biffo-fleet#1421: a whole final message in the body carries none of what was addressed to the fleet."""

    MESSAGE = (f"Done. This fixes #7 once released.\n\n### PR title\n\nfeat: x\n\nRelease, then check.\n\n"
               f"<pr-body>\n{FILLED}\n</pr-body>\n\n### Instances of this cause\n- a.py: fixed\n\n"
               "VERDICT: DONE_PENDING_POST_MERGE")

    def test_the_post_merge_fallback_does_not_repeat_the_body(self):
        items = implement.extract_post_merge_items(self.MESSAGE)
        self.assertEqual(items, "Done. This fixes #7 once released.\n\nRelease, then check.")
        _, body = implement.build_pr_title_and_body(
            7, "t", "", items, instances=implement.extract_instances(self.MESSAGE),
            conventions=pr_conventions.Conventions(template=TEMPLATE),
            written_body=pr_conventions.extract_body(self.MESSAGE))
        self.assertIn("This fixes `#7` once released.", body)
        for once in ("## Target branch", "- a.py: fixed"):
            self.assertEqual(body.count(once), 1)
        for gone in ("<pr-body>", "</pr-body>", "### PR title", "feat: x", "VERDICT:"):
            self.assertNotIn(gone, body)

    def test_a_lead_is_filtered_and_keeps_its_instances(self):
        _, body = implement.build_pr_title_and_body(7, "t", "", lead=self.MESSAGE)
        self.assertIn("- a.py: fixed", body)
        for gone in ("<pr-body>", "## Target branch", "### PR title", "VERDICT:", "fixes #7"):
            self.assertNotIn(gone, body)

    def test_an_unclosed_block_loses_only_its_tag_and_an_empty_heading_is_not_repeated(self):
        text = "### Verified after merge\n\n### Release\n- tag it\n<pr-body>\nthen deploy"
        self.assertEqual(implement.extract_post_merge_items(text), "### Release\n- tag it\nthen deploy")

    def test_extract_body_keeps_headings_and_is_not_swallowed_by_other_sections(self):
        text = f"### Instances of this cause\n- one\n<pr-body>\n{FILLED}\n</pr-body>\nVERDICT: DONE"
        self.assertEqual(pr_conventions.extract_body(text), FILLED)
        self.assertEqual(implement.extract_instances(text), "- one")


class Load(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def write(self, rel, text):
        (self.dir / rel).parent.mkdir(parents=True, exist_ok=True)
        (self.dir / rel).write_text(text)

    def test_nothing_documented_asks_for_nothing(self):
        conventions = pr_conventions.load(self.dir, "o/r")
        self.assertEqual(conventions, pr_conventions.Conventions())
        self.assertEqual(pr_conventions.brief_section(conventions), "")

    def test_the_repo_files_reach_the_brief(self):
        self.write(".github/pull_request_template.md", TEMPLATE)
        self.write("CONTRIBUTING.md", "rules")
        brief = pr_conventions.brief_section(pr_conventions.load(self.dir, "o/r"))
        for part in ("CONTRIBUTING.md", "### PR title", "## Target branch", "<pr-body>"):
            self.assertIn(part, brief)

    def test_configured_format_and_template_path(self):
        self.write("tpl/pr.md", "## Mine")
        cfg = config.from_dict({"pr": {"title_format": {"o/r": "{subject}"}, "template": {"o/r": "tpl/pr.md"}}})
        with patch("consumer.config.get", return_value=cfg):
            conventions = pr_conventions.load(self.dir, "o/r")
        self.assertEqual((conventions.title_format, conventions.template), ("{subject}", "## Mine"))

    def test_a_template_outside_the_checkout_is_not_read(self):
        outside = tempfile.NamedTemporaryFile("w", delete=False)
        outside.write("secret")
        outside.close()
        self.addCleanup(Path(outside.name).unlink)
        (self.dir / "pull_request_template.md").symlink_to(outside.name)
        self.assertEqual(pr_conventions.load(self.dir, "o/r").template, "")


class CommitAndMerge(unittest.TestCase):
    def run_commit(self, commit_results):
        calls = []
        results = list(commit_results)

        def fake(args, **_):
            calls.append(args)
            if args[:2] == ["git", "commit"]:
                return results.pop(0)
            if args[:2] == ["git", "status"]:
                return done(stdout=" M f\n")
            return done(stdout="https://github.com/o/r/pull/9\n")

        with patch("consumer.implement._run", fake), \
                patch("consumer.implement.collect_trailers", return_value=[]), \
                patch("consumer.implement.untrack_dispatch_status"), \
                patch("consumer.implement.push_env", return_value=({}, "")), \
                patch("consumer.implement.abandoned_branch_lease", return_value=[]):
            implement._commit_push_and_open_pr(Path("/w"), "b", "o/r", 7, "docs: x", "main", "", "", None, "", "", {})
        return calls

    def test_the_commit_subject_is_the_pr_title(self):
        calls = self.run_commit([done()])
        commit = next(a for a in calls if a[:2] == ["git", "commit"])
        create = next(a for a in calls if a[:3] == ["gh", "pr", "create"])
        self.assertEqual(commit[3].splitlines()[0], "docs: x")
        self.assertEqual(create[create.index("--title") + 1], "docs: x")

    def test_a_subject_the_repos_commit_rules_refuse_does_not_block_the_work(self):
        calls = self.run_commit([done(1, stderr="subject must not be sentence-case [subject-case]"), done()])
        commits = [a[3].splitlines()[0] for a in calls if a[:2] == ["git", "commit"]]
        self.assertEqual(commits, ["docs: x", "feat: implement #7"])

    def test_the_squash_subject_is_the_pr_title(self):
        with patch("consumer.decide._run", return_value=done()) as run, patch("consumer.decide.env_for", return_value={}):
            decide.merge("o/r", 9, "sha", title="docs: x")
        args = run.call_args.args[0]
        self.assertEqual(args[args.index("--subject") + 1], "docs: x (#9)")


if __name__ == "__main__":
    unittest.main()
