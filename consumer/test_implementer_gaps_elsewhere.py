"""The implementer names the repo that owns a re-queued closure gap, and the fleet files the work there.

The closer re-queued two gaps to a template repo's implementer, which found they
lived in other repos (`pnpm.overrides` `browserslist`, an extra `undici` override),
returned COULD_NOT_COMPLETE "can't be completed from this repo", and the item went to `needs-human` with no way to
send the work where it belonged. On a closer-re-queued issue an implementer `### Out-of-scope blocker` block naming
another enabled repo is now filed there and the issue waits on it; a builder's or rebaser's block still files nothing.
"""
from __future__ import annotations

import pathlib
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from consumer import cross_repo, implement, pool, waiting
from consumer.owner_comments import OwnerInput
from consumer.transition import Item

REPO = "example-owner/biffo-template"
TARGET = "example-owner/biffo-platform-app"
GAPS = ["biffo-platform-app's apps/frontend/package.json pnpm.overrides carries an extra browserslist key"]

BLOCK = (
    "I made no changes: this milestone can't be completed from this repo.\n\n"
    "### Out-of-scope blocker\n"
    "Drop the extra browserslist override so pnpm.overrides matches the template\n"
    f"Repo: {TARGET}\n"
    "Evidence: apps/frontend/package.json on dev has browserslist@<4.28.7: \">=4.28.7 <5\"; the template has none.\n"
    "Proposed fix: remove the browserslist key from pnpm.overrides and regenerate the lockfile.\n\n"
    "VERDICT: COULD_NOT_COMPLETE"
)


class ImplementerGapsElsewhereTest(unittest.TestCase):
    def _run(self, implementer_output: str, requeued: list[str] | None, enabled=(REPO, TARGET)):
        """implement_issue() with every outside call stubbed; returns (outcome, mocks)."""
        with ExitStack() as stack:
            p = lambda target, **kw: stack.enter_context(patch(target, **kw))  # noqa: E731
            p("consumer.implement.route_to_open_pr", return_value=None)
            p("consumer.extensions.biffo.core_upgrade.is_staleness_issue", return_value=False)
            p("consumer.implement.checkout_new_branch", return_value=(Path("/tmp/fake-workdir"), "fleet/issue-2416"))
            p("consumer.implement.cleanup")
            p("consumer.implement.install_dependencies", return_value="ok")
            p("consumer.implement.env_for", return_value={})
            p("consumer.implement.owner_input", return_value=OwnerInput([], ""))
            p("consumer.epic_state.current_issue_labels", return_value=set())  # not an epic; unreadable labels defer
            p("consumer.implement.fetch_referenced_specs_section", return_value="")
            p("consumer.implement.fetch_gaps_section", return_value="")
            p("consumer.implement.fetch_requeued_gaps", return_value=requeued)
            p("consumer.implement.default_branch_ci_evidence", return_value="")
            mocks = {
                "run": p("consumer.implement.run_implement", return_value=("COULD_NOT_COMPLETE", implementer_output)),
                "file": p("consumer.cross_repo.file_cross_repo_issue", return_value=118),
                "filed": p("consumer.cross_repo.filed_elsewhere", return_value={}),
                "comment": p("consumer.cross_repo.post_issue_comment", return_value=True),
                "wait": p("consumer.waiting.wait_on", return_value=True),
                "fail": p("consumer.escalate.fail", return_value=True),
            }
            p("consumer.repos.load_enabled_repos", return_value=set(enabled))
            p("consumer.closure._is_epic", return_value=False)
            p("consumer.transition._write_issue", return_value=True)
            outcome = implement.implement_issue(REPO, 2416, "Confirm the shared-sync report is clean", "body", "dev")
        return outcome, mocks

    def test_a_block_naming_another_enabled_repo_on_requeued_gaps_is_filed_there_and_the_issue_waits(self):
        outcome, m = self._run(BLOCK, GAPS)

        m["run"].assert_called_once()  # no self-correction retry: the work is elsewhere
        target, title, body = m["file"].call_args.args[2:5]
        self.assertEqual(target, TARGET)
        self.assertIn("browserslist", title)
        self.assertIn("Found by the fleet's implementer", body)
        self.assertIn(f"https://github.com/{REPO}/issues/2416", body)
        m["wait"].assert_called_once()
        self.assertEqual(m["wait"].call_args.args[:3], (Item(REPO, 2416), [f"{TARGET}#118"], waiting.CLOSER_PENDING_REASON))
        m["fail"].assert_not_called()
        self.assertIn("remaining work filed in another repo", outcome)

    def test_no_block_on_requeued_gaps_still_goes_to_needs_human(self):
        outcome, m = self._run("I could not work out how to fix this.\n\nVERDICT: COULD_NOT_COMPLETE", GAPS)

        m["file"].assert_not_called()
        m["wait"].assert_not_called()
        self.assertEqual(m["fail"].call_args.args[1:3], ("implementer", "RETRIES_EXHAUSTED"))
        self.assertIn("needs-human", outcome)

    def test_a_block_on_ordinary_issue_work_files_nothing(self):
        outcome, m = self._run(BLOCK, None)  # not re-queued by the closer: a block is shown, never filed

        m["file"].assert_not_called()
        m["wait"].assert_not_called()
        m["fail"].assert_called_once()

    def test_a_block_naming_a_repo_the_fleet_does_not_run_goes_to_needs_human_naming_it(self):
        outcome, m = self._run(BLOCK, GAPS, enabled=(REPO,))

        m["file"].assert_not_called()
        m["wait"].assert_not_called()
        self.assertIn(TARGET, m["fail"].call_args.args[4])

    def test_a_block_naming_this_repo_only_as_this_is_not_filed(self):
        # `this` is the out-of-scope blocker's word for a repo-wide break (a failure, shown never filed); a follow-up
        # must name the repo in full (test_verifier_fail_and_followups covers that case).
        outcome, m = self._run(BLOCK.replace(TARGET, "this"), GAPS)

        m["file"].assert_not_called()
        m["fail"].assert_called_once()

    def test_the_brief_carries_the_routing_line_only_on_requeued_gaps(self):
        plain = implement.build_implement_brief("t", "b", Path("/w"))
        routed = implement.build_implement_brief("t", "b", Path("/w"), gap_routing=implement.ELSEWHERE_BRIEF)
        self.assertNotIn("If a closure gap's fix lies in ANOTHER repo", plain)
        self.assertIn("If a closure gap's fix lies in ANOTHER repo", routed)
        retry = implement.build_retry_brief("t", "b", Path("/w"), "failed", gap_routing=implement.ELSEWHERE_BRIEF)
        self.assertIn("If a closure gap's fix lies in ANOTHER repo", retry)


class DedupTest(unittest.TestCase):
    def test_an_open_issue_already_filed_for_this_source_and_repo_is_reused(self):
        with patch("consumer.cross_repo.filed_elsewhere", return_value={TARGET.lower(): 118}), \
                patch("consumer.cross_repo.file_cross_repo_issue") as filed, \
                patch("consumer.cross_repo.post_issue_comment") as comment:
            refs, failed = cross_repo.file_elsewhere(REPO, 2416, [(TARGET, "title", "body")], found_by="implementer")

        filed.assert_not_called()
        comment.assert_not_called()
        self.assertEqual((refs, failed), ([f"{TARGET}#118"], []))


class BuilderAndRebaserFileNothingTest(unittest.TestCase):
    def test_builder_and_rebaser_never_reach_the_cross_repo_filer(self):
        # Their blocks are CI/fleet failures (stop-and-show): shown with the item, never filed.
        root = pathlib.Path(__file__).resolve().parent
        for name in ("build.py", "rebase.py"):
            text = (root / name).read_text()
            for filer in ("file_elsewhere", "file_followups", "parse_elsewhere_blocks", "_route_elsewhere",
                          "file_cross_repo_issue"):
                self.assertNotIn(filer, text, f"{name} must not file out-of-scope blocks ({filer})")


class ImplementerBlockedByTest(ImplementerGapsElsewhereTest):
    BLOCKED = ("Issue is blocked.\n\n### Blocked by\nexample-owner/biffo-platform-app#125\n\n"
               "VERDICT: COULD_NOT_COMPLETE")

    def _blocked(self, state):
        with patch("consumer.waiting.read_target", return_value=state), \
                patch("consumer.implement._release_claim") as release:
            outcome, m = self._run(self.BLOCKED, None)
        return outcome, m, release

    def test_blocked_by_an_open_issue_records_a_wait_and_does_not_retry_or_park(self):
        outcome, m, release = self._blocked({"state": "open", "labels": [], "is_pr": False})

        m["run"].assert_called_once()
        self.assertEqual(m["wait"].call_args.args[:2], (Item(REPO, 2416), [(TARGET, 125)]))
        m["fail"].assert_not_called()
        release.assert_called_once()
        self.assertIn("waiting", outcome)

    def test_blocked_by_a_closed_issue_takes_the_could_not_complete_path(self):
        outcome, m, _ = self._blocked({"state": "closed", "labels": [], "is_pr": False})

        m["wait"].assert_not_called()
        self.assertEqual(m["fail"].call_args.args[1:3], ("implementer", "RETRIES_EXHAUSTED"))

    def test_blocked_by_an_unreadable_issue_defers_and_is_not_the_implementers_failure(self):
        with self.assertRaises(pool.RecordUnread):
            self._blocked(waiting.COULD_NOT_READ)
        pool.clear_deferred()

    def test_blocked_by_a_missing_issue_takes_the_could_not_complete_path(self):
        _, m, _ = self._blocked(waiting.NOT_FOUND)

        m["wait"].assert_not_called()
        m["fail"].assert_called_once()


if __name__ == "__main__":
    unittest.main()
