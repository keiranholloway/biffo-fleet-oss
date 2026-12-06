"""A step of the fleet's own that fails, or a check it cannot evaluate, never offers Redesign or Close, and no
decider runs. A wait the item's own targets can never meet keeps them."""

import contextlib
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from consumer import (
    build,
    closure,
    decide,
    dev_dispatch,
    dispatch,
    escalate,
    implement,
    precondition,
    rebase,
    waiting,
)
from consumer.extensions.biffo import template_routing
from consumer.test_dev_dispatch import BLOCK, FakeGh, run_closer
from consumer.transition import Item

ELSEWHERE = [("o/other", "Fix it there", "Evidence: x")]
FOLLOWUP = "### Out-of-scope blocker\nA follow-up\nRepo: o/r\nEvidence: x\nProposed fix: y\n\nVERDICT: COULD_NOT_COMPLETE"


class _Fleet(unittest.TestCase):
    """The real escalate.fail() over a stubbed GitHub: what is posted, recorded and asked of the decider."""

    def setUp(self):
        self.posted, self.record, self.states = [], {}, []
        self.patched(
            "consumer.waiting.find_record", side_effect=lambda i: (1, dict(self.record))
        )
        self.patched(
            "consumer.waiting.update_record",
            side_effect=lambda i, **kw: self.record.update(kw) or True,
        )
        self.patched(
            "consumer.escalate.transition",
            side_effect=lambda i, s: self.states.append(s) or True,
        )
        self.patched(
            "consumer.escalate._post",
            side_effect=lambda i, b: self.posted.append(b) or True,
        )
        self.deciders = [
            self.patched("consumer.escalate._decider_proposal", return_value=None),
            self.patched("consumer.decision.propose_decision", return_value=None),
            self.patched("consumer.decision.post_decision_proposal", return_value=None),
        ]
        self.patched("consumer.budget.record_outcome")
        self.patched("consumer.poll.fetch_pr", return_value={})

    def patched(self, target, **kw):
        p = patch(target, **kw)
        mock = p.start()
        self.addCleanup(p.stop)
        return mock

    def assert_no_options(self, cause):
        self.assertEqual(self.states, ["needs-human"])
        self.assertEqual(len(self.posted), 1)
        body = self.posted[0]
        self.assertIn(cause, body)
        self.assertTrue(body.startswith("**Your action:**"), body[:100])
        self.assertNotIn("### Option:", body)
        for decider in self.deciders:
            decider.assert_not_called()
        self.assertTrue(self.record["failure"]["fault"])


class UnevaluableCheckTest(_Fleet):
    CHECK = ("workflow_succeeded", ("o/r", "deploy.yml", "abc1234"))

    def expire(self, item):
        self.patched(
            "consumer.checks.env_for",
            side_effect=RuntimeError("the GitHub App private key is missing"),
        )
        self.patched("consumer.waiting._clear")
        self.assertEqual(waiting.check_met(self.CHECK), waiting.UNKNOWN)
        rec = {"unknown": {"since": 0, "error": waiting._last_error[self.CHECK]}}
        self.assertTrue(waiting._unknown_expired(item, rec, [self.CHECK]))
        self.assert_no_options("the commit could not be read")

    def test_an_issue_whose_check_stays_unknown_offers_no_options(self):
        self.expire(Item("o/r", 1))

    def test_a_pr_whose_check_stays_unknown_offers_no_options(self):
        self.expire(Item("o/r", 2, "pr"))

    def test_the_startup_reroute_asks_no_decider_and_posts_nothing_more(self):
        self.expire(Item("o/r", 1))
        self.patched("consumer.precondition._deployed_sha", return_value="a" * 40)
        self.patched(
            "consumer.precondition.trusted_comments",
            side_effect=lambda c, **kw: list(c),
        )
        out = precondition.reroute_item(Item("o/r", 1), [{"body": self.posted[0]}])
        self.assertTrue(out.startswith("unchanged"), out)
        self.assertEqual(len(self.posted), 1)
        for decider in self.deciders:
            decider.assert_not_called()

    def test_a_check_that_can_never_be_met_keeps_the_options(self):
        waiting._fail_or_retry(
            Item("o/r", 1), "CHECK_FAILED", "check(x) failed and can no longer be met"
        )
        self.assertIn(f"### Option: {escalate.REDESIGN_OPTION}", self.posted[0])
        self.assertIn(f"### Option: {escalate.CLOSE_OPTION}", self.posted[0])


class CloserStepTest(_Fleet):
    GAPS = "### Gaps\n- the button is missing from `app.py`\n\nVERDICT: NOT_CLOSE"

    def closer(self, text, token="NOT_CLOSE", *, comment=True, route=None, wait=None):
        self.patched("consumer.closure.env_for")
        self.patched("consumer.closure.install_dependencies")
        self.patched("consumer.closure.cleanup")
        self.patched("consumer.closure.checkout_pr", return_value=Path("/nonexistent"))
        self.patched(
            "consumer.closure.owner_input"
        ).return_value.inputs.return_value = []
        closure.owner_input.return_value.section.return_value = ""
        self.patched("consumer.closure.write_dispatch_status")
        self.patched("consumer.closure.with_fleet_record", return_value="")
        self.patched("consumer.closure.fleet_evidence_for", return_value="")
        self.patched("consumer.closure.default_branch_ci_evidence", return_value="")
        self.patched("consumer.closure._open_milestones", return_value=[])
        self.patched("consumer.closure._is_epic", return_value=False)
        self.patched("consumer.closure._is_epic_or_defer", return_value=False)
        self.patched("consumer.closure.run_closure_check", return_value=(token, text))
        self.patched("consumer.closure.post_issue_comment", return_value=comment)
        if route is not None:
            real = closure.apply_route
            self.patched(
                "consumer.closure.apply_route",
                side_effect=lambda a, o, r, n, **kw: (
                    route if o == "GAPS" else real(a, o, r, n, **kw)
                ),
            )
        if wait is not None:
            self.patched("consumer.waiting.wait_on", side_effect=wait)
        return closure.check_issue_closure("o/r", 5, "t", "b", "main")

    def test_a_gap_list_that_could_not_be_posted(self):
        self.closer(self.GAPS, comment=False)
        self.assert_no_options("the closer's gap list could not be posted")

    def test_gaps_that_could_not_be_requeued(self):
        self.closer(self.GAPS, route=False)
        self.assert_no_options("the closer's gaps could not be re-queued")

    def test_a_pending_wait_refused_twice(self):
        def refuse(item, targets, reason, **kw):
            kw["on_refusal"]("it would create a cycle")
            return False

        text = "### Pending\n- the deploy -- waits on: release_published(o/r, v1)\n\nVERDICT: UNVERIFIED"
        self.closer(text, "UNVERIFIED", wait=refuse)
        self.assert_no_options("the closer's pending wait cannot be recorded")

    def test_filing_in_another_repo_failed(self):
        self.patched(
            "consumer.repos.load_enabled_repos", return_value={"o/r", "o/other"}
        )
        self.patched("consumer.closure._is_epic_or_defer", return_value=False)
        self.patched(
            "consumer.cross_repo.file_elsewhere", return_value=([], ["o/other"])
        )
        closure._route_elsewhere("o/r", 5, "t", "b", "main", "text", "", ELSEWHERE)
        self.assert_no_options("filing the remaining work in another repo failed")

    def test_a_wait_on_work_filed_in_another_repo_that_cannot_be_recorded(self):
        self.patched(
            "consumer.repos.load_enabled_repos", return_value={"o/r", "o/other"}
        )
        self.patched("consumer.closure._is_epic_or_defer", return_value=False)
        self.patched(
            "consumer.cross_repo.file_elsewhere", return_value=(["o/other#3"], [])
        )
        self.patched("consumer.waiting.wait_on", return_value=False)
        closure._route_elsewhere("o/r", 5, "t", "b", "main", "text", "", ELSEWHERE)
        self.assert_no_options(
            "the wait on work filed in another repo cannot be recorded"
        )

    def test_work_in_a_repo_the_fleet_does_not_run_keeps_the_options(self):
        self.patched("consumer.repos.load_enabled_repos", return_value={"o/r"})
        closure._route_elsewhere("o/r", 5, "t", "b", "main", "text", "", ELSEWHERE)
        self.assertIn(f"### Option: {escalate.REDESIGN_OPTION}", self.posted[0])

    def test_follow_up_issues_that_could_not_be_filed(self):
        self.patched(
            "consumer.cross_repo.file_followups", return_value=([], ["A follow-up"])
        )
        implement._route_gaps_elsewhere("o/r", 5, "t", "b", "main", FOLLOWUP)
        self.assert_no_options("filing follow-up issues in this repo failed")

    def test_a_wait_on_follow_up_issues_that_cannot_be_recorded(self):
        self.patched("consumer.cross_repo.file_followups", return_value=(["o/r#8"], []))
        self.patched("consumer.waiting.wait_on", return_value=False)
        implement._route_gaps_elsewhere("o/r", 5, "t", "b", "main", FOLLOWUP)
        self.assert_no_options("the wait on follow-up issues cannot be recorded")


class DevDispatchStepTest(_Fleet):
    def test_a_dispatch_call_that_fails(self):
        class Failing(FakeGh):
            def __call__(self, args, repo, stdin=None):
                if "POST" in args:
                    return subprocess.CompletedProcess(
                        args, 1, "", "gh: Resource not accessible (HTTP 403)"
                    )
                return super().__call__(args, repo, stdin)

        self.patched("consumer.paid_gate.gate_dispatch", return_value=None)
        self.patched("consumer.transition._labels_of", return_value=set())
        run_closer(f"{BLOCK}\nVERDICT: UNVERIFIED", Failing())
        self.assertEqual(len(self.posted), 1)
        self.assertIn("the dev workflow dispatch failed", self.posted[0])
        self.assertNotIn("### Option:", self.posted[0])
        self.deciders[0].assert_not_called()

    def test_a_wait_on_a_dispatched_workflow_that_cannot_be_recorded(self):
        self.patched(
            "consumer.dev_dispatch.check_target", return_value=(None, "a" * 40)
        )
        self.patched("consumer.dev_dispatch.is_paid", return_value=False)
        self.patched("consumer.paid_gate.gate_dispatch", return_value=None)
        self.patched("consumer.dev_dispatch.dispatch", return_value=(None, "a" * 40))
        self.patched("consumer.waiting.wait_on", return_value=False)
        closure._route_dev_dispatch(
            "o/r", 5, "t", "b", "main", "text", "", dev_dispatch.parse_blocks(BLOCK)
        )
        self.assert_no_options(
            "the wait on a dispatched dev workflow cannot be recorded"
        )


class _GitStep(_Fleet):
    """A fleet that records no fleet-gap wait unless a test sets `self.gap_wait.return_value`."""

    def setUp(self):
        super().setUp()
        self.gap_wait = self.patched("consumer.precondition.resolve", return_value=None)


PG_FAILURE = "scripts/pg-test-db.sh --export failed: docker: permission denied"
HOOK_REFUSAL = "git commit failed: \u2717 commitlint: subject may not be empty"


def git(**failures):
    """A `_run` whose git commands succeed, except those named: git(push=(1, "stderr"))."""

    def run(args, **kwargs):
        code, err = failures.get(args[1], (0, ""))
        out = " M a.py\n" if args[1] == "status" else ""
        return subprocess.CompletedProcess(args, code, out, err)

    return run


@contextlib.contextmanager
def _plain_env(env):
    yield dict(env)


class StepFailedTest(unittest.TestCase):
    def test_the_fleets_own_git_step_or_environment(self):
        def push(stderr):
            result = subprocess.CompletedProcess([], 1, "", stderr)
            return f"git push failed: {dispatch.push_failure_detail(result)}"

        for reason in (
            "git add failed: fatal: index file corrupt",
            "git status failed: fatal: index",
            "git rev-list failed: fatal: bad revision",
            "gh pr create failed: HTTP 502",
            f"{dispatch.PUSH_SETUP_FAILED} {PG_FAILURE}",
            "git commit failed: fatal: Unable to create '/w/.git/index.lock': File exists.",
            "git commit failed: Author identity unknown",
            "git commit failed: npm error ENOTEMPTY: rename '/x/_npx/a'",
            push(
                "fatal: unable to access 'https://github.com/o/r.git/': Could not resolve host: github.com"
            ),
            push(
                "ssh: connect to host github.com port 22: Connection timed out\nfatal: Could not read from remote repository."
            ),
            push(
                " ! [rejected] HEAD -> b (non-fast-forward)\nerror: failed to push some refs"
            ),
            push(
                " ! [remote rejected] HEAD -> b (cannot lock ref 'refs/heads/b')\nerror: failed to push some refs"
            ),
        ):
            with self.subTest(reason=reason):
                self.assertTrue(dispatch.step_failed(reason))

    def test_a_refusal_of_the_change_is_not(self):
        for reason in (
            HOOK_REFUSAL,
            "git push failed: the repo's pre-push hook refused the push (its output follows)\n\nConnection refused",
            "git push failed: remote rejected (pre-receive hook declined): HEAD -> b",
            "git push failed: remote rejected (push declined due to repository rule violations): HEAD -> b",
            "git push failed: hook says: verify FAILED",
            "no real diff to commit",
        ):
            with self.subTest(reason=reason):
                self.assertFalse(dispatch.step_failed(reason))


class RebasePushTest(_GitStep):
    def resolve(self, token, reason):
        self.patched(
            "consumer.rebase.checkout_and_start_merge",
            return_value=(Path("/nonexistent"), True),
        )
        self.patched("consumer.rebase.list_conflicted_files", return_value=["a.py"])
        self.patched("consumer.rebase.write_dispatch_status")
        self.patched("consumer.rebase.install_dependencies", return_value="")
        self.patched("consumer.rebase.env_for", return_value={})
        self.patched("consumer.build._head_of", return_value="h")
        self.patched("consumer.rebase.pr_owner_input_section", return_value="")
        self.patched("consumer.rebase.cleanup")
        self.patched("consumer.rebase.run_rebase", return_value=(token, "reasoning"))
        self.patched("consumer.rebase.find_remaining_conflict_markers", return_value=[])
        self.patched("consumer.rebase.remaining_marker_lines", return_value=[])
        if reason is not None:
            self.patched(
                "consumer.rebase.finish_merge_and_push", return_value=(False, reason)
            )
        self.patched("consumer.extensions.route_refused_pr", return_value=None)
        return rebase.resolve_conflict("o/r", 5, "head", "main", "title")

    def test_a_resolved_but_broken_tree_that_could_not_be_pushed(self):
        self.resolve("COULD_NOT_RESOLVE", "git push failed: rejected")
        self.assert_no_options("The resolved-but-broken tree could not be pushed")

    def test_a_resolved_merge_whose_push_environment_failed(self):
        self.patched("consumer.rebase.agent_tmp_env", side_effect=_plain_env)
        self.patched("consumer.rebase._run", side_effect=git())
        self.patched("consumer.rebase.push_env", return_value=({}, PG_FAILURE))
        self.resolve("RESOLVED", None)
        self.assert_no_options("The resolved merge could not be pushed")
        self.assertIn("docker: permission denied", self.posted[0])

    def test_a_resolved_merge_a_hook_refused_keeps_the_options(self):
        self.resolve("RESOLVED", HOOK_REFUSAL)
        self.assertIn(f"### Option: {escalate.REDESIGN_OPTION}", self.posted[0])


class BuilderPushTest(_GitStep):
    def fix(self, run, pg=None):
        self.patched("consumer.build.update_from_base")
        self.patched(
            "consumer.build.checkout_pr_branch", return_value=Path("/nonexistent")
        )
        self.patched("consumer.build.write_dispatch_status")
        self.patched("consumer.build.install_dependencies", return_value="")
        self.patched("consumer.build.pr_owner_input_section", return_value="")
        self.patched("consumer.build.env_for", return_value={})
        self.patched("consumer.build.cleanup")
        self.patched("consumer.build._head_of", return_value="h")
        self.patched("consumer.refused_work.restore")
        self.patched("consumer.refused_work.after_run")
        self.patched("consumer.build.agent_tmp_env", side_effect=_plain_env)
        self.patched("consumer.build._run", side_effect=run)
        self.patched("consumer.build.push_env", return_value=({}, pg))
        self.patched("consumer.extensions.route_refused_pr", return_value=None)
        self.patched("consumer.extensions.wait_if_unpublished", return_value=None)
        self.builder = self.patched(
            "consumer.build.run_fix", return_value=("FIXED", "done")
        )
        return build.fix_broken_pr("o/r", 5, "head", "title", "findings")

    def step(self, run, text, pg=None):
        self.assertIn("needs-human", self.fix(run, pg))
        self.assert_no_options("The builder's fix could not be pushed")
        self.assertIn(text, self.posted[0])
        self.assertEqual(self.builder.call_count, 1)

    def test_git_add_failed(self):
        self.step(git(add=(128, "fatal: index file corrupt")), "git add failed")

    def test_git_status_failed(self):
        self.step(git(status=(128, "fatal: index")), "git status failed")

    def test_a_commit_hook_refusal_is_retried_and_keeps_the_options(self):
        self.fix(git(commit=(1, "\u2717 commitlint: subject may not be empty")))
        self.assertEqual(self.builder.call_count, 2)
        self.assertIn(f"### Option: {escalate.REDESIGN_OPTION}", self.posted[0])


@patch("consumer.implement.route_to_open_pr", new=lambda *a, **k: None)
class ImplementerStepTest(_GitStep):
    def implement(
        self, reason=None, routing=None, token="DONE", text="done", classified=None
    ):
        self.patched(
            "consumer.implement.checkout_new_branch",
            return_value=(Path("/nonexistent"), "b"),
        )
        self.patched("consumer.implement.write_dispatch_status")
        self.patched("consumer.implement.install_dependencies", return_value="")
        self.patched("consumer.implement.env_for", return_value={})
        self.patched("consumer.implement.cleanup")
        owner = self.patched("consumer.implement.owner_input").return_value
        owner.comments, owner.section.return_value, owner.inputs.return_value = (
            [],
            "",
            [],
        )
        for name in (
            "fetch_referenced_specs_section",
            "fetch_gaps_section",
            "_prior_failure_section",
            "_saved_work_section",
            "default_branch_ci_evidence",
        ):
            self.patched(f"consumer.implement.{name}", return_value="")
        self.patched("consumer.implement.fetch_requeued_gaps", return_value=[])
        self.patched("consumer.implement.run_implement", return_value=(token, text))
        self.patched(
            "consumer.implement.route_owned_paths",
            return_value=routing or template_routing.RoutingResult(),
        )
        self.patched(
            "consumer.implement.commit_push_and_open_pr", return_value=(None, reason)
        )
        self.patched("consumer.extensions.wait_if_unpublished", return_value=None)
        if classified:
            self.patched("consumer.extensions.classify_issue", return_value="kind")
            self.patched("consumer.extensions.wait_before_implement", return_value=None)
            self.patched("consumer.extensions.run_classified", return_value=classified)
            self.patched("consumer.extensions.after_classified_run", return_value=None)
        self.patched("consumer.refused_work.save")
        self.patched("consumer.refused_work.after_run")
        self.patched("consumer.refused_work.name_failing_tests", return_value=[])
        implement.implement_issue("o/r", 5, "t", "b", "main")

    def step(self, text):
        self.assert_no_options("The implementer's work could not be delivered")
        self.assertIn(text, self.posted[0])

    def test_git_add_failed(self):
        self.implement("git add failed: fatal: index file corrupt")
        self.step("git add failed")

    def test_template_ownership_could_not_be_checked(self):
        self.implement(
            routing=template_routing.RoutingResult(
                error="could not list changed paths", step_failed=True
            )
        )
        self.step("could not list changed paths")

    def test_a_git_step_of_a_classified_run(self):
        reason = f"{dispatch.GIT_STEP_FAILED} checking out b failed"
        self.implement(classified=(None, reason, "b"))
        self.step("checking out b failed")


class OtherFleetStepTest(_Fleet):
    def test_a_merge_step_of_the_fleets_own(self):
        decide.needs_human(
            "o/r",
            5,
            "s",
            "merge",
            "UPDATE_FAILED",
            "updating the branch from its base failed",
            "d",
            fleet_side=True,
        )
        self.assert_no_options("updating the branch from its base failed")

    def test_billing_stops_the_required_checks(self):
        lost = {"name": "ci", "runner_lost": 1, "billing": True}
        self.patched("consumer.decide.base_branch_name", return_value=None)
        self.patched("consumer.decide.failed_check_details", return_value=[lost])
        self.patched("consumer.decide.first_run_failures", return_value=[])
        decide.rerun_lost_runners("o/r", 5, "sha", "situation", "comment")
        self.assert_no_options("account's billing")

    def test_a_clean_merge_that_failed_twice(self):
        self.record["reason"] = waiting.MERGE_RETRY_MARK
        decide.retry_clean_merge("o/r", 5, "sha", "SURVIVES", "situation", "gh said no")
        self.assert_no_options("the merge failed twice in a row")

    def test_a_stateless_fleet_capability_issue_others_wait_on(self):
        self.patched(
            "consumer.waiting._gh_json", return_value={"title": "t", "body": "b"}
        )
        self.patched(
            "consumer.capability_gap.is_fleet_capability_issue", return_value=True
        )
        waiting._triage_stateless(("o/r", 5))
        self.assert_no_options("a fleet CAPABILITY issue other items wait on")


if __name__ == "__main__":
    unittest.main()
