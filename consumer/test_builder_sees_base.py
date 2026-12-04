"""The builder fixes the code CI judged: a PR branch behind its base is updated from it before the builder's checkout.

A PR's CI (on GitHub's merge of the PR with its base) failed with two alembic heads,
because the base had gained a migration on the same parent. The builder's checkout was the PR branch alone, 6 commits
behind: its fix (revise the base's migration) failed the repo's pre-push gate there ("Can't locate revision"), and its
retry reverted it. Two attempts pushed a fix and its revert, a net change of nothing.

decide() still sends a red PR to the builder rather than updating it (in a busy repo a red PR is
always behind again by the time its CI ends, so updating first never reaches the builder).
"""
import unittest
from pathlib import Path
from unittest.mock import patch

from consumer import build

R, N = "o/r", 269


class BuilderSeesBaseTest(unittest.TestCase):
    def run_fix(self, behind, updated=True):
        calls = []
        with patch("consumer.decide.behind_base", return_value=behind), \
                patch("consumer.decide.current_head_sha", return_value="old"), \
                patch("consumer.decide.update_branch", side_effect=lambda r, n: calls.append("update") or updated), \
                patch("consumer.decide.head_after_update", return_value="new") as moved, \
                patch("consumer.build.checkout_pr_branch",
                      side_effect=lambda r, ref: calls.append("checkout") or Path("/w")), \
                patch("consumer.build.write_dispatch_status"), \
                patch("consumer.build.install_dependencies", return_value=""), \
                patch("consumer.build.env_for", return_value={}), \
                patch("consumer.build.pr_owner_input_section", return_value=""), \
                patch("consumer.build.run_fix", return_value=("FIXED", "t")), \
                patch("consumer.build.commit_and_push", return_value=(True, "pushed")), \
                patch("consumer.build.apply_route"), patch("consumer.build.cleanup"):
            out = build.fix_broken_pr(R, N, "fleet/issue-267", "t", "RLS failed: multiple heads")
        return calls, out, moved

    def test_a_branch_behind_its_base_is_updated_before_the_checkout(self):
        calls, out, moved = self.run_fix(behind=True)
        self.assertEqual(calls, ["update", "checkout"])
        moved.assert_called_once_with(R, N, "old", tries=build.UPDATE_TRIES)
        self.assertIn("FIXED", out)

    def test_an_up_to_date_branch_is_not_updated(self):
        calls, out, _ = self.run_fix(behind=False)
        self.assertEqual(calls, ["checkout"])
        self.assertIn("FIXED", out)

    def test_an_update_that_fails_still_runs_the_builder(self):
        # e.g. a conflict with the base: the rebaser's case, which the PR's next check reaches
        calls, out, moved = self.run_fix(behind=True, updated=False)
        self.assertEqual(calls, ["update", "checkout"])
        moved.assert_not_called()
        self.assertIn("FIXED", out)

    def test_an_unreadable_base_still_runs_the_builder(self):
        with patch("consumer.decide.behind_base", side_effect=RuntimeError("rate limit")):
            build.update_from_base(R, N)  # never raises


if __name__ == "__main__":
    unittest.main()
