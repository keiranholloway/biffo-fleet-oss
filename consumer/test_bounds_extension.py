import pathlib
import unittest
from consumer._testing import no_decider
from consumer.transition import Item
from unittest.mock import MagicMock, patch
from consumer.owner_comments import OwnerInput

from consumer import bounds_extension as be
from verdict import build_tokens, implementer_tokens, planner_tokens, rebase_tokens

ROOT = pathlib.Path(__file__).resolve().parent.parent
MSG = "needs a new label.\n\n### Bounds change\nAdds label x.\nWhy: none fits.\n\n### Other\nz\nVERDICT: BOUNDS_EXTENSION_NEEDED"


class TokensTest(unittest.TestCase):
    def test_every_agent_parses_it(self):
        for mod in (implementer_tokens, build_tokens, rebase_tokens, planner_tokens):
            self.assertEqual(mod.extract(MSG), "BOUNDS_EXTENSION_NEEDED")


class BriefsTest(unittest.TestCase):
    def test_each_brief_carries_the_rule(self):
        for a in ("implementer", "builder", "rebaser", "planner"):
            t = (ROOT / ".claude" / "agents" / f"{a}.md").read_text()
            self.assertIn("BOUNDS_EXTENSION_NEEDED", t, a)
            self.assertIn("### Bounds change", t, a)


class DecisionCommentTest(unittest.TestCase):
    def test_carries_justification(self):
        c = be.format_decision_comment(MSG)
        self.assertIn("DECISION for the owner", c)
        self.assertIn("Adds label x.", c)
        self.assertNotIn("z", c.split("### Bounds change")[1].split("Labelled")[0].replace("fits", ""))

    def test_missing_section_is_flagged(self):
        self.assertIn("no `### Bounds change` section", be.format_decision_comment("VERDICT: BOUNDS_EXTENSION_NEEDED"))


@no_decider
class RoutingTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.closure_gaps.fetch_raw_comments", return_value=[])
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.epic.owner_input", return_value=OwnerInput([], ""))
        p.start()
        self.addCleanup(p.stop)

    def test_implement_routes_to_decision(self):
        from consumer import implement
        with patch.object(implement, "checkout_new_branch", return_value=(MagicMock(), "b")), \
             patch.object(implement, "route_to_open_pr", return_value=None), \
             patch.object(implement, "install_dependencies", return_value=""), \
             patch.object(implement, "owner_input", return_value=OwnerInput([], "")), \
             patch.object(implement, "fetch_referenced_specs_section", return_value=""), \
             patch.object(implement, "fetch_gaps_section", return_value=""), \
             patch.object(implement, "build_implement_brief", return_value="b"), \
             patch.object(implement, "run_implement", return_value=("BOUNDS_EXTENSION_NEEDED", MSG)), \
             patch.object(implement, "post_comment_on_issue") as post, \
             patch("consumer.transition._write_issue", return_value=True) as state, \
             patch.object(implement, "env_for", return_value={}), \
             patch.object(implement, "cleanup"):
            out = implement.implement_issue("o/r", 5, "t", "b", "main")
        self.assertIn("DECISION", out)
        self.assertIn("Adds label x.", post.call_args[0][2])
        state.assert_called_with(Item("o/r", 5), "needs-human")

    def test_build_routes_to_decision(self):
        from consumer import build
        with patch("consumer.poll.fetch_pr", return_value={}), \
             patch.object(build, "checkout_pr_branch", return_value=MagicMock()), \
             patch.object(build, "write_dispatch_status"), \
             patch.object(build, "install_dependencies", return_value=""), \
             patch.object(build, "pr_owner_input_section", return_value=""), \
             patch.object(build, "run_fix", return_value=("BOUNDS_EXTENSION_NEEDED", MSG)), \
             patch.object(build, "post_comment") as post, \
             patch("consumer.transition._write_issue", return_value=True) as hold, \
             patch.object(build, "env_for", return_value={}), \
             patch.object(build, "cleanup"):
            out = build.fix_broken_pr("o/r", 7, "h", "t", findings="f")
        self.assertIn("DECISION", out)
        self.assertIn("Adds label x.", post.call_args[0][2])
        hold.assert_called_with(Item("o/r", 7, "pr"), "needs-human")

    def test_rebase_routes_to_decision(self):
        from consumer import rebase
        with patch.object(rebase, "checkout_and_start_merge", return_value=(MagicMock(), True)), \
             patch.object(rebase, "list_conflicted_files", return_value=["a.py"]), \
             patch.object(rebase, "run_rebase", return_value=("BOUNDS_EXTENSION_NEEDED", MSG)), \
             patch.object(rebase, "install_dependencies", return_value=""), \
             patch.object(rebase, "post_comment") as post, \
             patch("consumer.transition._write_issue", return_value=True) as hold, \
             patch.object(rebase, "env_for", return_value={}), \
             patch.object(rebase, "cleanup"):
            out = rebase.resolve_conflict("o/r", 9, "h", "main", "t")
        self.assertIn("DECISION", out)
        self.assertIn("Adds label x.", post.call_args[0][2])
        hold.assert_called_with(Item("o/r", 9, "pr"), "needs-human")

    def test_planner_routes_to_decision(self):
        from consumer import epic
        with patch.object(epic, "find_latest_plan_comment", return_value=None), \
             patch.object(epic, "checkout_pr", return_value=MagicMock()), \
             patch.object(epic, "write_dispatch_status"), \
             patch.object(epic, "install_dependencies", return_value=""), \
             patch.object(epic, "open_referenced_issues", return_value=""), \
             patch.object(epic, "build_planner_brief", return_value="b"), \
             patch.object(epic, "run_planner_check", return_value=("BOUNDS_EXTENSION_NEEDED", MSG)), \
             patch.object(epic, "post_issue_comment", return_value=True) as post, \
             patch("consumer.transition._write_issue", return_value=True) as state, \
             patch.object(epic, "env_for", return_value={}), \
             patch.object(epic, "cleanup"):
            out = epic.dispatch_planner("o/r", 3, "t", "b", "main", target_repos=["o/r"])
        self.assertIn("DECISION", out)
        self.assertIn("Adds label x.", post.call_args[0][2])
        state.assert_called_with(Item("o/r", 3), "needs-human")


if __name__ == "__main__":
    unittest.main()
