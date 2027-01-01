"""Work the closer finds missing that belongs in another repo is filed there, and the source waits on it (owner: "file an issue"). A verifier finds that a downstream read omits some fields;
the fix is not in this repo, and the closer could otherwise only park the issue at needs-human."""
from __future__ import annotations

import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from consumer import run_item
from consumer._testing import no_decider
from consumer import closure, cross_repo, issue_state, waiting
from consumer.owner_comments import OwnerInput
from consumer.transition import Item

BLOCK = ("### Out-of-scope blocker\nRead omits some fields\nRepo: o/service\n"
         "Evidence: GET /api/v1/leads/{id} on dev has no ai_assessment keys\n"
         "Proposed fix: return ai_assessment, ai_assessment_at and ai_assessment_dismissed\n")

# As in test_closure: a write to `ready` reads the labels and the re-triage spends the budget; neither reaches gh here.
_PATCHES = [patch("consumer.transition._labels_of", return_value=set()),
            patch("consumer.poll.current_issue_labels", return_value={"ready"}),
            patch("consumer.budget.allow", return_value=True),
            # the closer reads the owner's comments and the item's labels; unreadable now defers, so say "none"
            patch("consumer.closure.owner_blocks_close", return_value=None),
            patch("consumer.closure.unanswered_owner_scope", return_value=[]),
            patch("consumer.epic_state.current_issue_labels", return_value=set())]


def setUpModule():
    for p in _PATCHES:
        p.start()


def tearDownModule():
    for p in _PATCHES:
        p.stop()


def _gh(created: list, state: str = "OPEN"):
    def run(args, env=None):
        if args[:3] == ["gh", "issue", "create"]:
            created.append(args)
            return subprocess.CompletedProcess(args, 0, "https://github.com/o/service/issues/55\n", "")
        if args[:3] == ["gh", "issue", "view"]:
            return subprocess.CompletedProcess(args, 0, f'{{"state":"{state}"}}', "")
        return subprocess.CompletedProcess(args, 1, "", "unexpected")
    return run


class ParseElsewhereBlocksTest(unittest.TestCase):
    def test_reads_repo_title_and_body(self):
        (repo, title, body), = cross_repo.parse_elsewhere_blocks(f"reasoning\n\n{BLOCK}\nVERDICT: NOT_CLOSE")
        self.assertEqual((repo, title), ("o/service", "Read omits some fields"))
        self.assertIn("Proposed fix: return ai_assessment", body)
        self.assertNotIn("VERDICT", body)

    def test_a_block_without_an_owner_repo_is_dropped(self):
        self.assertEqual(cross_repo.parse_elsewhere_blocks(BLOCK.replace("Repo: o/service", "Repo: this")), [])


@no_decider
class RouteElsewhereTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.waiting.find_record", return_value=(None, None))  # a readable item with no record
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.waiting.update_record", return_value=True)  # ... whose record can be written
        p.start()
        self.addCleanup(p.stop)

    def _run(self, text, comments=(), enabled=("o/r", "o/service"), state="OPEN", epic=False):
        created: list = []
        with patch("consumer.closure.env_for"), patch("consumer.closure.install_dependencies"), \
             patch("consumer.closure.cleanup"), patch("consumer.closure.checkout_pr", return_value=Path("/tmp/w")), \
             patch("consumer.closure.owner_input", return_value=OwnerInput([], "")), \
             patch("consumer.closure.write_dispatch_status"), \
             patch("consumer.closure._is_epic", return_value=epic), \
             patch("consumer.closure._is_epic_or_defer", return_value=epic), \
             patch("consumer.owner_comments.fetch_raw_comments", return_value=list(comments)), \
             patch("consumer.closure.run_closure_check", return_value=("NOT_CLOSE", text)), \
             patch("consumer.repos.load_enabled_repos", return_value=set(enabled)), \
             patch("consumer.cross_repo.is_known_owner", return_value=True), \
             patch("consumer.cross_repo.env_for"), \
             patch("consumer.cross_repo._run", side_effect=_gh(created, state)), \
             patch("consumer.cross_repo.post_issue_comment") as comment, \
             patch("consumer.waiting.wait_on", return_value=True) as wait, \
             patch("consumer.epic.file_gap_milestone", return_value="gap milestone filed") as gap, \
             patch("consumer.transition._write_issue", return_value=True) as state_write, \
             patch("consumer.closure.post_issue_comment"):
            outcome = closure.check_issue_closure("o/r", 126, "t", "## Done when\n- [ ] works live on dev\n", "main",
                                                  extra_evidence="### Verification record\n- [fail] panel missing")
        return outcome, created, comment, wait, gap, state_write

    def test_a_gap_in_another_repo_is_filed_there_and_the_source_waits_on_it(self):
        outcome, created, comment, wait, gap, state_write = self._run(f"{BLOCK}\nVERDICT: NOT_CLOSE")
        self.assertEqual(len(created), 1)
        args = created[0]
        self.assertEqual(args[args.index("--repo") + 1], "o/service")
        self.assertEqual(args[args.index("--title") + 1], "Read omits some fields")
        body = args[args.index("--body") + 1]
        self.assertIn("https://github.com/o/r/issues/126", body)  # a full URL back, never a bare #N
        self.assertIn("[fail] panel missing", body)  # the verifier's evidence travels with it
        wait.assert_called_once_with(Item("o/r", 126), ["o/service#55"], waiting.CLOSER_PENDING_REASON,
                                     on_refusal=wait.call_args.kwargs["on_refusal"], until_closed=True)
        self.assertTrue(comment.call_args.args[2].startswith(cross_repo.ELSEWHERE_PREFIX))
        state_write.assert_not_called()  # wait_on owns the label; never needs-human, never ready
        self.assertIn("waiting on it", outcome)

    def test_a_second_run_files_nothing_new(self):
        earlier = {"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": f"{cross_repo.ELSEWHERE_PREFIX}\n\n- o/service#55\n\n(via biffo-fleet-v2's closure check)"}
        outcome, created, comment, wait, gap, state_write = self._run(f"{BLOCK}\nVERDICT: NOT_CLOSE", [earlier])
        self.assertEqual(created, [])
        comment.assert_not_called()
        self.assertEqual(wait.call_args.args[1], ["o/service#55"])

    def test_a_closed_earlier_filing_is_filed_again(self):
        earlier = {"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": f"{cross_repo.ELSEWHERE_PREFIX}\n\n- o/service#55\n"}
        _o, created, _c, wait, _g, _s = self._run(f"{BLOCK}\nVERDICT: NOT_CLOSE", [earlier], state="CLOSED")
        self.assertEqual(len(created), 1)
        wait.assert_called_once()

    def test_a_repo_the_fleet_does_not_run_goes_to_needs_human_naming_it(self):
        text = BLOCK.replace("Repo: o/service", "Repo: other/thing") + "\nVERDICT: NOT_CLOSE"
        outcome, created, comment, wait, gap, state_write = self._run(text)
        self.assertEqual(created, [])
        wait.assert_not_called()
        state_write.assert_called_once_with(Item("o/r", 126), issue_state.STATE_NEEDS_HUMAN)
        self.assertIn("a repo the fleet does not run", outcome)

    def test_a_block_naming_this_repo_keeps_todays_routing(self):
        text = BLOCK.replace("Repo: o/service", "Repo: o/r") + "\nVERDICT: NOT_CLOSE"
        outcome, created, comment, wait, gap, state_write = self._run(text)
        self.assertEqual(created, [])
        wait.assert_not_called()

    def test_an_epics_gap_in_another_repo_becomes_a_milestone_there(self):
        outcome, created, comment, wait, gap, state_write = self._run(f"{BLOCK}\nVERDICT: NOT_CLOSE", epic=True)
        self.assertEqual(created, [])
        self.assertEqual(gap.call_args.kwargs["target"], "o/service")
        self.assertEqual(gap.call_args.args[:3], ("o/r", 126, "Read omits some fields"))


class InRepoGapUnchangedTest(unittest.TestCase):
    def test_an_in_repo_gap_still_requeues(self):
        with patch("consumer.closure.env_for"), patch("consumer.closure.install_dependencies"), \
             patch("consumer.closure.cleanup"), patch("consumer.closure.checkout_pr", return_value=Path("/tmp/w")), \
             patch("consumer.closure.owner_input", return_value=OwnerInput([], "")), \
             patch("consumer.closure.write_dispatch_status"), \
             patch("consumer.owner_comments.fetch_raw_comments", return_value=[]), \
             patch("consumer.closure.run_closure_check",
                   return_value=("NOT_CLOSE", "### Gaps\n- Button missing -- no Pause\nVERDICT: NOT_CLOSE")), \
             patch("consumer.cross_repo.file_cross_repo_issue") as filed, \
             patch("consumer.transition._write_issue", return_value=True) as state, \
             patch("consumer.closure.post_issue_comment"):
            closure.check_issue_closure("o/r", 126, "t", "## Done when\n- [ ] code lands\n", "main")
        filed.assert_not_called()
        state.assert_called_once_with(Item("o/r", 126), issue_state.STATE_READY)


class FiledIssueClosingRerunsTheCloserTest(unittest.TestCase):
    def test_closing_the_filed_issue_reruns_the_closer_on_the_source(self):
        rec = {"targets": [("o/service", 55)], "reason": waiting.CLOSER_PENDING_REASON}
        with patch("consumer.waiting.current_issue_view", side_effect=[(False, {"waiting"}), (True, set())]), \
             patch("consumer.waiting.find_record", return_value=(1, rec)), \
             patch("consumer.waiting.is_met", return_value=True), \
             patch("consumer.waiting._clear"), \
             patch("consumer.waiting.transition", return_value=True), \
             patch("consumer.closure.recheck_closure", return_value="CLOSE: closed") as rerun:
            waiting.recheck(Item("o/r", 126))
        rerun.assert_called_once_with("o/r", 126, trigger=run_item.MET_WAIT)


if __name__ == "__main__":
    unittest.main()
