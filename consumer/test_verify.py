import unittest
from unittest.mock import patch
from consumer.owner_comments import OwnerInput

from consumer import verify
from consumer.test_poll import SECRET, attrs, sign
from consumer.poll import handle_message
from consumer.decide import Decision
from consumer.test_no_verdict import Fake
from consumer import no_verdict
import json

LIVE_BODY = "## Done when\n- the page works live in production\n"
PLAIN_BODY = "## Done when\n- tests pass\n"
RECORD = "<!-- biffo-verification-record v1 -->\n### Verification record\n\n- [pass] the page works live in production\n  - evidence: saw it\n"


def issue(body):
    return {"title": "T", "body": body}


class VerifyTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.waiting._merged_referencing_pr_commits", return_value=[])
        p.start()
        self.addCleanup(p.stop)

    def run_verify(self, body, comments=(), record=RECORD, pr_body="Refs #5"):
        patches = {
            "fetch_issue": patch("consumer.verify.fetch_issue", return_value=issue(body)),
            "fetch_raw_comments": patch("consumer.verify.fetch_raw_comments", return_value=list(comments)),
            "checkout_pr": patch("consumer.verify.checkout_pr", return_value="/tmp/x"),
            "write_dispatch_status": patch("consumer.verify.write_dispatch_status"),
            "install_dependencies": patch("consumer.verify.install_dependencies", return_value=""),
            "env_for": patch("consumer.verify.env_for", return_value={}),
            "cleanup": patch("consumer.verify.cleanup"),
            "fetch_owner_comments": patch("consumer.verify.owner_input", return_value=OwnerInput([], "")),
            "run_verifier": patch("consumer.verify.run_verifier", return_value=(record, "full")),
            "post": patch("consumer.verify.post_issue_comment", return_value=True),
            "closure": patch("consumer.verify.check_issue_closure", return_value="CLOSE: closed"),
        }
        m = {k: v.start() for k, v in patches.items()}
        for v in patches.values():
            self.addCleanup(v.stop)
        out = verify.verify_from_merged_pr("o/r", 9, pr_body, "main")
        return out, m

    def test_dispatch_then_evidence_then_handoff(self):
        out, m = self.run_verify(LIVE_BODY)
        m["post"].assert_called_once()
        self.assertIn(verify.marker_for("o/r", 9), m["post"].call_args[0][2])
        m["closure"].assert_called_once()
        self.assertIn("pass", m["closure"].call_args.kwargs["extra_evidence"])
        self.assertIn("closer: CLOSE", out)
        self.assertTrue(m["run_verifier"].called)

    def test_skip_when_no_live_items(self):
        out, m = self.run_verify(PLAIN_BODY)
        self.assertIsNone(out)
        m["run_verifier"].assert_not_called()
        m["closure"].assert_not_called()

    def test_skip_when_no_linked_issue(self):
        out, m = self.run_verify(LIVE_BODY, pr_body="nothing")
        self.assertIsNone(out)
        m["run_verifier"].assert_not_called()

    def test_redelivery_cut_off_before_the_closer_runs_the_closer_on_the_posted_record(self):
        # The evidence was posted, a self-deploy drain
        # stopped the closer, and the redelivery skipped as "already verified". The marker proves verification only.
        with patch("consumer.verify.current_issue_labels", return_value={"waiting"}):
            out, m = self.run_verify(LIVE_BODY, comments=[{"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": verify.marker_for("o/r", 9) + "\n" + RECORD}])
        m["run_verifier"].assert_not_called()
        m["post"].assert_not_called()
        m["closure"].assert_called_once()
        self.assertEqual(m["closure"].call_args.kwargs["extra_evidence"], RECORD.strip())
        self.assertIn("closer: CLOSE", out)

    def test_redelivery_after_the_handoff_runs_nothing(self):
        with patch("consumer.verify.current_issue_labels", return_value={"needs-human"}):
            out, m = self.run_verify(LIVE_BODY, comments=[{"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": verify.marker_for("o/r", 9) + "\n" + RECORD}])
        self.assertIn("already verified", out)
        m["run_verifier"].assert_not_called()
        m["post"].assert_not_called()
        m["closure"].assert_not_called()

    def test_no_record_is_retried_then_waits_without_comment(self):
        fake = Fake(self)
        out, m = self.run_verify(LIVE_BODY, record=None)
        self.assertTrue(no_verdict.waited(out), out)
        self.assertEqual(m["run_verifier"].call_count, 2)
        self.assertEqual(fake.needs_human, [])
        m["post"].assert_not_called()
        m["closure"].assert_not_called()


class OrderTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.waiting._merged_referencing_pr_commits", return_value=[])
        p.start()
        self.addCleanup(p.stop)

    def test_evidence_comment_precedes_closer(self):
        calls = []
        with patch("consumer.verify.fetch_issue", return_value=issue(LIVE_BODY)), \
             patch("consumer.verify.fetch_raw_comments", return_value=[]), \
             patch("consumer.verify.checkout_pr", return_value="/tmp/x"), \
             patch("consumer.verify.write_dispatch_status"), \
             patch("consumer.verify.install_dependencies", return_value=""), \
             patch("consumer.verify.env_for", return_value={}), \
             patch("consumer.verify.cleanup"), \
             patch("consumer.verify.owner_input", return_value=OwnerInput([], "")), \
             patch("consumer.verify.run_verifier", return_value=(RECORD, "full")), \
             patch("consumer.verify.post_issue_comment", side_effect=lambda *a: calls.append("post") or True), \
             patch("consumer.verify.check_issue_closure", side_effect=lambda *a, **k: calls.append("closer") or "CLOSE"):
            verify.verify_from_merged_pr("o/r", 9, "Refs #5", "main")
        self.assertEqual(calls, ["post", "closer"])

    def test_failed_post_skips_closer(self):
        with patch("consumer.verify.fetch_issue", return_value=issue(LIVE_BODY)), \
             patch("consumer.verify.fetch_raw_comments", return_value=[]), \
             patch("consumer.verify.checkout_pr", return_value="/tmp/x"), \
             patch("consumer.verify.write_dispatch_status"), \
             patch("consumer.verify.install_dependencies", return_value=""), \
             patch("consumer.verify.env_for", return_value={}), \
             patch("consumer.verify.cleanup"), \
             patch("consumer.verify.owner_input", return_value=OwnerInput([], "")), \
             patch("consumer.verify.run_verifier", return_value=(RECORD, "full")), \
             patch("consumer.verify.post_issue_comment", return_value=False), \
             patch("consumer.verify.check_issue_closure") as closer:
            out = verify.verify_from_merged_pr("o/r", 9, "Refs #5", "main")
        closer.assert_not_called()
        self.assertIn("FAILED", out)


class PollWiringTest(unittest.TestCase):
    def _run(self, verify_ret):
        body = json.dumps({"action": "closed", "repository": {"full_name": "owner/repo"},
                           "pull_request": {"number": 7, "merged": True, "head": {"sha": "abc"}, "title": "t", "body": "Refs #1", "base": {"ref": "dev"}}})
        with patch("consumer.poll.check_closure_from_merged_pr") as closure, \
             patch("consumer.poll.verify_from_merged_pr", return_value=verify_ret) as ver, \
             patch("consumer.closure.unverified_at_merge", return_value="") as unverified, \
             patch("consumer.waiting.awaits_merge", return_value=False), \
             patch("consumer.poll.load_enabled_repos", return_value=frozenset({"owner/repo"})), \
             patch("consumer.poll.check_merged_pr", return_value="x"):
            handle_message(SECRET, body, attrs(signature=sign(body)))
        unverified.assert_called_once_with("owner/repo", 7)
        return ver, closure

    def test_verifier_takes_over_closure(self):
        ver, closure = self._run("handled")
        ver.assert_called_once_with("owner/repo", 7, "Refs #1", "dev", None, "", None)
        closure.assert_not_called()

    def test_falls_back_to_closure(self):
        ver, closure = self._run(None)
        closure.assert_called_once()


if __name__ == "__main__":
    unittest.main()


@patch("consumer.verify.env_for", return_value={})
class VerifyLiveIssueTest(unittest.TestCase):
    BODY = "## Done when\n- [ ] the live run on dev passes\n"

    def setUp(self):
        p = patch("consumer.waiting._merged_referencing_pr_commits", return_value=[])
        p.start()
        self.addCleanup(p.stop)

    @patch("consumer.verify.fetch_raw_comments", return_value=[])
    @patch("consumer.verify.check_issue_closure", return_value="CLOSE: closed")
    @patch("consumer.verify.post_issue_comment", return_value=True)
    @patch("consumer.verify.run_verifier")
    @patch("consumer.verify.owner_input", return_value=OwnerInput([], ""))
    @patch("consumer.verify.install_dependencies", return_value="")
    @patch("consumer.verify.write_dispatch_status")
    @patch("consumer.verify.cleanup")
    @patch("consumer.verify.checkout_pr")
    def test_runs_verifier_posts_evidence_and_hands_to_closer(self, _co, _cl, _ws, _inst, _oc, mock_run, mock_post, mock_closer, _fc, _env):
        mock_run.return_value = ("<!-- biffo-verification-record v1 -->\n- [pass] x\n", "full")
        out = verify.verify_live_issue("o/r", 5, "t", self.BODY, "main")
        mock_run.assert_called_once()
        self.assertEqual(_inst.call_args.kwargs.get("repo_full_name"), "o/r")
        self.assertIn("issue=5", mock_post.call_args[0][2])
        self.assertIn("- [pass] x", mock_closer.call_args.kwargs["extra_evidence"])
        self.assertIn("closer: CLOSE", out)

    def test_no_live_items_runs_nothing(self, _env):
        self.assertTrue(verify.verify_live_issue("o/r", 5, "t", "plain", "main").startswith("NONE"))


@patch("consumer.closure.env_for", return_value={})
class CloserUnverifiedLiveTest(unittest.TestCase):
    @patch("consumer.verify.verify_live_issue", return_value="VERIFY: verified, evidence posted; closer: CLOSE: closed")
    @patch("consumer.closure.run_closure_check", return_value=("UNVERIFIED", "could not observe"))
    @patch("consumer.closure.owner_input", return_value=OwnerInput([], ""))
    @patch("consumer.closure.install_dependencies", return_value="")
    @patch("consumer.closure.write_dispatch_status")
    @patch("consumer.closure.cleanup")
    @patch("consumer.closure.checkout_pr")
    def test_unverified_with_live_items_dispatches_verifier(self, *args):
        mock_verify = args[-2]
        from consumer import closure
        out = closure.check_issue_closure("o/r", 5, "t", "## Done when\n- [ ] live run on dev\n", "main")
        mock_verify.assert_called_once()
        self.assertIn("dispatched verifier", out)


class VerifierAlwaysChecksTest(unittest.TestCase):
    """The verifier checks every live item itself: an owner comment is context in its brief, never a substitute.
    The old owner-confirmed shortcut read an owner comment as a pass and skipped the owner's later
    "Onboarding: **not checked**", so the verifier never ran."""
    ITEM = "Signed in as Unit Owner and Unit Staff live, GET /api/v1/roles/grantability returns grantable: true"
    BODY = f"## Done when\n- [ ] {ITEM}\n"

    def setUp(self):
        p = patch("consumer.waiting._merged_referencing_pr_commits", return_value=[])
        p.start()
        self.addCleanup(p.stop)

    def comment(self, text):
        return {"author": {"login": "example-owner"}, "authorAssociation": "OWNER",
                "body": text, "url": "https://github.com/o/r/issues/5#issuecomment-1"}

    def run_live(self, comments):
        with patch("consumer.verify.fetch_raw_comments", return_value=comments), \
             patch("consumer.verify.checkout_pr", return_value="/tmp/x"), \
             patch("consumer.verify.write_dispatch_status"), \
             patch("consumer.verify.install_dependencies", return_value=""), \
             patch("consumer.verify.env_for", return_value={}), \
             patch("consumer.verify.cleanup"), \
             patch("consumer.verify.owner_input", return_value=OwnerInput([], "")), \
             patch("consumer.verify.run_verifier", return_value=(None, "")) as rv, \
             patch("consumer.verify.post_issue_comment", return_value=True) as post, \
             patch("consumer.verify.check_issue_closure", return_value="CLOSE: closed") as closer:
            out = verify.verify_live_issue("o/r", 5, "T", self.BODY, "main")
        return out, rv, post, closer

    def test_an_owner_pass_comment_does_not_skip_the_verifier(self):
        Fake(self)
        c = self.comment("Live check: signed in as both Unit Owner and Unit Staff, "
                         "GET /api/v1/roles/grantability returns grantable: true for both.")
        out, rv, post, closer = self.run_live([c])
        self.assertEqual(rv.call_count, 2)
        self.assertIn(self.ITEM, rv.call_args[0][1])  # the brief names every live item
        self.assertFalse(hasattr(verify, "owner_confirmed_results"))

    def test_no_record_from_the_verifier_waits_and_is_not_an_owner_pass(self):
        Fake(self)
        out, rv, post, closer = self.run_live([self.comment("passes, verified, works")])
        self.assertTrue(no_verdict.waited(out), out)
        post.assert_not_called()
        closer.assert_not_called()


class RunVerifierTimeoutTest(unittest.TestCase):
    def test_timeout_returns_killed_text(self):
        import subprocess
        from pathlib import Path

        with patch("consumer.verify.run_bounded", side_effect=subprocess.TimeoutExpired("x", 1)), \
             patch("consumer.verify.agent_output_path", return_value=Path("/nonexistent/out")):
            record, text = verify.run_verifier(Path("/tmp"), "brief", "o/r")
        self.assertIsNone(record)
        self.assertIn("timed out", text)


class RunVerifierRecordTest(unittest.TestCase):
    """biffo-fleet#1282: the verifier's record was discarded, and the run counted as having no verdict, because the
    agent ended its message with a `VERDICT:` line after the record."""

    def _run(self, text):
        import json
        import subprocess
        import tempfile
        from pathlib import Path

        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        out = Path(d.name) / "verifier-output.json"
        out.write_text(json.dumps({"result": text}))
        with patch("consumer.verify.run_bounded", return_value=subprocess.CompletedProcess([], 0, "", "")), \
                patch("consumer.verify.agent_output_path", return_value=out), \
                patch("consumer.verify.self_verify.is_fleet_repo", return_value=False):
            return verify.run_verifier(Path("/tmp"), "brief", "o/r")

    def test_a_line_after_the_record_does_not_discard_it(self):
        for tail in ("\n\nVERDICT: fail", "\n\nVERDICT: unverifiable", ""):
            with self.subTest(tail=tail):
                record, _ = self._run(
                    "Prose first.\n\n<!-- biffo-verification-record v1 -->\n### Verification record\n\n"
                    "- [fail] the scout completes ranking\n  - evidence: it hit the 240s wall clock" + tail)
                self.assertIsNotNone(record)
                self.assertIn("- [fail] the scout completes ranking", record)

    def test_a_record_cut_before_a_later_result_is_no_verdict(self):
        head = "<!-- biffo-verification-record v1 -->\n### Verification record\n\n- [pass] item A\n"
        fail = "\n- [fail] item B on dev\n  - evidence: HTTP 500"
        for rest in ("  - evidence: ran the spec:\n    3 passed (12s)" + fail,
                     "  - evidence: it wraps\nonto a second line" + fail,
                     "- [FAIL] item B",
                     "\n**Post-merge**" + fail,
                     "\n### Post-merge" + fail,
                     "- FAIL: item B\n  - evidence: HTTP 500"):
            with self.subTest(rest=rest):
                record, _ = self._run(head + rest)
                self.assertIsNone(record)

    def test_the_marker_counts_only_as_a_whole_line(self):
        marker = "<!-- biffo-verification-record v1 -->"
        text = (f"{marker}\n- [fail] item A\n- [pass] item B\n  - evidence: the comment has {marker}\n"
                f"- [pass] item C\n\nThe record above starts with {marker} as asked.")
        record, _ = self._run(text)
        for item in ("- [fail] item A", "- [pass] item B", "- [pass] item C"):
            self.assertIn(item, record)

    def test_no_record_is_still_no_verdict(self):
        record, _ = self._run("Prose only.\n\nVERDICT: fail")
        self.assertIsNone(record)


class DeliveryGateRefusedWaitTest(unittest.TestCase):
    @patch("consumer.waiting._merged_referencing_pr_commits", return_value=["3357890a" + "0" * 32])
    @patch("consumer.verify.self_verify.is_fleet_repo", return_value=False)
    def test_refused_wait_because_now_met_lets_verification_proceed(self, _fleet, _shas):
        from consumer import checks, waiting

        met = [{"ok": False, "evidence": "not delivered: x"}, {"ok": True, "evidence": "delivered"}]
        with patch.object(checks, "delivered", side_effect=met), \
                patch.object(waiting, "wait_on", side_effect=lambda *a, on_refusal=None, **k: on_refusal("already met")) as w, \
                patch.object(waiting, "_refuse") as refuse:
            self.assertIsNone(verify.delivery_gate("o/r", 5))
        w.assert_called_once()
        refuse.assert_not_called()
