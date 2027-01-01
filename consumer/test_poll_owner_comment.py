import json
import unittest
from unittest.mock import patch

from consumer import poll, run_item
from consumer.transition import Item
from consumer.test_poll import SECRET, attrs, sign

REPO = {"full_name": "owner/repo", "default_branch": "main"}


def comment_body(labels=("needs-human",), assoc="OWNER", login="example-owner", utype="User", text="do X",
                 pr=False, number=5):
    issue = {"number": number, "title": "t", "body": "b", "labels": [{"name": l} for l in labels]}
    if pr:
        issue["pull_request"] = {}
    return json.dumps({
        "action": "created", "repository": REPO, "issue": issue,
        "comment": {"body": text, "author_association": assoc, "user": {"login": login, "type": utype}},
    })


def edited_body(changes=True, labels=("needs-human",), login="example-owner"):
    p = {"action": "edited", "repository": REPO, "sender": {"login": login, "type": "User"},
         "issue": {"number": 5, "title": "t", "body": "b", "labels": [{"name": l} for l in labels]}}
    if changes:
        p["changes"] = {"body": {"from": "old"}}
    return json.dumps(p)


def route(body, event="issue_comment"):
    return poll.route_message(SECRET, body, attrs(event, sign(body)))


@patch("consumer.poll.load_enabled_repos", return_value=["owner/repo"])
@patch("consumer.poll.fleet_bot_login", return_value="fleet-bot")
@patch("consumer.poll.check_ready_for_triage", return_value="READY")
class OwnerCommentTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.poll.current_issue_view", return_value=(False, set()))  # open: its live read is not the subject
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.waiting.find_record", return_value=(None, None))
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.owner_comments.fetch_raw_comments", return_value=[])  # the reply's read: no choice
        p.start()
        self.addCleanup(p.stop)

    def test_owner_comment_on_needs_human_dispatches_triage(self, triage, *_):
        route(comment_body())
        triage.assert_called_once()

    def test_bot_comment_triggers_nothing(self, triage, *_):
        route(comment_body(login="fleet-bot"))
        route(comment_body(login="x[bot]", utype="Bot", number=6))
        triage.assert_not_called()

    def test_non_owner_triggers_nothing(self, triage, *_):
        route(comment_body(assoc="NONE"))
        triage.assert_not_called()

    def test_non_parked_issue_triggers_nothing(self, triage, *_):
        route(comment_body(labels=("ready",)))
        triage.assert_not_called()

    @patch("consumer.poll.is_repo_maintainer", return_value=True)
    def test_edit_with_body_change_dispatches(self, _m, triage, *_):
        route(edited_body(), "issues")
        triage.assert_called_once()

    @patch("consumer.poll.is_repo_maintainer", return_value=True)
    def test_edit_without_body_change_triggers_nothing(self, _m, triage, *_):
        route(edited_body(changes=False), "issues")
        triage.assert_not_called()

    @patch("consumer.poll.is_repo_maintainer", return_value=True)
    def test_edit_by_bot_or_non_parked_triggers_nothing(self, _m, triage, *_):
        route(edited_body(login="fleet-bot"), "issues")
        route(edited_body(labels=("ready",)), "issues")
        triage.assert_not_called()

    @patch("consumer.poll.dispatch_pr", return_value="SURVIVES")
    @patch("consumer.poll.fetch_pr", return_value={"headRefOid": "a", "title": "t"})
    def test_held_pr_comment_reprosecutes(self, _f, dispatch_pr, triage, *_):
        route(comment_body(labels=("needs-human",), pr=True))
        dispatch_pr.assert_called_once()
        triage.assert_not_called()

    @patch("consumer.poll.dispatch_pr")
    def test_stateless_pr_comment_reprosecutes(self, dispatch_pr, triage, *_):
        # A PR with no state has nothing else to move it: the owner's reply re-prosecutes.
        with patch("consumer.poll.fetch_pr", return_value={"headRefOid": "a", "title": "t", "state": "OPEN"}):
            route(comment_body(labels=(), pr=True))
        dispatch_pr.assert_called_once()
        self.assertTrue(dispatch_pr.call_args.kwargs["force_prosecute"])

    @patch("consumer.poll.dispatch_pr")
    def test_closed_pr_comment_triggers_nothing(self, dispatch_pr, triage, *_):
        with patch("consumer.poll.fetch_pr", return_value={"headRefOid": "a", "title": "t", "state": "MERGED"}):
            route(comment_body(labels=(), pr=True))
        dispatch_pr.assert_not_called()

    @patch("consumer.poll.epic_decision_phase", return_value="plan")
    @patch("consumer.poll.process_plan_approval", return_value="ok")
    @patch("consumer.poll.dispatch_planner", return_value="PLAN")
    def test_epic_approval_and_amendment(self, planner, approve, _phase, triage, *_):
        route(comment_body(labels=("epic", "needs-human"), text="Approved!"))
        approve.assert_called_once()
        planner.assert_not_called()
        route(comment_body(labels=("epic", "needs-human"), text="split M2 in two", number=9))
        planner.assert_called_once()
        self.assertEqual(planner.call_args.kwargs["amendment"], "split M2 in two")
        triage.assert_not_called()


if __name__ == "__main__":
    unittest.main()


@patch("consumer.poll.load_enabled_repos", return_value=["owner/repo"])
@patch("consumer.poll.fleet_bot_login", return_value="fleet-bot")
@patch("consumer.poll.check_ready_for_triage", return_value="READY")
class ParkedEpicCommentTest(unittest.TestCase):
    """An owner comment on a `needs-human` epic whose milestones exist re-runs the closer on the epic (epics close by the closer checking their own criteria). It never re-plans or files milestones."""

    def setUp(self):
        p = patch("consumer.poll.current_issue_view", return_value=(False, set()))  # open: its live read is not the subject
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.waiting.unacted_answer", return_value=None)
        p.start()
        self.addCleanup(p.stop)

    def _run(self, text="Approved", labels=("epic", "needs-human"), milestones=True, met=True, rec=None,
             choice=None, **kw):
        rec = rec if rec is not None else {"targets": [("owner/repo", 7)]}
        self.recheck = patch("consumer.poll._recheck_waiting", return_value="rechecked").start()
        self.addCleanup(patch.stopall)
        self.keep = patch("consumer.stall.keep_waiting", return_value=True).start()
        resolved = (type("O", (), {"name": choice})(), None) if choice else None
        with patch("consumer.poll.has_milestones", return_value=milestones), \
                patch("consumer.poll.waiting.find_record", return_value=(1, rec)), \
                patch("consumer.poll.waiting.is_met", return_value=met), \
                patch("consumer.poll._resolved_choice", return_value=resolved), \
                patch("consumer.poll.run_counted_epic_closure", return_value="CLOSE: closed") as closure, \
                patch("consumer.poll.process_plan_approval", return_value="ok") as approve, \
                patch("consumer.poll.dispatch_planner", return_value="PLAN") as planner:
            route(comment_body(labels=labels, text=text, **kw))
        return closure, approve, planner

    def test_a_comment_reruns_the_closure_check_not_the_plan(self, *_):
        for text in ("Approved", "The export endpoint still lacks pagination"):
            with self.subTest(text=text):
                closure, approve, planner = self._run(text)
                closure.assert_called_once_with("owner/repo", 5, trigger=run_item.OWNER_COMMENT)
                approve.assert_not_called()
                planner.assert_not_called()

    def test_open_milestone_runs_no_closure_check(self, *_):
        for labels in (("epic", "needs-human"), ("epic", "waiting", "needs-human")):
            closure, _a, _p = self._run("thanks", labels=labels, met=False)
            closure.assert_not_called()
            self.recheck.assert_called_once()

    def test_keep_waiting_on_escalated_epic_runs_no_closure(self, *_):
        rec = {"targets": [("owner/repo", 7)], "stall": {"escalated_at": 1}}
        with patch("consumer.stall.escalated", return_value=True):
            closure, _a, _p = self._run("Option: Keep waiting 48h", rec=rec, met=False, choice="Keep waiting 48h")
        self.keep.assert_called_once()
        closure.assert_not_called()

    def test_bot_comment_does_nothing(self, *_):
        closure, approve, planner = self._run("validated", login="fleet-bot")
        closure.assert_not_called()

    def test_an_epic_without_milestones_is_still_at_its_plan_decision(self, *_):
        with patch("consumer.poll.epic_decision_phase", return_value="plan"):
            closure, approve, planner = self._run("Approved", milestones=False)
        closure.assert_not_called()
        approve.assert_called_once()

    def test_the_validation_path_is_gone(self, *_):
        from consumer import epic
        for name in ("process_epic_validation", "PHASE_VALIDATION", "format_completion_comment", "names_concrete_gap"):
            self.assertFalse(hasattr(epic, name), name)
