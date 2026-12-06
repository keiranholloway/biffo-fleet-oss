"""One answer path: owner_input() carries the owner's answers (with the chosen option's full text) into every
brief; an unacted answer stops a re-ask; filed items inherit answers; answers supersede waits; the startup
release hands unacted answers to owner_reply() once."""
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from consumer import decision, epic, implement, owner_comments, poll, triage, waiting
from consumer.decision_options import parse_decision_options
from consumer.test_owner_reply import deliver
from consumer.transition import Item
from consumer.test_no_verdict import Fake

PROPOSAL = decision.format_decision_comment(parse_decision_options(
    "Decision: how to raise the wait\n\n### Option: Raise the wait variables **Recommended**\n"
    "No code change and no template change.\n\n### Option: Patch the template\nChange the template.\n\nVERDICT: OPTIONS"))
FULL_TEXT = "No code change and no template change."


def c(body, at, login="example-owner", assoc="OWNER"):
    return {"author": {"login": login}, "authorAssociation": assoc, "body": body, "createdAt": at}


def fleet(body, at):
    return c(body, at, login="biffo-fleet[bot]", assoc="NONE")


COMMENTS = [fleet(PROPOSAL, "2031-10-05T10:00:00Z"), c("Raise the wait variables", "2031-10-05T10:52:47Z")]


class BriefTest(unittest.TestCase):
    def section(self):
        with patch("consumer.owner_comments.fetch_raw_comments", return_value=COMMENTS), \
             patch("consumer.owner_comments._filed_from", return_value=None), \
             patch("consumer.owner_comments._linked_prs", return_value=[]), \
             patch("consumer.owner_comments.fetch_owner_comments", return_value=[COMMENTS[1]]), \
             patch("consumer.waiting.find_record", return_value=(None, None)):
            return owner_comments.owner_input(Item("o/r", 5)).section()

    def test_option_full_text_is_in_the_implementer_and_decider_briefs(self):
        section = self.section()
        self.assertIn(FULL_TEXT, implement.build_implement_brief("t", "b", Path("/w"), "", section))
        seen = {}
        with patch("consumer.decision.owner_input", return_value=MagicMock(section=lambda: section)), \
             patch("consumer.decision.run_decider", side_effect=lambda w, brief, r, **_: seen.setdefault("b", brief)):
            decision._propose("o/r", 5, "ctx", "implementer failed", Path("/w"), None, "issue")
        self.assertIn(FULL_TEXT, seen["b"])

    def test_filed_item_carries_the_sources_answer(self):
        def raw(repo, n):
            return COMMENTS if (repo, n) == ("o/src", 3) else []

        with patch("consumer.owner_comments.fetch_raw_comments", side_effect=raw), \
             patch("consumer.owner_comments._filed_from", return_value=("o/src", 3)), \
             patch("consumer.owner_comments._linked_prs", return_value=[]), \
             patch("consumer.owner_comments.fetch_owner_comments", return_value=[]), \
             patch("consumer.waiting.find_record", return_value=(None, None)):
            got = owner_comments.owner_input(Item("o/r", 9))
        self.assertEqual(got.answers[0]["source"], "o/src#3")
        self.assertIn(FULL_TEXT, got.section())
        self.assertIn("o/src#3", got.section())


def record(*attempts, targets=()):
    return (7, {"targets": list(targets), "reason": "r", "attempts": list(attempts)})


class UnactedTest(unittest.TestCase):
    # a ruling before the newest proposal: the owner answered proposal 1, the fleet then posted proposal 2
    RAW = [fleet(PROPOSAL, "2031-10-04T06:00:00Z"), c("Raise the wait variables", "2031-10-04T06:10:00Z"),
           fleet(PROPOSAL, "2031-10-05T06:00:00Z")]

    def setUp(self):
        p = patch("consumer.triage.epic_issue_labels", return_value=set())
        p.start()
        self.addCleanup(p.stop)

    def _unacted(self, *attempts):
        with patch("consumer.owner_comments.fetch_raw_comments", return_value=self.RAW), \
             patch("consumer.waiting.find_record", return_value=record(*attempts)):
            return waiting.unacted_answer(Item("o/r", 5))

    def test_only_triage_since_is_unacted(self):
        self.assertIsNotNone(self._unacted({"at": "2031-10-05T07:00:00+00:00", "agent": "triage", "outcome": "x"}))

    def test_an_implementer_attempt_since_is_acted_on(self):
        self.assertIsNone(self._unacted({"at": "2031-10-05T07:00:00+00:00", "agent": "implementer", "outcome": "x"}))

    def test_an_implementer_attempt_before_the_answer_does_not_count(self):
        self.assertIsNotNone(self._unacted({"at": "2031-10-04T05:00:00+00:00", "agent": "implementer", "outcome": "x"}))

    @patch("consumer.triage.route_to_open_pr", new=lambda *a, **k: None)
    @patch("consumer.triage.write_dispatch_status")
    @patch("consumer.triage.load_enabled_repos", return_value=[])
    @patch("consumer.triage.fetch_referenced_specs_section", return_value="")
    @patch("consumer.triage.cleanup")
    @patch("consumer.triage.checkout_pr", return_value=Path("/w"))
    def test_triage_not_ready_proceeds_to_ready_and_posts_no_proposal(self, *_m):
        att = {"at": "2031-10-05T07:00:00+00:00", "agent": "triage", "outcome": "x"}
        with patch("consumer.owner_comments.fetch_raw_comments", return_value=self.RAW), \
             patch("consumer.owner_comments.fetch_owner_comments", return_value=[]), \
             patch("consumer.owner_comments._linked_prs", return_value=[]), \
             patch("consumer.owner_comments._filed_from", return_value=None), \
             patch("consumer.waiting.find_record", return_value=record(att)), \
             patch("consumer.triage.run_triage_check",
                   return_value=("NOT_READY", "x\n### Ask\nwhich?\nVERDICT: NOT_READY")), \
             patch("consumer.triage.apply_route", return_value=True) as route, \
             patch("consumer.triage.decide") as ask, \
             patch("consumer.decision._propose") as propose:
            out = triage.check_ready_for_triage("o/r", 5, "t", "b", "main")
            posted = decision.post_decision_proposal("o/r", 5, "ctx", "r", workdir=Path("/w"))
        route.assert_called_once_with("triage", "READY", "o/r", 5)
        ask.assert_not_called()
        propose.assert_not_called()
        self.assertTrue(out.startswith("READY"))
        self.assertIn("not yet acted on", posted)


@patch("consumer.poll.load_enabled_repos", return_value=["owner/repo"])
class SupersedeWaitsTest(unittest.TestCase):
    def test_answer_clears_the_wait_before_redispatch_and_it_is_not_recorded_again(self, *_):
        order = []
        state = {"rec": (7, {"targets": [("biffo-template", 2399)], "reason": "gap"})}

        def write(item, cid, targets, reason, **extras):
            order.append(("write", targets))
            state["rec"] = (7, {"targets": targets, "reason": reason, **extras})
            return True

        with patch("consumer.poll.current_issue_labels", return_value=None), \
             patch("consumer.poll.current_issue_view", return_value=(False, set())), \
             patch("consumer.decide.current_labels", return_value=None), \
             patch("consumer.owner_comments.fetch_raw_comments", return_value=COMMENTS), \
             patch("consumer.waiting.find_record", side_effect=lambda item: state["rec"]), \
             patch("consumer.waiting._write_record", side_effect=write), \
             patch("consumer.waiting.open_waits", return_value=[]), \
             patch("consumer.poll.check_ready_for_triage",
                   side_effect=lambda *a, **k: order.append(("triage",)) or "READY") as triage_mock:
            deliver(["needs-human"], "Raise the wait variables")
        triage_mock.assert_called_once()
        self.assertEqual(order[0], ("write", []))  # cleared first
        self.assertEqual(order[-1], ("triage",))  # then re-dispatched
        self.assertTrue(all(o[1] == [] for o in order[:-1]))  # the wait is never written again


class PlannerTest(unittest.TestCase):
    def test_brief_holds_previous_plan_and_epic_reference(self):
        b = epic.build_planner_brief("t", "b", Path("/w"), epic_repo="o/r", amendment="second amendment",
                                     previous_plan="PLAN v2 milestones", epic_number=19)
        self.assertIn("PLAN v2 milestones", b)
        self.assertIn("o/r#19", b)
        self.assertIn("second amendment", b)

    def test_dispatch_planner_passes_the_latest_plan(self):
        Fake(self)
        with patch("consumer.epic.find_latest_plan_comment", return_value="LAST PLAN"), \
             patch("consumer.epic.checkout_pr", return_value=Path("/w")), patch("consumer.epic.env_for", return_value={}), \
             patch("consumer.epic.write_dispatch_status"), patch("consumer.epic.cleanup"), \
             patch("consumer.epic.install_dependencies", return_value=""), \
             patch("consumer.epic.open_referenced_issues", return_value={}), \
             patch("consumer.epic.resolve_target_repos", return_value=[]), \
             patch("consumer.epic.owner_input", return_value=MagicMock(section=lambda: "")), \
             patch("consumer.epic.run_planner_check", return_value=(None, "")) as run:
            epic.dispatch_planner("o/r", 19, "t", "b", "main", amendment="again")
        self.assertIn("LAST PLAN", run.call_args.args[1])
        self.assertIn("o/r#19", run.call_args.args[1])


class StartupReleaseTest(unittest.TestCase):
    def test_runs_once_per_item_and_skips_an_acted_on_one(self):
        recs = {5: record({"at": "2031-10-05T11:00:00+00:00", "agent": "triage", "outcome": "x"}),
                6: record({"at": "2031-10-05T11:00:00+00:00", "agent": "implementer", "outcome": "x"})}
        rows = [{"number": 5, "labels": [{"name": "needs-human"}]}, {"number": 6, "labels": [{"name": "waiting"}]},
                {"number": 7, "labels": [{"name": "needs-human"}, {"name": "epic"}]}]

        def update(item, **ch):
            recs[item.number] = (7, {**recs[item.number][1], **ch})
            return True

        def save(item, cid, rec, attempts):
            return update(item, attempts=attempts)

        with patch("consumer.poll.load_enabled_repos", return_value=["o/r"]), \
             patch("consumer.waiting._gh_json", return_value=rows), \
             patch("consumer.poll.current_issue_labels", return_value={"needs-human"}), \
             patch("consumer.owner_comments.fetch_raw_comments", return_value=COMMENTS), \
             patch("consumer.waiting.find_record", side_effect=lambda item: recs.get(item.number, (None, None))), \
             patch("consumer.budget._save", side_effect=save), \
             patch("consumer.poll.owner_reply", return_value="READY") as reply:
            first = poll._release_answered_items()
            second = poll._release_answered_items()
        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])
        reply.assert_called_once()
        self.assertEqual(reply.call_args.args[0], Item("o/r", 5))
        self.assertEqual(reply.call_args.args[1]["body"], "Raise the wait variables")

    def test_item_already_moved_to_waiting_is_not_released(self):
        # Listed as needs-human, but its answer was applied since: read live, it is `waiting`.
        rows = [{"number": 5, "labels": [{"name": "needs-human"}]}]
        with patch("consumer.poll.load_enabled_repos", return_value=["o/r"]), \
             patch("consumer.waiting._gh_json", return_value=rows), \
             patch("consumer.poll.current_issue_labels", return_value={"waiting"}), \
             patch("consumer.owner_comments.fetch_raw_comments", return_value=COMMENTS), \
             patch("consumer.waiting.find_record", return_value=(None, None)), \
             patch("consumer.poll.owner_reply") as reply:
            out = poll._release_answered_items()
        self.assertEqual(out, [])
        reply.assert_not_called()


class HeldWaitTest(unittest.TestCase):
    def test_ready_verdict_keeps_the_open_wait(self):
        with patch("consumer.triage.waiting.open_waits", return_value=["o/r#125"]), \
             patch("consumer.triage.apply_route") as route:
            out = triage._held_wait("o/r", 126)
        self.assertIn("o/r#125", out)
        route.assert_not_called()

    def test_no_open_wait_is_not_held(self):
        with patch("consumer.triage.waiting.open_waits", return_value=[]):
            self.assertIsNone(triage._held_wait("o/r", 126))


class StalledAnswerIsNotScopeTest(unittest.TestCase):
    def test_keep_waiting_reply_is_not_an_owner_comment_for_the_brief(self):
        for text in ("Option: Keep waiting 48h", "### Option: Close as not needed", "Option: Re-run"):
            kept = owner_comments.filter_owner_comments([c(text, "2031-10-05T10:52:47Z")], None)
            self.assertEqual(kept, [], text)
        real = c("Use the other endpoint", "2031-10-05T10:52:47Z")
        self.assertEqual(owner_comments.filter_owner_comments([real], None), [real])

    def test_brief_after_keep_waiting_has_no_decided_scope(self):
        comments = [fleet("stalled", "2031-10-05T10:00:00Z"), c("Option: Keep waiting 48h", "2031-10-05T10:52:47Z")]
        with patch("consumer.owner_comments.fetch_raw_comments", return_value=comments), \
             patch("consumer.owner_comments._filed_from", return_value=None), \
             patch("consumer.owner_comments._linked_prs", return_value=[]), \
             patch("consumer.waiting.find_record", return_value=(None, None)):
            owner = owner_comments.owner_input(Item("o/r", 126))
        self.assertEqual(owner.comments, [])
        title, body = implement.build_pr_title_and_body(126, "Search box", "body", owner_comments=owner.comments)
        self.assertNotIn("Decided scope", body)
        self.assertIn("Search box", title)


if __name__ == "__main__":
    unittest.main()


class OwnerLoginAndTriageQuestionTest(unittest.TestCase):
    def test_owner_login_with_contributor_association_is_an_owner_answer(self):
        owner = c("Raise the wait variables", "2031-10-05T10:52:47Z", login="example-owner", assoc="CONTRIBUTOR")
        self.assertTrue(owner_comments.is_owner_comment(owner, None))
        stranger = c("Raise the wait variables", "2031-10-05T10:52:47Z", login="someone", assoc="CONTRIBUTOR")
        self.assertFalse(owner_comments.is_owner_comment(stranger, None))
        from consumer import decision_reply
        got = decision_reply.answers([fleet(PROPOSAL, "2031-10-05T10:00:00Z"), owner], None)
        self.assertEqual(got[0]["option"].name, "Raise the wait variables")

    def test_free_text_answer_to_a_triage_not_ready_question_is_found(self):
        from consumer import decision_reply
        ask = fleet(triage.format_not_ready_comment("why", True, "Which tenant?"), "2031-10-06T06:30:00Z")
        got = decision_reply.answers([ask, c("The demo one", "2031-10-06T06:39:50Z")], None)
        self.assertEqual([a["body"] for a in got], ["The demo one"])
        self.assertIsNone(got[0]["option"])


class TriageQuestionUnactedTest(UnactedTest):
    """The same flow when the answer is free text to a triage NOT_READY question (no options)."""
    RAW = [fleet(triage.format_not_ready_comment("why", True, "Which tenant?"), "2031-10-06T06:30:00Z"),
           c("The demo one", "2031-10-06T06:39:50Z")]

    def _unacted(self, *attempts):
        shifted = [{**a, "at": a["at"].replace("2031-10-05", "2031-10-06").replace("2031-10-04", "2031-10-06")}
                   for a in attempts]
        return super()._unacted(*shifted)

    def test_an_implementer_attempt_before_the_answer_does_not_count(self):
        self.assertIsNotNone(self._unacted({"at": "2031-10-06T05:00:00+00:00", "agent": "implementer", "outcome": "x"}))

    def test_triage_not_ready_proceeds_to_ready_and_posts_no_proposal(self):
        att = {"at": "2031-10-06T07:00:00+00:00", "agent": "triage", "outcome": "x"}
        with patch("consumer.owner_comments.fetch_raw_comments", return_value=self.RAW), \
             patch("consumer.waiting.find_record", return_value=record(att)), \
             patch("consumer.decision._propose") as propose:
            posted = decision.post_decision_proposal("o/r", 5, "ctx", "r", workdir=Path("/w"))
        propose.assert_not_called()
        self.assertIn("not yet acted on", posted)
