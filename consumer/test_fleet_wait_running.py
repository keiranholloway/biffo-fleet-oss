"""A wait on a fleet-repo issue is met only once the running poller has the commits that deliver it."""
import unittest
from unittest.mock import patch

from consumer import precondition, self_deploy, waiting
from consumer.test_waiting import FakeGitHub
from consumer.transition import CLOSED, Item, transition

FLEET = self_deploy.FLEET_REPO
GAP = (FLEET, 5)
SHA = "a" * 40


def post_merge_issue():
    return {"labels": ["waiting"], "targets": [(FLEET, 7)], "reason": waiting.POST_MERGE_REASON}


class Base(unittest.TestCase):
    def setUp(self):
        waiting._unreadable_targets.clear()
        self.addCleanup(waiting._unreadable_targets.clear)
        self.running = set()
        self.prs = [(SHA, "main")]
        self.closing = ""

    def github(self, issues):
        gh = FakeGitHub(issues)
        gh.__enter__()
        self.addCleanup(patch.stopall)
        for p in (
            patch.object(self_deploy, "running_includes", side_effect=lambda s: s in self.running),
            patch.object(self_deploy, "_deploy_branch", return_value="main"),
            patch("consumer.waiting._referencing_prs", side_effect=lambda r, n: self.prs),
            patch("consumer.waiting._merged_referencing_pr_commits",
                  side_effect=lambda r, n: [s for s, _ in self.prs or []]),
            patch("consumer.waiting._closing_commit", side_effect=lambda r, n: self.closing),
            patch("consumer.waiting.load_enabled_repos", return_value=["o/r", FLEET]),
        ):
            p.start()
        return gh


class OpenPostMergeIssueTest(Base):
    def test_not_met_until_the_poller_runs_every_merge(self):
        self.github({GAP: post_merge_issue()})
        self.prs = [(SHA, "main"), ("b" * 40, "main")]
        self.assertFalse(waiting.is_met(GAP, "o/r"))
        self.running = {SHA}
        self.assertFalse(waiting.is_met(GAP, "o/r"))
        self.running = {SHA, "b" * 40}
        self.assertTrue(waiting.is_met(GAP, "o/r"))

    def test_other_repos_do_not_consult_the_running_poller(self):
        self.github({("o/r", 5): post_merge_issue()})
        self.assertTrue(waiting.is_met(("o/r", 5), "o/r"))


class ClosedIssueTest(Base):
    def test_closing_the_issue_does_not_release_the_waiter_before_the_restart(self):
        gh = self.github({GAP: {}, ("o/r", 1): {"labels": ["waiting"], "targets": [GAP]}})
        with patch("consumer.transition._close_issue", return_value=True), \
                patch("consumer.pool.submit_background", side_effect=lambda f, *a, **k: f(*a, **k)):
            gh.issues[GAP]["state"] = "closed"
            self.assertTrue(transition(Item(FLEET, 5), CLOSED))
            self.assertEqual(gh.transitions, [])
            self.running = {SHA}  # the restarted poller's startup re-check
            waiting.recheck(Item("o/r", 1))
        self.assertEqual(gh.transitions, [("o/r", 1, "ready")])

    def test_closed_with_no_delivering_commit_is_met(self):
        self.github({GAP: {"state": "closed"}})
        self.prs = []
        self.assertTrue(waiting.is_met(GAP, "o/r"))

    def test_closing_commit_counts_when_the_search_lags(self):
        self.github({GAP: {"state": "closed"}})
        self.prs, self.closing = [], SHA
        self.assertFalse(waiting.is_met(GAP, "o/r"))
        self.running = {SHA}
        self.assertTrue(waiting.is_met(GAP, "o/r"))

    def test_a_pr_merged_into_another_branch_does_not_hold_the_wait(self):
        self.github({GAP: {"state": "closed"}})
        self.prs, self.running = [(SHA, "main"), ("c" * 40, "stacked")], {SHA}
        self.assertTrue(waiting.is_met(GAP, "o/r"))

    def test_unreadable_delivery_is_not_met_and_is_retried(self):
        self.github({GAP: {"state": "closed"}})
        for prs, closing in ((None, ""), ([], None)):
            self.prs, self.closing = prs, closing
            self.assertFalse(waiting.is_met(GAP, "o/r"))
            self.assertIn(GAP, waiting._unreadable_targets)


class BlockerTest(Base):
    def test_a_failure_blocked_by_a_closed_fleet_issue_waits_for_the_restart(self):
        gh = self.github({GAP: {"state": "closed"}, ("o/r", 1): {"labels": ["in-progress"]}})
        out = precondition.resolve(Item("o/r", 1), "implementer", "COULD_NOT_COMPLETE",
                                   detail=f"### Blocked by\nCondition: item({FLEET}#5)")
        self.assertEqual(out, f"waiting on {FLEET}#5")
        self.assertEqual(gh.transitions, [("o/r", 1, "waiting")])
        self.assertEqual(gh.issues[("o/r", 1)]["targets"], [GAP])


class ReadTest(unittest.TestCase):
    def test_referencing_prs_keeps_only_references_and_reports_unreadable(self):
        rows = [{"title": "x", "body": "Refs #5", "mergeCommit": {"oid": SHA}, "baseRefName": "main"},
                {"title": "x", "body": "mentions #5", "mergeCommit": {"oid": "b" * 40}, "baseRefName": "main"}]
        with patch("consumer.waiting._gh_json", return_value=rows):
            self.assertEqual(waiting._referencing_prs(FLEET, 5), [(SHA, "main")])
        with patch("consumer.waiting._gh_json", return_value=None):
            self.assertIsNone(waiting._referencing_prs(FLEET, 5))
            self.assertIsNone(waiting._closing_commit(FLEET, 5))

    def test_closing_commit_ignores_a_commit_of_another_repo(self):
        def event(repo, sha):
            return {"event": "closed", "commit_id": sha, "commit_url": f"https://api.github.com/repos/{repo}/commits/{sha}"}

        with patch("consumer.waiting._gh_json", return_value=[event(FLEET, SHA), event("o/other", "b" * 40)]):
            self.assertEqual(waiting._closing_commit(FLEET, 5), SHA)


if __name__ == "__main__":
    unittest.main()
