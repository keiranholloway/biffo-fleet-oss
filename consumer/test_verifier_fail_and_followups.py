"""A broken system under test is a verifier `[fail]` (a gap for the implementer), and an implementer on closer-re-queued
gaps can ask for follow-up issues in its own repo.

The verifier recorded `[unverifiable]` for dev end-to-end
checks whose evidence was a real defect (Scout synthesis runs ended `failed` with 0 candidates; the PRD writer timed out),
so the closer said UNVERIFIED and the defect never reached the implementer. Separately, the
implementer was asked for numbered follow-up issues and returned COULD_NOT_COMPLETE because agents cannot create issues.
"""
from __future__ import annotations

import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from consumer import closure, implement, verify, waiting
from consumer.live_done_when import RECORD_MARKER
from consumer.owner_comments import OwnerInput
from consumer.transition import Item

REPO = "example-org/example-platform"
OTHER = "example-org/example-service"
GAPS = ["File numbered follow-up issues for the remaining tenants work"]


def _block(repo: str, title: str) -> str:
    return (f"### Out-of-scope blocker\n{title}\nRepo: {repo}\nEvidence: the issue asks for it as a separate item.\n"
            "Proposed fix: track it as its own issue.\n\n")


class VerifierFailNotUnverifiableTest(unittest.TestCase):
    def test_the_verifier_brief_says_a_failing_system_is_fail(self):
        brief = verify.build_verifier_brief("t", "b", ["on dev, end to end as a founder"], Path("/w"))
        self.assertIn("system under test errors or fails", brief)
        self.assertIn("`unverifiable` is only for when YOU lack access", brief)
        self.assertIn("not due yet", brief)
        self.assertIn("never end your run to wait for it", brief)

    def test_the_closer_brief_treats_a_verifier_fail_as_a_gap(self):
        record = f"{RECORD_MARKER}\n### Verification record\n\n- [fail] scout on dev\n  - evidence: run ended failed\n"
        brief = closure.build_closure_brief("t", "b", Path("/w"), extra_evidence=record)
        self.assertIn("A `[fail]` entry is a confirmed gap: report NOT_CLOSE", brief)
        self.assertIn("`[unverifiable]` entry leaves the item UNVERIFIED", brief)


class SameRepoFollowupsTest(unittest.TestCase):
    def _run(self, token: str, output: str, requeued=GAPS, existing=None, pr_url=None):
        with ExitStack() as stack:
            p = lambda target, **kw: stack.enter_context(patch(target, **kw))  # noqa: E731
            p("consumer.implement.route_to_open_pr", return_value=None)
            p("consumer.extensions.biffo.core_upgrade.is_staleness_issue", return_value=False)
            p("consumer.implement.checkout_new_branch", return_value=(Path("/tmp/fake-workdir"), "fleet/issue-1500"))
            p("consumer.implement.cleanup")
            p("consumer.implement.install_dependencies", return_value="ok")
            p("consumer.implement.env_for", return_value={})
            p("consumer.implement.owner_input", return_value=OwnerInput([], ""))
            p("consumer.implement.fetch_referenced_specs_section", return_value="")
            p("consumer.implement.fetch_gaps_section", return_value="")
            p("consumer.implement.fetch_requeued_gaps", return_value=requeued)
            p("consumer.implement.default_branch_ci_evidence", return_value="")
            p("consumer.implement.route_owned_paths",
              return_value=type("R", (), {"error": None, "routed": False, "user_paths": ["x"]})())
            p("consumer.implement.commit_push_and_open_pr", return_value=(pr_url, ""))
            p("consumer.implement.apply_route", return_value=True)
            m = {
                "run": p("consumer.implement.run_implement", return_value=(token, output)),
                "file": p("consumer.cross_repo.file_cross_repo_issue", side_effect=[201, 202, 203]),
                "fork": p("consumer.prosecutor_remaining_scope.find_existing_fork", return_value=existing),
                "filed": p("consumer.cross_repo.filed_elsewhere", return_value={}),
                "comment": p("consumer.cross_repo.post_issue_comment", return_value=True),
                "wait": p("consumer.waiting.wait_on", return_value=True),
                "merge_wait": p("consumer.waiting.wait_for_merge", return_value=True),
                "fail": p("consumer.escalate.fail", return_value=True),
            }
            p("consumer.repos.load_enabled_repos", return_value={REPO, OTHER})
            p("consumer.closure._is_epic", return_value=False)
            p("consumer.closure._is_epic_or_defer", return_value=False)
            p("consumer.transition._write_issue", return_value=True)
            outcome = implement.implement_issue(REPO, 1500, "Core data layer serves one tenant", "body", "dev")
        return outcome, m

    def test_could_not_complete_with_own_repo_followups_files_them_here_and_waits(self):
        out = _block(REPO, "Follow-up 1: per-brand tenant routing") + _block(REPO, "Follow-up 2: ADR update") + \
            "VERDICT: COULD_NOT_COMPLETE"
        outcome, m = self._run("COULD_NOT_COMPLETE", out)

        targets = [c.args[2] for c in m["file"].call_args_list]
        self.assertEqual(targets, [REPO, REPO])  # both follow-ups, not collapsed into one per repo
        body = m["file"].call_args_list[0].args[4]
        self.assertIn(f"https://github.com/{REPO}/issues/1500", body)
        self.assertIn("remaining-scope-fork parent:1500", body)  # dedup marker of the existing filer
        self.assertEqual(m["wait"].call_args.args[:3],
                         (Item(REPO, 1500), [f"{REPO}#201", f"{REPO}#202"], waiting.CLOSER_PENDING_REASON))
        m["fail"].assert_not_called()
        self.assertIn("follow-up issue(s) filed in this repo", outcome)

    def test_an_open_matching_followup_is_reused_not_filed_again(self):
        out = _block(REPO, "Follow-up 1: per-brand tenant routing") + "VERDICT: COULD_NOT_COMPLETE"
        outcome, m = self._run("COULD_NOT_COMPLETE", out, existing=77)

        m["file"].assert_not_called()
        m["comment"].assert_not_called()
        self.assertEqual(m["wait"].call_args.args[1], [f"{REPO}#77"])

    def test_own_and_other_repo_blocks_are_both_filed_and_waited_on(self):
        out = _block(REPO, "Follow-up: ADR update") + _block(OTHER, "Service panel reads the new field") + \
            "VERDICT: COULD_NOT_COMPLETE"
        outcome, m = self._run("COULD_NOT_COMPLETE", out)

        self.assertEqual([c.args[2] for c in m["file"].call_args_list], [REPO, OTHER])
        self.assertEqual(m["wait"].call_count, 2)  # wait_on merges the second wait into the record
        self.assertIn("follow-up issue(s) filed in this repo", outcome)
        self.assertIn("remaining work filed in another repo", outcome)

    def test_a_done_implementer_files_its_followups_alongside_the_pr(self):
        out = "Implemented the core change.\n\n" + _block(REPO, "Follow-up: ADR update") + "VERDICT: DONE"
        outcome, m = self._run("DONE", out, pr_url=f"https://github.com/{REPO}/pull/1700")

        self.assertEqual(m["file"].call_args.args[2], REPO)
        m["merge_wait"].assert_called_once()  # the issue still waits on its PR, as usual
        m["wait"].assert_not_called()
        self.assertIn(f"follow-up issue(s) filed: {REPO}#201", outcome)

    def test_followups_on_ordinary_issue_work_are_not_filed(self):
        out = _block(REPO, "Follow-up: ADR update") + "VERDICT: COULD_NOT_COMPLETE"
        outcome, m = self._run("COULD_NOT_COMPLETE", out, requeued=None)

        m["file"].assert_not_called()
        m["wait"].assert_not_called()
        self.assertIn("needs-human", outcome)


if __name__ == "__main__":
    unittest.main()
