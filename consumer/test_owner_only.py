"""An owner-only milestone is held for the owner: never claimed, triaged into `ready` or handed to the implementer."""
import contextlib
import unittest
from unittest.mock import patch

from consumer import no_verdict, owner_only, poll, triage
from consumer.decision_options import parse_decision_options
from consumer.decision_reply import PROPOSAL_MARKER
from consumer.transition import Item

# The three live bodies this was written for.
PROBE = ("Part of #910\n\nThis is an owner action with no code to build. Agents do not hold the App key, so do not "
         "dispatch an implementer.\n\n- Run the probe against the live App.\n\nDone when:\n"
         "- The owner has recorded the probe results and the chosen source on this issue.")
RELEASE = ("Part of #910\n\nThis is an owner action with no code to build, so do not dispatch an implementer. It "
           "tracks the closing step.\n\nDone when:\n- The owner has recorded the time.")
DECISIONS = ("## Owner decisions and actions before the public release\n\nThese need the owner: there is no code for "
             "the fleet to build here. Do not dispatch an implementer.\n\n### Done when\n\n- [ ] Recorded.")
WRAPPED = "This is an owner action with no code to build, so do not\ndispatch an implementer."


class DetectionTest(unittest.TestCase):
    def test_live_bodies_are_owner_only(self):
        for body in (PROBE, RELEASE, DECISIONS, WRAPPED):
            self.assertTrue(owner_only.is_owner_only(body), body)

    def test_a_body_that_only_mentions_the_instruction_is_not_held(self):
        for body in (
            None, "", "Add a command.\n\nDone when:\n- A test passes.",
            f"The fleet dispatched anyway.\n\n### Evidence\n```\n{PROBE}\n```",
            "The body read:\n\n" + "\n".join(f"> {line}" for line in RELEASE.splitlines()),
            'A body saying "no code to build, so do not dispatch an implementer" was dispatched.',
            "#914's body says \"do not dispatch an implementer\", yet there is no code to build.",
            "There is no code to build.\n\nDo not dispatch an implementer.",
            f"## Milestones\n\n### Milestone: Owner runs it\n{PROBE}",
        ):
            self.assertFalse(owner_only.is_owner_only(body), body)


class _Fleet(unittest.TestCase):
    def setUp(self):
        self.labels = {"ready"}
        self.closed = "NOT_CLOSE: left untouched"
        self.comments = []
        self.existing = []  # the comments already on the item
        patches = {
            "closer": patch.object(owner_only, "check_issue_closure", side_effect=lambda *a, **k: self.closed),
            "labels": patch.object(owner_only, "current_issue_labels", side_effect=lambda *a: set(self.labels)),
            "poll_labels": patch.object(poll, "current_issue_labels", side_effect=lambda *a: set(self.labels)),
            "post": patch.object(owner_only, "post_issue_comment",
                                 side_effect=lambda r, n, body: self.comments.append(body) or True),
            "route": patch.object(owner_only, "apply_route", return_value=True),
            "record": patch.object(owner_only.waiting, "find_record", return_value=(None, None)),
            "comments": patch.object(owner_only, "fetch_raw_comments", side_effect=lambda *a: self.existing),
            "steps": patch.object(owner_only.owner_steps, "work_out", return_value="**You need to:** run the probe."),
            "implement": patch.object(poll, "implement_issue"),
            "claim": patch.object(poll, "claim_ready_issue"),
            "triage_agent": patch.object(triage, "run_triage_check"),
            "open_pr": patch.object(triage, "route_to_open_pr", return_value=None),
            "cold_closer": patch.object(poll, "check_issue_closure"),
            "migrate": patch.object(poll.waiting, "migrate_issue", return_value=False),
            "discards": patch("consumer.discard_pr.resolved_discards", return_value=set()),
        }
        self.mocks = {name: p.start() for name, p in patches.items()}
        self.addCleanup(patch.stopall)
        self.mocks["lease"] = patch.object(poll, "_claimed_work",
                                           side_effect=lambda *a: contextlib.nullcontext(True)).start()

    def dispatch(self, body=PROBE):
        return poll.dispatch_issue("o/r", 914, "Owner runs the probe", body, "main")

    def assert_nothing_built(self):
        for name in ("implement", "claim", "triage_agent"):
            self.mocks[name].assert_not_called()


class DispatchTest(_Fleet):
    def test_ready_owner_item_is_parked_with_a_decision_and_never_implemented(self):
        outcome = self.dispatch()
        self.assertEqual(outcome, "OWNER_ONLY: no implementer dispatched, labelled needs-human")
        self.assert_nothing_built()
        self.mocks["route"].assert_called_once_with("triage", "NOT_READY", "o/r", 914)
        self.assertEqual(len(self.comments), 1)
        self.assertTrue(self.comments[0].startswith("**You need to:** run the probe."))
        self.assertIn(PROPOSAL_MARKER, self.comments[0])
        self.assertEqual(len(parse_decision_options(self.comments[0]).options), 2)

    def test_closer_re_queued_gaps_do_not_override_the_hold(self):
        with patch("consumer.closure_gaps.fetch_requeued_gaps", return_value=["record the results"]):
            self.dispatch()
        self.assert_nothing_built()

    def test_item_the_owner_already_did_is_closed_not_parked(self):
        self.closed = "CLOSE: closed"
        self.assertEqual(self.dispatch(), "OWNER_ONLY: CLOSE: closed")
        self.mocks["route"].assert_not_called()
        self.assertEqual(self.comments, [])
        self.assertTrue(self.mocks["closer"].call_args.kwargs["quiet"])

    def test_a_close_the_closer_did_not_carry_out_still_parks(self):
        self.closed = "CLOSE: live instances not moved, left untouched"
        self.dispatch()
        self.mocks["route"].assert_called_once()

    def test_failed_closure_check_still_parks(self):
        self.mocks["closer"].side_effect = RuntimeError("checkout failed")
        self.dispatch()
        self.assert_nothing_built()
        self.mocks["route"].assert_called_once()

    def test_item_no_longer_ready_is_left_alone(self):
        self.labels = {"needs-human"}
        self.assertEqual(self.dispatch(), "not claimed")
        self.mocks["closer"].assert_not_called()
        self.assertEqual(self.comments, [])


class TriageTest(_Fleet):
    def test_new_owner_item_is_held_after_one_closure_check(self):
        self.labels = set()
        with patch.object(poll, "_is_waiting", return_value=False):
            outcome = poll.dispatch_issue_triage("o/r", 914, "Owner runs the probe", PROBE, "main")
        self.assertTrue(outcome.startswith("OWNER_ONLY: no implementer"), outcome)
        self.assert_nothing_built()
        self.mocks["cold_closer"].assert_not_called()
        self.mocks["closer"].assert_called_once()

    def test_a_resumed_intake_still_checks_an_owner_item(self):
        self.labels = set()
        with patch("consumer.closure.fetch_issue", return_value={"title": "Owner runs the probe", "body": PROBE}), \
                patch("consumer.escalate._default_branch", return_value="main"):
            outcome = no_verdict._run_resume(Item("o/r", 914), no_verdict.RESUME_INTAKE)
        self.assertTrue(outcome.startswith("OWNER_ONLY:"), outcome)
        self.mocks["closer"].assert_called_once()
        self.assertTrue(self.mocks["closer"].call_args.kwargs["quiet"])

    def test_owner_activity_on_a_parked_item_rechecks_without_asking_again(self):
        self.labels = {"needs-human"}
        self.existing = [{"body": owner_only.format_ask("**You need to:** run the probe."),
                          "author": {"login": "biffo-fleet[bot]", "type": "Bot"}}]
        outcome = triage.check_ready_for_triage("o/r", 914, "Owner runs the probe", PROBE, "main")
        self.assertIn("stays needs-human", outcome)
        self.assert_nothing_built()
        self.mocks["route"].assert_not_called()
        self.assertEqual(len(self.comments), 1)
        self.assertNotIn(PROPOSAL_MARKER, self.comments[0])


if __name__ == "__main__":
    unittest.main()
