"""ADR-0020 path 4: DECISION vs CAPABILITY. A capability failure is needs-human and files nothing."""
import os
import tempfile
import unittest
from unittest.mock import patch

from consumer import capability_gap, escalate, waiting
from consumer.test_capability_gap import FakeGitHub as GapGitHub
from consumer.test_waiting import FakeGitHub as WaitGitHub
from consumer.transition import Item

FLEET = "example-owner/biffo-fleet"


class GapFlowTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        p = patch.dict(os.environ, {"FLEET_STATE_DIR": d.name})
        p.start()
        self.addCleanup(p.stop)
        self.gh = GapGitHub()
        self.transitions, self.waits, self.comments = [], [], []
        for q in (
            patch("consumer.capability_gap.subprocess.run", self.gh.run),
            patch("consumer.capability_gap.env_for", return_value={}),
            patch("consumer.escalate.transition", side_effect=lambda i, s: self.transitions.append((i, s)) or True),
            patch("consumer.transition.transition", side_effect=lambda i, s: self.transitions.append((i, s)) or True),
            patch("consumer.waiting.wait_on", side_effect=lambda i, t, r="": self.waits.append((i, t, r)) or True),
            patch("consumer.escalate.post_issue_comment", side_effect=lambda r, n, b: self.comments.append((r, n, b)) or True),
        ):
            q.start()
            self.addCleanup(q.stop)

    def test_identity_ignores_numbers_paths_and_hashes_of_an_exception(self):
        a = escalate.gap_identity(escalate.exception_fault(OSError("push failed in /tmp/x42/work at deadbeef1 after 3 tries\nmore")))
        b = escalate.gap_identity(escalate.exception_fault(OSError("push failed in /var/y/work at cafebabe22 after 9 tries")))
        self.assertEqual(a, b)
        self.assertNotEqual(a, escalate.gap_identity(escalate.exception_fault(OSError("disk is full"))))
        self.assertNotEqual(a, escalate.gap_identity(escalate.exception_fault(ValueError("push failed in work after tries"))))

    def test_identity_is_fault_kind_plus_detail_never_a_verdict(self):
        for fault in (escalate.exception_fault(OSError("boom")), escalate.push_timeout_fault("git push timed out", "o/r"),
                      escalate.missing_file_fault("/etc/creds.json"), escalate.host_resource_fault("/tmp space 97%")):
            ident = escalate.gap_identity(fault)
            self.assertTrue(ident.startswith(fault.kind + ": "), ident)
            for token in ("RETRIES_EXHAUSTED", "COULD_NOT_COMPLETE", "UNVERIFIED", "NONE", "implementer"):
                self.assertNotIn(token, ident)
        self.assertIn("/etc/creds.json", escalate.gap_identity(escalate.missing_file_fault("/etc/creds.json")))
        import inspect
        self.assertEqual(list(inspect.signature(escalate.gap_identity).parameters), ["fault"])

    def test_each_detected_fault_is_needs_human_with_its_identity_and_files_nothing(self):
        faults = [escalate.exception_fault(OSError("No space left on device: /tmp/w9")),
                  escalate.push_timeout_fault("git push timed out after 900s (pre-push hook hung)", "o/r"),
                  escalate.missing_file_fault("/etc/fleet/creds.json"),
                  escalate.host_resource_fault("/tmp space 97%, inodes 40% (threshold 90%)")]
        with patch("consumer.escalate.fail", return_value=True) as failed:
            for i, fault in enumerate(faults, start=1):
                with self.subTest(kind=fault.kind):
                    self.assertTrue(escalate.fail_on_fault(Item("o/r", i), "implementer", "ERROR", fault))
                    self.assertEqual(failed.call_args.args,
                                     (Item("o/r", i), "implementer", "ERROR", escalate.gap_identity(fault), fault.detail))
        self.assertEqual(self.gh.issues, [])
        self.assertEqual(self.waits, [])
        self.assertTrue(all(s != "needs-human" for _, s in self.transitions))

    def test_host_resource_deferral_files_a_gap_with_detail_and_done_when(self):
        from consumer import tmp_hygiene
        with patch.object(tmp_hygiene, "usage_percent", return_value=(97.0, 10.0)), \
                patch.object(tmp_hygiene, "reap_stale", return_value=(0, 0)):
            self.assertFalse(tmp_hygiene.guard_dispatch())
        self.assertEqual(len(self.gh.issues), 1)
        body = self.gh.issues[0]["body"]
        self.assertIn(f"{tmp_hygiene.work_root()} space 97%", body)
        self.assertIn("### Done-when\n- [ ] ", body)
        self.assertIn("at or below the headroom threshold", body)
        self.assertEqual(self.transitions, [(Item(FLEET, 100), "ready")])

    def test_missing_credential_file_error_is_needs_human_and_files_nothing(self):
        from consumer.credentials import MissingFileError
        from consumer import poll, issue_state
        err = MissingFileError("credentials file does not exist: /etc/fleet/c.json", "/etc/fleet/c.json")
        with patch("consumer.poll.current_issue_labels", return_value={issue_state.STATE_IN_PROGRESS}), \
                patch("consumer.poll.lease.hold") as hold, patch("consumer.implement.post_comment_on_issue"), \
                patch("consumer.routes.finish_route"), patch("consumer.escalate.fail", return_value=True) as failed:
            hold.return_value.__enter__.return_value = True
            with self.assertRaises(MissingFileError):
                with poll._claimed_work("o/r", 7):
                    raise err
        self.assertEqual(failed.call_args.args[0], Item("o/r", 7))
        self.assertIn("/etc/fleet/c.json", failed.call_args.args[3])
        self.assertEqual(self.gh.issues, [])
        self.assertEqual(self.waits, [])
        self.assertTrue(all(s != "needs-human" for _, s in self.transitions))

    def test_self_deploy_draining_deferral_files_no_gap(self):
        from consumer import poll, issue_state, pool
        with patch("consumer.poll.current_issue_labels", return_value={issue_state.STATE_IN_PROGRESS}), \
                patch("consumer.poll.lease.hold") as hold, patch("consumer.implement.post_comment_on_issue") as post:
            hold.return_value.__enter__.return_value = True
            with self.assertRaises(pool.AgentDeferred):
                with poll._claimed_work("o/r", 7):
                    raise pool.AgentDeferred("self-deploy draining")
        post.assert_not_called()
        self.assertEqual(self.gh.issues, [])
        self.assertEqual(self.waits, [])

class ReleaseTest(unittest.TestCase):
    def test_closing_the_gap_issue_releases_its_waiters_to_ready(self):
        fake = WaitGitHub({("o/r", 5): {"labels": ["fleet-in-progress"]}, (FLEET, 100): {}})
        with fake:
            with patch("consumer.waiting.load_enabled_repos", return_value=["o/r", FLEET]), \
                    patch("consumer.waiting._referencing_prs", return_value=[]), \
                    patch("consumer.waiting._closing_commit", return_value=""):  # closed with no change to run
                self.assertTrue(waiting.wait_on(Item("o/r", 5), [f"{FLEET}#100"], "fleet gap: x"))
                self.assertEqual(fake.transitions[-1], ("o/r", 5, "waiting"))
                fake.issues[(FLEET, 100)]["state"] = "closed"
                waiting.recheck_waiters(FLEET, 100)
        self.assertEqual(fake.transitions[-1], ("o/r", 5, "ready"))


class DecideTest(unittest.TestCase):
    def test_a_decision_posts_the_proposal_and_parks_at_needs_human(self):
        with patch("consumer.decision.post_decision_proposal", return_value="options proposed, labelled needs-human") as prop, \
                patch("consumer.escalate.post_issue_comment") as diag:
            r = escalate.decide(Item("o/r", 4), context="c", reserved="r", fallback_comment="d", workdir=__import__("pathlib").Path("/w"))
        prop.assert_called_once()
        diag.assert_not_called()
        self.assertTrue(r)
        self.assertEqual(r.proposed, "options proposed, labelled needs-human")

    def test_no_usable_proposal_posts_the_diagnosis_and_still_parks(self):
        with patch("consumer.decision.post_decision_proposal", return_value=None), \
                patch("consumer.escalate.transition", return_value=True) as t, \
                patch("consumer.escalate.post_issue_comment") as diag:
            r = escalate.decide(Item("o/r", 4), context="c", reserved="r", fallback_comment="diagnosis",
                                workdir=__import__("pathlib").Path("/w"))
        diag.assert_called_once_with("o/r", 4, "diagnosis")
        t.assert_called_once_with(Item("o/r", 4), "needs-human")
        self.assertTrue(r)


class DecisionRoutesTest(unittest.TestCase):
    """Every DECISION route ends at needs-human with the decider's proposal comment posted. No other route
    reaches the decider: a fleet failure is needs-human (consumer/test_needs_human.py)."""

    def test_each_decision_route_posts_a_proposal_and_parks(self):
        from pathlib import Path

        from consumer.routes import DECISION, ROUTES
        from consumer.test_decision import PROPOSAL
        routes = [(k, r) for k, r in ROUTES.items() if r.human == DECISION]
        self.assertEqual(len(routes), 6)  # verification outcomes (10-09) and epic validation (10-10) left needs-human
        for (agent, outcome), r in routes:
            with self.subTest(agent=agent, outcome=outcome):
                posted, parked = [], []
                with patch("consumer.decision.run_decider", return_value=PROPOSAL), \
                        patch("consumer.decision._post_comment", side_effect=lambda repo, n, body: posted.append(body) or True), \
                        patch("consumer.transition.transition", side_effect=lambda i, st: parked.append((i, st)) or True), \
                        patch("consumer.decision.transition", side_effect=lambda i, st: parked.append((i, st)) or True), \
                        patch("consumer.routes.finish_route"), \
                        patch("consumer.escalate.post_issue_comment") as diag:
                    res = escalate.decide(Item("o/r", 4, r.kind), context="c", reserved="r", fallback_comment="diag",
                                          agent=agent, outcome=outcome, workdir=Path("/w"))
                self.assertTrue(res)
                self.assertEqual(len(posted), 1)
                self.assertIn("### Option:", posted[0])
                self.assertIn("**Recommended**", posted[0])
                self.assertEqual([st for _, st in parked], ["needs-human"])
                diag.assert_not_called()


if __name__ == "__main__":
    unittest.main()
