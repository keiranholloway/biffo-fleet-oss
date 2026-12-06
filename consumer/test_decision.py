import json
import re
import tempfile
import unittest
from pathlib import Path
from consumer.transition import Item
from unittest.mock import MagicMock, patch
from consumer.owner_comments import OwnerInput

from consumer import decision, epic, triage
from consumer.decision_options import parse_decision_options

PROPOSAL = parse_decision_options(
    "Decision: pick a dedup window\n\n### Option: 24h\nShort window.\n\n"
    "### Option: 7d **Recommended**\nLong window, because reopens are slow.\n\nVERDICT: OPTIONS"
)
WORKDIR = Path("/tmp/fake-workdir")
TRIAGE_TEXT = "reasoning\n### Reserved decision\n\"neither direction should be picked\"\n### Ask\nA or B?\nVERDICT: NOT_READY"


def ok(rc=0):
    return MagicMock(returncode=rc, stdout="", stderr="")


class ProposeDecisionTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.waiting.unacted_answer", return_value=None)
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.decision.owner_input", return_value=OwnerInput([], ""))
        p.start()
        self.addCleanup(p.stop)

    @patch("consumer.decision.run_decider", return_value=PROPOSAL)
    def test_returns_marked_comment_and_posts_nothing(self, _d):
        with patch("consumer.decision.run_bounded") as gh, patch("consumer.transition._write_issue") as st:
            c = decision.propose_decision("o/r", 1, "ctx", "reserved", workdir=WORKDIR)
        gh.assert_not_called()
        st.assert_not_called()
        self.assertIn(decision.DECISION_COMMENT_MARKER, c)
        self.assertIn("### Option: 7d **Recommended**", c)
        self.assertIn("### Option: 24h", c)

    @patch("consumer.decision.run_decider", return_value=None)
    def test_no_verdict_returns_none(self, _d):
        self.assertIsNone(decision.propose_decision("o/r", 1, "ctx", "reserved", workdir=WORKDIR))

    @patch("consumer.decision.run_decider", return_value=PROPOSAL)
    @patch("consumer.transition._write_issue", return_value=True)
    @patch("consumer.decision.run_bounded", return_value=ok())
    @patch("consumer.decision.env_for", return_value={})
    def test_wrapper_posts_and_parks(self, _e, gh, st, _d):
        out = decision.post_decision_proposal("o/r", 1, "ctx", "reserved", workdir=WORKDIR)
        self.assertIn("labelled needs-human", out)
        self.assertIn("--body", gh.call_args[0][0])
        st.assert_called_once_with(Item("o/r", 1), decision.STATE_NEEDS_HUMAN)

    @patch("consumer.decision.run_decider", return_value=None)
    @patch("consumer.transition._write_issue")
    @patch("consumer.decision.run_bounded")
    def test_wrapper_no_verdict_posts_nothing(self, gh, st, _d):
        self.assertIsNone(decision.post_decision_proposal("o/r", 1, "ctx", "reserved", workdir=WORKDIR))
        gh.assert_not_called()
        st.assert_not_called()


class DeclinedProposalTest(unittest.TestCase):
    """A decider with nothing to propose has finished its run: followed to the letter, its brief must not
    produce a run the fleet counts as ending without a verdict (retried, then a wait on a fleet gap)."""

    def declined_message(self) -> str:
        brief = (decision.ORCHESTRATOR_HOME / ".claude" / "agents" / "decider.md").read_text()
        section = brief.split("## When NOT to propose options", 1)[1].split("\n## ", 1)[0]
        example = re.search(r"^```\n(.*?)^```$", section, re.MULTILINE | re.DOTALL)
        self.assertIsNotNone(example, "the brief shows no final message for a run with nothing to propose")
        return example.group(1)

    def test_the_decline_the_brief_asks_for_is_one_finished_run_with_no_proposal(self):
        message, runs = self.declined_message(), []

        def agent(args, cwd=None, env=None, timeout=None):
            runs.append(args)
            Path(args[5]).write_text(json.dumps({"result": message}))
            return ok()

        with tempfile.TemporaryDirectory() as tmp, \
                patch("consumer.decision.agent_output_path", return_value=Path(tmp) / "out" / "o.json"), \
                patch("consumer.decision.run_bounded", side_effect=agent), \
                patch("consumer.decision.env_for", return_value={}), \
                patch("consumer.decision.write_dispatch_status"), \
                patch("consumer.decision.owner_input", return_value=OwnerInput([], "")), \
                patch("consumer.waiting.find_record", return_value=(None, None)), \
                patch("consumer.waiting.update_record", return_value=True) as record, \
                patch("consumer.waiting.wait_on") as wait, \
                patch("consumer.capability_gap.file_capability_gap") as gap:
            (Path(tmp) / "out").mkdir()
            comment = decision.propose_decision("o/r", 1, "ctx", "reserved", workdir=Path(tmp))
        self.assertIsNone(comment)
        self.assertEqual(len(runs), 1)
        record.assert_not_called()
        wait.assert_not_called()
        gap.assert_not_called()


class OwnerAnsweredFirstTest(unittest.TestCase):
    OWNER = {"author": {"login": "example-owner"}, "authorAssociation": "OWNER", "body": "go with 7d",
             "createdAt": "2031-10-04T06:14:11Z", "url": "u"}

    def setUp(self):
        p = patch("consumer.waiting.unacted_answer", return_value=None)
        p.start()
        self.addCleanup(p.stop)

    @patch("consumer.decision.run_decider", return_value=PROPOSAL)
    @patch("consumer.transition._write_issue")
    @patch("consumer.decision.run_bounded")
    def test_newer_owner_comment_skips_proposal(self, gh, st, _d):
        with patch("consumer.decision.owner_input", return_value=OwnerInput([self.OWNER], "")), \
                patch("consumer.poll.owner_reply", return_value="re-triaged") as reply:
            out = decision.post_decision_proposal("o/r", 1, "ctx", "reserved", workdir=WORKDIR,
                                                  since="2031-10-04T06:10:00Z")
        gh.assert_not_called()
        st.assert_not_called()
        reply.assert_called_once()
        self.assertEqual(reply.call_args[0][1]["body"], "go with 7d")
        self.assertIn("re-triaged", out)

    @patch("consumer.decision.run_decider", return_value=PROPOSAL)
    @patch("consumer.transition._write_issue", return_value=True)
    @patch("consumer.decision.run_bounded", return_value=ok())
    @patch("consumer.decision.env_for", return_value={})
    def test_older_owner_comment_still_posts(self, _e, gh, st, _d):
        with patch("consumer.decision.owner_input", return_value=OwnerInput([self.OWNER], "")), \
                patch("consumer.poll.owner_reply") as reply:
            out = decision.post_decision_proposal("o/r", 1, "ctx", "reserved", workdir=WORKDIR,
                                                  since="2031-10-04T06:20:00Z")
        reply.assert_not_called()
        gh.assert_called_once()
        self.assertIn("labelled needs-human", out)


class ExtractReservedDecisionTest(unittest.TestCase):
    def test_extracts_and_absent(self):
        self.assertIn("neither direction", triage.extract_reserved_decision(TRIAGE_TEXT))
        self.assertIsNone(triage.extract_reserved_decision("x\n### Ask\nq\nVERDICT: NOT_READY"))


@patch("consumer.triage.route_to_open_pr", new=lambda *a, **k: None)
@patch("consumer.triage.write_dispatch_status")
@patch("consumer.triage.load_enabled_repos", return_value=[])
@patch("consumer.triage.fetch_referenced_specs_section", return_value="")
@patch("consumer.triage.owner_input", return_value=OwnerInput([], ""))
@patch("consumer.triage.cleanup")
@patch("consumer.triage.checkout_pr", return_value=WORKDIR)
class TriageDecisionTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.discard_pr.resolved_discards", return_value=[])  # its read: no resolved decision
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.waiting.unacted_answer", return_value=None)
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.triage.epic_issue_labels", return_value=set())
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.decision.owner_input", return_value=OwnerInput([], ""))
        p.start()
        self.addCleanup(p.stop)

    @patch("consumer.triage.post_issue_comment")
    @patch("consumer.transition._write_issue")
    @patch("consumer.triage.run_triage_check", return_value=("NOT_READY", TRIAGE_TEXT))
    def test_criterion_1_posts_options_and_parks(self, _t, st, bare, *_m):
        with patch("consumer.decision.run_decider", return_value=PROPOSAL), \
             patch("consumer.decision.run_bounded", return_value=ok()) as gh, \
             patch("consumer.decision.env_for", return_value={}), \
             patch("consumer.transition._write_issue", return_value=True) as dst:
            out = triage.check_ready_for_triage("o/r", 5, "t", "b", "main")
        self.assertIn("options proposed", out)
        gh.assert_called_once()
        self.assertIn(decision.DECISION_COMMENT_MARKER, gh.call_args[0][0][-1])
        dst.assert_called_once_with(Item("o/r", 5), decision.STATE_NEEDS_HUMAN)
        bare.assert_not_called()
        st.assert_not_called()

    @patch("consumer.triage.post_issue_comment")
    @patch("consumer.transition._write_issue", return_value=True)
    @patch("consumer.triage.run_triage_check", return_value=("NOT_READY", TRIAGE_TEXT))
    def test_no_verdict_falls_back_to_bare_diagnosis(self, _t, st, bare, *_m):
        with patch("consumer.decision.run_decider", return_value=None), \
             patch("consumer.decision.run_bounded") as gh:
            out = triage.check_ready_for_triage("o/r", 5, "t", "b", "main")
        gh.assert_not_called()
        bare.assert_called_once()
        self.assertNotIn(decision.DECISION_COMMENT_MARKER, bare.call_args[0][2])
        st.assert_called_once()
        self.assertIn("labelled needs-human", out)

    @patch("consumer.triage.post_issue_comment")
    @patch("consumer.transition._write_issue", return_value=True)
    @patch("consumer.triage.run_triage_check",
           return_value=("NOT_READY", "file missing\n### Ask\nWhere is it?\nVERDICT: NOT_READY"))
    def test_other_not_ready_reasons_also_get_a_proposal_attempt(self, _t, st, bare, *_m):
        # Every DECISION carries a proposal: the decider runs even without a "reserved" ask.
        with patch("consumer.decision.run_decider", return_value=None) as dec:
            triage.check_ready_for_triage("o/r", 5, "t", "b", "main")
        dec.assert_called_once()
        bare.assert_called_once()
        st.assert_called_once()


class PlannerDecisionTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.waiting.unacted_answer", return_value=None)
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.decision.owner_input", return_value=OwnerInput([], ""))
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.epic.owner_input", return_value=OwnerInput([], ""))
        p.start()
        self.addCleanup(p.stop)

    def _run(self, proposal):
        with patch("consumer.epic.find_latest_plan_comment", return_value=None), \
             patch("consumer.epic.checkout_pr", return_value=WORKDIR), \
             patch("consumer.epic.cleanup"), \
             patch("consumer.epic.write_dispatch_status"), \
             patch("consumer.epic.install_dependencies", return_value=""), \
             patch("consumer.epic.env_for", return_value={}), \
             patch("consumer.epic.run_planner_check", return_value=("NEEDS_DECISION", "choose A or B")), \
             patch("consumer.epic.post_issue_comment") as bare, \
             patch("consumer.epic.transition", return_value=True) as st, \
             patch("consumer.decision.run_decider", return_value=proposal), \
             patch("consumer.decision.run_bounded", return_value=ok()) as gh, \
             patch("consumer.decision.env_for", return_value={}), \
             patch("consumer.decision.transition", return_value=True) as dst:
            out = epic.dispatch_planner("o/r", 9, "t", "b", "main")
        return out, bare, st, gh, dst

    def test_needs_decision_posts_options_and_parks(self):
        out, bare, st, gh, dst = self._run(PROPOSAL)
        self.assertIn("options proposed", out)
        gh.assert_called_once()
        dst.assert_called_once_with(Item("o/r", 9), decision.STATE_NEEDS_HUMAN)
        bare.assert_not_called()
        st.assert_not_called()

    def test_no_verdict_falls_back_to_existing_comment(self):
        out, bare, st, gh, dst = self._run(None)
        gh.assert_not_called()
        dst.assert_not_called()
        bare.assert_called_once()
        st.assert_called_once()
        self.assertIn("NEEDS_DECISION", out)


if __name__ == "__main__":
    unittest.main()
