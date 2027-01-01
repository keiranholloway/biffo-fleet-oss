"""ADR-0020 path 8: one owner_reply() handler, routed by the item's state."""
import json
import unittest
from unittest.mock import patch

from consumer import run_item
from consumer import decision, poll, waiting
from consumer.decision_options import parse_decision_options
from consumer.test_poll import SECRET, attrs, sign
from consumer.transition import Item

REPO = {"full_name": "owner/repo", "default_branch": "main"}
PROPOSAL = decision.format_decision_comment(parse_decision_options(
    "Decision: pick a window\n\n### Option: 24h\nShort.\n\n### Option: 7d **Recommended**\nLong.\n\nVERDICT: OPTIONS"))
RAW = [
    {"author": {"login": "fleet-bot"}, "authorAssociation": "OWNER", "body": PROPOSAL, "createdAt": "2031-01-01"},
]


def deliver(labels, text, pr=False, number=5):
    issue = {"number": number, "title": "t", "body": "b", "labels": [{"name": l} for l in labels]}
    if pr:
        issue["pull_request"] = {}
    body = json.dumps({"action": "created", "repository": REPO, "issue": issue, "comment": {
        "body": text, "author_association": "OWNER", "user": {"login": "example-owner", "type": "User"}}})
    return poll.route_message(SECRET, body, attrs("issue_comment", sign(body)))


@patch("consumer.poll.load_enabled_repos", return_value=["owner/repo"])
@patch("consumer.poll.fleet_bot_login", return_value="fleet-bot")
class OwnerReplyTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.poll.current_issue_view", return_value=(False, set()))  # open: its live read is not the subject
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.waiting.open_waits", return_value=[])
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.waiting.unacted_answer", return_value=None)
        p.start()
        self.addCleanup(p.stop)
        for name in ("consumer.poll.current_issue_labels", "consumer.decide.current_labels"):
            p = patch(name, return_value=None)  # unreadable live: the delivery's labels are used
            p.start()
            self.addCleanup(p.stop)

    def test_the_debounce_is_gone(self, *_):
        self.assertFalse(hasattr(poll, "RETRIGGER_DEBOUNCE_SECONDS"))
        self.assertFalse(hasattr(poll, "claim_retrigger"))

    @patch("consumer.poll.check_ready_for_triage", return_value="READY")
    @patch("consumer.owner_comments.fetch_raw_comments")
    def test_decision_chosen_option_resolves_it(self, raw, triage, *_):
        raw.return_value = RAW + [{"author": {"login": "example-owner"}, "authorAssociation": "OWNER", "body": "B",
                                   "createdAt": "2031-01-02"}]
        with patch("consumer.poll.log") as log:
            deliver(["needs-human"], "B")
        triage.assert_called_once()
        self.assertTrue(any("option '7d'" in str(c) for c in log.call_args_list))

    @patch("consumer.poll.check_ready_for_triage", return_value="READY")
    @patch("consumer.owner_comments.fetch_raw_comments")
    def test_decision_bare_affirmation_applies_the_recommendation(self, raw, triage, *_):
        raw.return_value = RAW + [{"author": {"login": "example-owner"}, "authorAssociation": "OWNER", "body": "Approved!",
                                   "createdAt": "2031-01-02"}]
        with patch("consumer.poll.log") as log:
            deliver(["needs-human"], "Approved!")
        triage.assert_called_once()
        self.assertTrue(any("option '7d'" in str(c) for c in log.call_args_list))

    @patch("consumer.poll.check_ready_for_triage", return_value="READY")
    @patch("consumer.owner_comments.fetch_raw_comments")
    def test_decision_anything_else_redispatches_the_parking_step(self, raw, triage, *_):
        raw.return_value = RAW + [{"author": {"login": "example-owner"}, "authorAssociation": "OWNER",
                                   "body": "neither, make it 3 days", "createdAt": "2031-01-02"}]
        with patch("consumer.poll.log") as log:
            deliver(["needs-human"], "neither, make it 3 days")
        triage.assert_called_once()
        self.assertFalse(any("resolved the decision" in str(c) for c in log.call_args_list))

    @patch("consumer.poll.dispatch_pr", return_value="SURVIVES")
    @patch("consumer.poll.fetch_pr", return_value={"headRefOid": "a", "title": "t"})
    def test_held_pr_is_reprosecuted(self, _f, dispatch_pr, *_):
        deliver(["needs-human"], "looks fine to me", pr=True)
        self.assertTrue(dispatch_pr.call_args.kwargs["force_prosecute"])

    @patch("consumer.poll.dispatch_pr")
    @patch("consumer.poll.fetch_pr", return_value={"headRefOid": "a", "title": "t", "isCrossRepository": True})
    def test_fork_pr_is_not_reprosecuted(self, _f, dispatch_pr, *_):
        with patch("consumer.poll.log") as log:
            self.assertIsNone(deliver(["needs-human"], "looks fine to me", pr=True))
        dispatch_pr.assert_not_called()
        self.assertTrue(any("fork" in str(c) for c in log.call_args_list))

    @patch("consumer.poll.check_ready_for_triage")
    @patch("consumer.waiting.recheck", return_value="released to ready")
    def test_waiting_rechecks_its_conditions(self, recheck, triage, *_):
        self.assertEqual(deliver(["waiting"], "done upstream"), "released to ready")
        recheck.assert_called_once_with(Item("owner/repo", 5, "issue"))
        triage.assert_not_called()

    @patch("consumer.poll.check_ready_for_triage")
    @patch("consumer.poll.dispatch_pr")
    @patch("consumer.waiting.recheck")
    def test_a_closed_waiting_issue_dispatches_nothing(self, recheck, dispatch_pr, triage, *_):
        with patch("consumer.poll.current_issue_view", return_value=(True, {"waiting"})):
            self.assertIsNone(deliver(["waiting"], "closing: superseded"))
        for m in (recheck, dispatch_pr, triage):
            m.assert_not_called()

    @patch("consumer.poll.check_ready_for_triage")
    @patch("consumer.poll.dispatch_pr")
    @patch("consumer.waiting.recheck")
    def test_any_other_state_is_only_recorded_as_progress(self, recheck, dispatch_pr, triage, *_):
        for labels in (["ready"], ["fleet-in-progress"], []):
            self.assertIsNone(deliver(labels, "a thought"))
        for m in (recheck, dispatch_pr, triage):
            m.assert_not_called()

    @patch("consumer.poll.check_issue_closure", return_value="CLOSE: closed")
    def test_an_owner_comment_on_an_issue_waiting_for_its_closer_reruns_the_closure_check(self, closure, *_):
        record = (1, {"targets": [("owner/repo", 9)], "reason": waiting.CLOSER_PENDING_REASON})
        with patch("consumer.poll.current_issue_view", return_value=(False, {"waiting"})), \
                patch("consumer.waiting.find_record", return_value=record):
            self.assertEqual(deliver(["waiting"], "the deploy is fine, I checked it"), "CLOSE: closed")
        closure.assert_called_once_with("owner/repo", 5, "t", "b", "main", trigger=run_item.OWNER_COMMENT)

    @patch("consumer.poll.check_issue_closure")
    def test_an_owner_comment_on_an_issue_waiting_on_its_open_pr_rechecks_the_wait(self, closure, *_):
        record = (1, {"targets": [("owner/repo", 9)], "reason": waiting.POST_MERGE_REASON})
        with patch("consumer.poll.current_issue_view", return_value=(False, {"waiting"})), \
                patch("consumer.waiting.find_record", return_value=record), \
                patch("consumer.waiting.unacted_answer", return_value=None), \
                patch("consumer.poll._recheck_waiting", return_value="still waiting on owner/repo#9") as recheck:
            self.assertEqual(deliver(["waiting"], "any news?"), "still waiting on owner/repo#9")
        recheck.assert_called_once()
        closure.assert_not_called()  # the closer never runs on work that has not merged


if __name__ == "__main__":
    unittest.main()


SCRIPT_PROPOSAL = decision.format_decision_comment(parse_decision_options(
    "Decision: who syncs\n\n### Option: Run the sync round **Recommended**\nRun shared-sync.sh on the workstation.\n"
    "Owner action: run shared-sync.sh on the workstation\n"
    "Observable result: check(file_exists, owner/repo, converged.txt)\n\n"
    "### Option: Skip\nDo nothing.\n\nVERDICT: OPTIONS"))
NOTE_PROPOSAL = SCRIPT_PROPOSAL.replace("Observable result: check(file_exists, owner/repo, converged.txt)\n", "")


def _raw(proposal, reply):
    return [
        {"author": {"login": "fleet-bot"}, "authorAssociation": "OWNER", "body": proposal, "createdAt": "2031-01-01"},
        {"author": {"login": "example-owner"}, "authorAssociation": "OWNER", "body": reply, "createdAt": "2031-01-02"},
    ]


@patch("consumer.poll.load_enabled_repos", return_value=["owner/repo"])
@patch("consumer.poll.fleet_bot_login", return_value="fleet-bot")
class OutsideFleetChoiceTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.poll.current_issue_view", return_value=(False, set()))  # open: its live read is not the subject
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.waiting.open_waits", return_value=[])
        p.start()
        self.addCleanup(p.stop)
        for name in ("consumer.poll.current_issue_labels", "consumer.decide.current_labels"):
            p = patch(name, return_value=None)
            p.start()
            self.addCleanup(p.stop)

    @patch("consumer.poll.check_ready_for_triage")
    @patch("consumer.decision.post_decision_proposal")
    @patch("consumer.waiting.wait_on", return_value=True)
    @patch("consumer.waiting.update_record", return_value=True)
    @patch("consumer.owner_comments.fetch_raw_comments")
    def test_workstation_action_waits_on_its_result(self, raw, _rec, wait_on, proposal, triage, *_):
        raw.return_value = _raw(SCRIPT_PROPOSAL, "Run the sync round")
        deliver(["needs-human"], "Run the sync round")
        wait_on.assert_called_once()
        self.assertEqual(wait_on.call_args.kwargs["checks"], [("file_exists", ("owner/repo", "converged.txt"))])
        triage.assert_not_called()
        proposal.assert_not_called()

    @patch("consumer.poll.check_ready_for_triage")
    @patch("consumer.waiting.env_for", return_value={})
    @patch("consumer.waiting._run")
    @patch("consumer.waiting.transition", return_value=True)
    @patch("consumer.waiting.record_choice", return_value=True)
    @patch("consumer.waiting.wait_on")
    @patch("consumer.owner_comments.fetch_raw_comments")
    def test_no_observable_result_goes_to_needs_human_not_waiting(self, raw, wait_on, _rec, trans, run, _env, triage, *_):
        raw.return_value = _raw(NOTE_PROPOSAL, "Run the sync round")
        deliver(["needs-human"], "Run the sync round")
        triage.assert_not_called()
        wait_on.assert_not_called()
        self.assertEqual(trans.call_args.args[1], "needs-human")
        self.assertIn("run shared-sync.sh on the workstation", run.call_args.args[0][-1])

    @patch("consumer.poll.check_ready_for_triage", return_value="READY")
    @patch("consumer.waiting.record_choice", return_value=True)
    @patch("consumer.owner_comments.fetch_raw_comments")
    def test_agent_option_redispatches(self, raw, rec, triage, *_):
        raw.return_value = _raw(SCRIPT_PROPOSAL, "Skip")
        deliver(["needs-human"], "Skip")
        triage.assert_called_once()
        rec.assert_called_once()

    @patch("consumer.owner_comments.fleet_bot_login", return_value="fleet-bot")
    @patch("consumer.decision.propose_decision")
    @patch("consumer.waiting.find_record", return_value=(None, None))
    @patch("consumer.owner_comments.fetch_raw_comments")
    def test_decider_does_not_reask_an_answer_not_yet_acted_on(self, raw, _find, propose, _bot, *_):
        raw.return_value = _raw(SCRIPT_PROPOSAL, "Run the sync round")
        out = decision.post_decision_proposal("owner/repo", 5, "ctx", "reserved", default_branch="main")
        propose.assert_not_called()
        self.assertIn("not yet acted on", out)


DISCARD_PROPOSAL = decision.format_decision_comment(parse_decision_options(
    "Decision: how to unstick the PR\n\n### Option: Wait **Recommended**\nKeep waiting.\n\n"
    "### Option: Re-dispatch builder on the current default branch, re-scoped\n"
    "Discard the stuck PR's branch and re-dispatch from the default branch.\n\nVERDICT: OPTIONS"))
DISCARD_NAME = "Re-dispatch builder on the current default branch, re-scoped"


@patch("consumer.poll.load_enabled_repos", return_value=["owner/repo"])
@patch("consumer.poll.fleet_bot_login", return_value="fleet-bot")
class DiscardStuckPrTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.poll.current_issue_view", return_value=(False, set()))  # open: its live read is not the subject
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.waiting.open_waits", return_value=[])
        p.start()
        self.addCleanup(p.stop)
        for name in ("consumer.poll.current_issue_labels", "consumer.decide.current_labels"):
            p = patch(name, return_value=None)
            p.start()
            self.addCleanup(p.stop)

    @patch("consumer.poll.check_ready_for_triage", return_value="READY")
    @patch("consumer.waiting.record_choice", return_value=True)
    @patch("consumer.discard_pr.list_open_prs",
           return_value=[{"number": 694, "body": "Refs #5", "headRefName": "agent/5", "labels": []}])
    @patch("consumer.discard_pr._run")
    @patch("consumer.discard_pr.env_for", return_value={})
    @patch("consumer.owner_comments.fetch_raw_comments")
    def test_discard_option_closes_the_pr_with_a_decision_link(self, raw, _env, run, _prs, _rec, triage, *_):
        raw.return_value = _raw(DISCARD_PROPOSAL, DISCARD_NAME)
        run.return_value.returncode = 0
        deliver(["needs-human"], DISCARD_NAME)
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[:3], ["gh", "pr", "close"])
        self.assertIn("694", cmd)
        self.assertIn("https://github.com/owner/repo/issues/5", cmd[-1])
        triage.assert_called_once()

    @patch("consumer.waiting.wait_on")
    @patch("consumer.open_pr_dependency.list_open_prs",
           return_value=[{"number": 694, "body": "Refs #5", "headRefName": "agent/5", "labels": []}])
    @patch("consumer.discard_pr.resolved_discards", return_value=[694])
    def test_triage_never_waits_on_a_discarded_pr(self, _d, _prs, wait_on, *_):
        from consumer import open_pr_dependency as opd
        self.assertIsNone(opd.route_to_open_pr("owner/repo", 5, "t", "b", exclude=[694], on_failed=self.fail))
        wait_on.assert_not_called()
