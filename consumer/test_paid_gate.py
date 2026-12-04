"""paid_gate: no paid live check starts while the path is known to be broken; read-only checks always run."""
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from consumer import paid_gate, verify

SHA = "a" * 40
PAID = "on dev, a founder scout completes ranking"
READ_ONLY = "on dev, the ledger shows the wall clock of the last run"
FAILED_RECORD = ("<!-- biffo-verification-record v1 -->\n- [fail] a founder scout\n  - evidence: blocked by #225\n")
PASS_RECORD = "<!-- biffo-verification-record v1 -->\n- [pass] a founder scout\n  - evidence: ok\n"


def body(items):
    return "## Done when\n" + "".join(f"- [ ] {i}\n" for i in items)


class Env:
    """A delivered change, the issue's comments, its waits and open blockers, all in memory."""

    def __init__(self, comments=(), fp="f1", open_waits=(), refs_open=()):
        self.comments, self.fp, self.open_waits, self.refs_open = list(comments), fp, list(open_waits), set(refs_open)
        self.posted: list[str] = []

    def patches(self):
        return [
            patch("consumer.waiting._merged_referencing_pr_commits", return_value=[SHA]),
            patch("consumer.checks.delivered", side_effect=lambda r, s: {"ok": True, "evidence": self.fp}),
            patch("consumer.owner_comments.fetch_raw_comments", side_effect=lambda r, n: [{"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": b}
                                                                       for b in self.comments]),
            patch("consumer.waiting.open_waits", side_effect=lambda item: list(self.open_waits)),
            patch("consumer.waiting.is_met", side_effect=lambda t, w=None: f"{t[0]}#{t[1]}" not in self.refs_open),
            patch("consumer.verify.checkout_pr", return_value=Path("w")),
            patch("consumer.verify.env_for", return_value={}),
            patch("consumer.verify.install_dependencies", return_value=""),
            patch("consumer.verify.write_dispatch_status"), patch("consumer.verify.cleanup"),
            patch("consumer.verify.owner_input", return_value=MagicMock(section=lambda: "")),
            patch("consumer.verify.fleet_evidence_for", return_value=""),
            patch("consumer.verify.post_issue_comment", side_effect=lambda r, n, b: self.posted.append(b) or True),
            patch("consumer.verify.check_issue_closure", return_value="closed"),
        ]

    def run_live(self, items, record=PASS_RECORD):
        ps = self.patches()
        for p in ps:
            p.start()
        try:
            with patch("consumer.waiting.wait_until", return_value=True) as wait, \
                 patch("consumer.verify.run_verifier", return_value=(record, record)) as run:
                out = verify.verify_live_issue("o/r", 5, "t", body(items), "main")
        finally:
            patch.stopall()
        return out, run, wait


def marker(fp, failed):
    return f"x\n{paid_gate.paid_marker(fp, failed)}"


class ClassifyTest(unittest.TestCase):
    def test_agent_runs_are_paid_and_reads_are_not(self):
        self.assertTrue(paid_gate.is_paid(PAID))
        self.assertFalse(paid_gate.is_paid(READ_ONLY))
        self.assertFalse(paid_gate.is_paid("the page's computed styles match"))

    def test_a_scout_that_also_mentions_a_read_is_still_paid(self):
        for text in ("Start a founder scout on dev and confirm the run appears in the ledger",
                     "Run a scout; check logs show no error",
                     "Founder scout completes and the CSS renders"):
            self.assertTrue(paid_gate.is_paid(text), text)


class PaidGateTest(unittest.TestCase):
    def fp_of(self, evidence):
        with patch("consumer.waiting._merged_referencing_pr_commits", return_value=[SHA]), \
             patch("consumer.checks.delivered", return_value={"ok": True, "evidence": evidence}):
            return paid_gate.fingerprint("o/r", 5)

    def test_a_repeat_with_nothing_new_waits_and_starts_no_run(self):
        env = Env(comments=[marker(self.fp_of("f1"), True)], fp="f1")
        out, run, wait = env.run_live([PAID])
        run.assert_not_called()
        wait.assert_called_once()
        self.assertIn("nothing new delivered since the last failure", wait.call_args.args[1])
        self.assertTrue(out.startswith("WAITING"))

    def test_an_open_blocker_waits_on_that_item_and_starts_no_run(self):
        env = Env(comments=[marker(self.fp_of("f1"), True)], fp="f2", open_waits=["o/r#225"])
        out, run, wait = env.run_live([PAID])
        run.assert_not_called()
        self.assertIn("o/r#225", wait.call_args.args[1])

    def test_a_blocker_named_by_the_last_failure_holds_while_open(self):
        env = Env(comments=[f"{FAILED_RECORD}\n{paid_gate.paid_marker(self.fp_of('f1'), True)}"], fp="f2",
                  refs_open={"o/r#225"})
        out, run, wait = env.run_live([PAID])
        run.assert_not_called()
        self.assertIn("o/r#225", wait.call_args.args[1])

    def test_a_read_only_check_runs_in_both_situations(self):
        for env in (Env(comments=[marker(self.fp_of("f1"), True)], fp="f1"),
                    Env(open_waits=["o/r#225"])):
            out, run, wait = env.run_live([READ_ONLY])
            run.assert_called_once()
            wait.assert_not_called()
            self.assertEqual(env.posted and paid_gate.MARKER_RE.search(env.posted[0]), None)

    def test_a_mixed_check_runs_only_the_read_only_items(self):
        env = Env(open_waits=["o/r#225"])
        out, run, wait = env.run_live([PAID, READ_ONLY])
        run.assert_called_once()
        brief = run.call_args.args[1]
        self.assertIn("HELD", brief)
        self.assertNotIn(f"- {PAID}\nLive", brief)

    def test_once_a_new_fix_is_delivered_exactly_one_paid_check_runs(self):
        env = Env(comments=[marker(self.fp_of("f1"), True)], fp="f2")
        out, run, wait = env.run_live([PAID], record=FAILED_RECORD)
        run.assert_called_once()
        wait.assert_not_called()
        m = paid_gate.MARKER_RE.search(env.posted[0])
        self.assertEqual((m.group(1), m.group(2)), (self.fp_of("f2"), "1"))
        # its failure is now the last one: the same delivery again starts nothing
        env.comments.append(env.posted[0])
        out, run, wait = env.run_live([PAID])
        run.assert_not_called()
        wait.assert_called_once()


if __name__ == "__main__":
    unittest.main()
