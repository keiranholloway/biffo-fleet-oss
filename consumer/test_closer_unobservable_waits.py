"""An UNVERIFIED closer whose unmet item cannot be observed yet waits on a timed re-check, never `needs-human`; a
closer that reports the issue's own work undone re-queues it."""
import unittest
from unittest.mock import patch

from consumer._testing import no_decider
from consumer import fail_predates_deploy, waiting
from consumer.test_closer_waits_on_what_changes import WaitsTest
from consumer.test_needs_human import R
from consumer.transition import Item

BODY_LIVE_DAY = "## Done when\n- A test: an agent subprocess sees TMPDIR inside its fleet workdir\n" \
           "- **Live:** after a day of normal running, `/tmp` holds no old entries on dev\n"
T_LIVE_DAY = "The code and test items are met.\n\nThe live item, a day of normal running, cannot be checked yet.\nVERDICT: UNVERIFIED"
T_POST_DEPLOY = "Both tests exist and pass.\n\nThe live post-deploy item could not be checked.\nVERDICT: UNVERIFIED"
T_UNKNOWN_AGE = ("The one live check on record failed, but I could not tell whether it ran before or after this fix reached "
          "dev.\nVERDICT: UNVERIFIED")
T_UNDONE = ("Step 1 is done. Step 2, the actual fix, has not been made: the workflow still ignores the input.\n"
          "VERDICT: UNVERIFIED")


@no_decider
class UnobservableWaitsTest(WaitsTest):
    def assert_timed_wait(self, out):
        (targets, reason, extras), = self.waiting_writes
        self.assertEqual((targets, reason), ([], waiting.CLOSER_PENDING_REASON))
        self.assertIn("recheck_at", extras)
        self.assertEqual(self.states(Item(R, 5)), ["waiting"])
        self.assertIn("timed re-check", out)

    def test_a_day_of_normal_running_waits(self):
        self.assert_timed_wait(self.close(T_LIVE_DAY, body=BODY_LIVE_DAY))
        self.assertIn("a day of normal running", self.posted[0])  # its items are the issue's live Done-when item

    def test_a_live_post_deploy_item_waits(self):
        self.assert_timed_wait(self.close(T_POST_DEPLOY, body="## Done when\n- After deploy, the log shows the check pass releasing a PR\n"))

    def test_a_live_check_of_unknown_age_waits(self):
        self.assert_timed_wait(self.close(T_UNKNOWN_AGE))

    def test_the_closers_fail_and_unverifiable_lines_are_the_unmet_items(self):
        text = "- [unverifiable] the log shows the release after deploy\nVERDICT: UNVERIFIED"
        self.assert_timed_wait(self.close(text))
        self.assertIn("the log shows the release after deploy", self.posted[0])

    def test_a_used_up_timed_wait_stays_waiting_and_is_never_a_bare_needs_human(self):
        with patch("consumer.waiting.wait_until", return_value=False), \
                patch("consumer.waiting.find_record", return_value=(1, {"targets": [], "reason": ""})):
            out = self.close(T_LIVE_DAY, body=BODY_LIVE_DAY)
        self.assertNotIn("needs-human", self.states(Item(R, 5)))
        self.assertEqual(self.states(Item(R, 5)), ["waiting"])
        (_, _, extras), = self.waiting_writes
        self.assertTrue(extras["stall"]["timed_exhausted"])
        self.assertNotIn("recheck_at", extras)
        self.assertIn("next dispatch", out)

    def test_a_decision_worded_unverified_still_reaches_needs_human(self):
        self.close("The live check cannot run yet.\nThis needs a decision from the owner.\nVERDICT: UNVERIFIED")
        self.assertEqual(self.states(Item(R, 5)), ["needs-human"])
        self.assertEqual(self.waiting_writes, [])

    def test_a_held_ability_named_missing_waits_for_a_timed_recheck(self):
        from consumer.live_done_when import RECORD_MARKER
        from consumer.test_verification_outcomes import missing

        record = f"{RECORD_MARKER}\n- [fail] the deployed portal predates the merge\n"
        text = ("The code is merged." + missing("browser: after a portal build containing this route is deployed, "
                                              "click a plugin nav link") + "VERDICT: UNVERIFIED")
        out = self.close(text, evidence=record)
        self.assert_timed_wait(out)
        self.assertNotIn("needs-human", self.states(Item(R, 5)))

    def test_a_missing_capability_no_agent_holds_still_goes_to_needs_human(self):
        from consumer.live_done_when import RECORD_MARKER
        from consumer.test_verification_outcomes import missing

        record = f"{RECORD_MARKER}\n- [unverifiable] launches\n"
        text = "Not applied." + missing("infra-apply: the launch template after apply") + "VERDICT: UNVERIFIED"
        with patch("consumer.closure._covering_item", return_value=None):  # no open item covers the input
            self.close(text, evidence=record)
        self.assertEqual(self.gap.call_args.args[3].key, "infra-apply")
        self.assertEqual(self.waiting_writes, [])

    def test_undone_work_is_a_gap_for_the_implementer(self):
        with patch("consumer.closure.apply_route", return_value=True) as route:
            out = self.close(T_UNDONE)
        route.assert_called_once_with("closer", "GAPS", R, 5)
        self.assertIn("re-queued as ready", out)
        self.assertIn("Step 2, the actual fix, has not been made", self.posted[0])
        self.assertIn("fleet-closure-gaps", self.posted[0])
        self.assertEqual(self.waiting_writes, [])

    def test_an_unverified_gaps_block_of_repo_changes_is_requeued(self):
        text = "### Gaps\n- Input ignored -- `deploy.yml` never reads the input\nVERDICT: UNVERIFIED"
        with patch("consumer.closure.apply_route", return_value=True) as route:
            self.close(text)
        route.assert_called_once_with("closer", "GAPS", R, 5)

    def test_a_live_fail_recorded_before_the_deploy_counts_as_unverified(self):
        record = "<!-- biffo-verification-record v1 -->\n### Verification record\n\n- [fail] runs on dev\n  - evidence: 500\n"
        text = "### Gaps\n- Runs on dev fail -- the live run returned 500\nVERDICT: NOT_CLOSE"
        with patch("consumer.fail_predates_deploy.predates_deploy", return_value="recorded before the deploy"):
            out = self.close(text, evidence=record)
        self.assert_timed_wait(out)

    def test_a_live_fail_after_the_deploy_stays_a_gap(self):
        record = "<!-- biffo-verification-record v1 -->\n### Verification record\n\n- [fail] runs on dev\n"
        text = "### Gaps\n- Runs on dev fail -- the live run returned 500\nVERDICT: NOT_CLOSE"
        with patch("consumer.fail_predates_deploy.predates_deploy", return_value=None), \
                patch("consumer.closure.apply_route", return_value=True) as route:
            self.close(text, evidence=record)
        route.assert_called_once_with("closer", "GAPS", R, 5)


class PredatesDeployTest(unittest.TestCase):
    def run_it(self, recorded, merged, runs):
        comments = [{"body": "<!-- biffo-verification-record v1 -->\n- [fail] x\n", "createdAt": recorded,
                     "author": {"login": "biffo-fleet[bot]", "type": "Bot"}}]
        prs = [{"number": 9, "title": "t", "body": "Fixes #5", "mergedAt": merged}]

        def gh(repo, args):
            return prs if args[0] == "pr" else {"workflow_runs": runs}

        with patch("consumer.owner_comments.fetch_raw_comments", return_value=comments), \
                patch("consumer.waiting._gh_json", side_effect=gh), \
                patch("consumer.deploy_gate.deploy_workflows", return_value=["deploy.yml"]):
            return fail_predates_deploy.predates_deploy(R, 5, "main")

    def test_record_before_the_deploy_finished(self):
        runs = [{"created_at": "2031-10-11T10:00:00Z", "updated_at": "2031-10-11T10:20:00Z"}]
        self.assertIn("before the fix reached dev", self.run_it("2031-10-11T10:10:00Z", "2031-10-11T09:50:00Z", runs))

    def test_record_after_the_deploy(self):
        runs = [{"created_at": "2031-10-11T10:00:00Z", "updated_at": "2031-10-11T10:20:00Z"}]
        self.assertIsNone(self.run_it("2031-10-11T11:00:00Z", "2031-10-11T09:50:00Z", runs))

    def test_no_deploy_since_the_merge(self):
        self.assertIn("no successful", self.run_it("2031-10-11T11:00:00Z", "2031-10-11T09:50:00Z", []))


if __name__ == "__main__":
    unittest.main()
