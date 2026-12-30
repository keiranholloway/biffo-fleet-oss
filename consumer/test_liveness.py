"""ADR-0020 path 8: the liveness alarm."""
import os
import tempfile
import time
import unittest
from unittest.mock import patch

from consumer import lease, liveness, poll

NOW = time.time()


def iso(seconds_ago):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - seconds_ago))


class FleetIssues:
    """The biffo-fleet repo's open issues as capability_gap and liveness see them."""

    def __init__(self):
        self.issues, self.edits = [], []

    def list_open(self, repo=None):
        return [dict(i) for i in self.issues]

    def file(self, title, body, **kw):
        self.last_kw = kw
        found = next((i for i in self.issues if i["title"] == title), None)
        if found:
            return found["number"]
        self.issues.append({"number": 99, "title": title, "body": body})
        return 99

    def edit(self, repo, number, args):
        self.edits.append((number, args))
        if args[0] == "edit":
            self.issues[0]["body"] = args[2]
        if args[0] == "close":
            self.issues = [i for i in self.issues if i["number"] != number]
        return True


class LivenessTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        p = patch.dict(os.environ, {"FLEET_STATE_DIR": d.name})
        p.start()
        self.addCleanup(p.stop)
        self.fleet = FleetIssues()
        self.stuck = True
        for p in (
            patch("consumer.liveness.in_progress_count", return_value=0),
            patch("consumer.liveness._list", side_effect=self._list),
            patch("consumer.liveness._list_prs", return_value=[]),  # its read (gh, which fails here) is not the subject
            patch("consumer.liveness._list_items", return_value=[]),
            patch("consumer.capability_gap.list_open_issues", side_effect=self.fleet.list_open),
            patch("consumer.capability_gap.file_capability_gap", side_effect=self.fleet.file),
            patch("consumer.liveness._edit", side_effect=self.fleet.edit),
        ):
            p.start()
            self.addCleanup(p.stop)

    def _list(self, repo, label):
        if not self.stuck:
            return []
        waiting_body = ('<!-- fleet-record {"conditions": ["check(tag_exists, o/r, v1)"], "reason": "r"} -->')
        if label == "ready":
            return [{"number": 1, "title": "t", "updatedAt": iso(45 * 60), "comments": []},
                    {"number": 4, "title": "fresh", "updatedAt": iso(60), "comments": []}]
        return [{"number": 3, "title": "w", "updatedAt": iso(25 * 3600), "comments": [{"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": waiting_body}]},
                {"number": 6, "title": "item-wait", "updatedAt": iso(48 * 3600),
                 "comments": [{"author": {"login": "biffo-fleet[bot]", "type": "Bot"},
                               "body": '<!-- fleet-record {"conditions": ["item(o/r#9)"], "reason": "r"} -->'}]}]

    def test_one_issue_lists_them_all_and_a_clean_scan_closes_it(self):
        with lease.hold(lease.issue_lease("o/r", 2)) as held:
            self.assertTrue(held)
            outcome = liveness.scan(["o/r"], now=NOW + 4 * 3600)
        self.assertIn("stuck, reported in #99", outcome)
        body = self.fleet.issues[0]["body"]
        self.assertEqual(self.fleet.issues[0]["title"], "Fleet liveness")
        self.assertEqual(len([i for i in self.fleet.issues]), 1)
        # at NOW + 4h the ready/waiting rows are older still, and the claim is held > 3h
        self.assertIn("o/r#1 -- `ready` and unclaimed", body)
        self.assertIn("o/r#2 -- claim (lease) held", body)
        self.assertNotIn("o/r#3", body)  # a wait on a check is now ended by the check pass (UNKNOWN for 2h), not reported
        self.assertNotIn("o/r#6", body)  # an item condition is not an event or a check
        self.assertFalse(self.fleet.last_kw.get("comment_existing"))

        self.stuck = False
        self.assertIn("closed #99", liveness.scan(["o/r"], now=NOW))
        self.assertEqual(self.fleet.issues, [])
        self.assertEqual(liveness.scan(["o/r"], now=NOW), "nothing stuck")

    def test_a_second_scan_edits_in_place(self):
        liveness.scan(["o/r"], now=NOW)
        liveness.scan(["o/r"], now=NOW)
        self.assertEqual(len(self.fleet.issues), 1)
        self.assertEqual([e[1][0] for e in self.fleet.edits], ["edit"])

    def test_below_thresholds_nothing_is_reported(self):
        self.assertEqual(liveness.find_stuck(["o/r"], now=NOW - 3 * 3600), [])

    def test_ready_is_not_stuck_when_the_repo_is_at_its_cap(self):
        with patch("consumer.liveness.in_progress_count", return_value=99):
            lines = liveness.find_stuck(["o/r"], now=NOW)
        self.assertFalse([l for l in lines if "unclaimed" in l])

    def test_the_report_is_never_dispatched(self):
        self.assertTrue(liveness.is_liveness_issue("example-owner/biffo-fleet", "Fleet liveness"))
        with patch("consumer.poll.claim_ready_issue") as claim, patch("consumer.poll.implement_issue") as impl:
            out = poll.dispatch_issue("example-owner/biffo-fleet", 99, "Fleet liveness", "x", "main")
        self.assertTrue(out.startswith("SKIPPED"))
        claim.assert_not_called()
        impl.assert_not_called()

    def test_constants(self):
        self.assertEqual(liveness.CHECK_PASS_INTERVAL_SECONDS, 900)


def _rec(*conds):
    import json
    return {"author": {"login": "biffo-fleet[bot]", "type": "Bot"},
            "body": "<!-- fleet-record " + json.dumps({"conditions": list(conds), "reason": "r"}) + " -->"}


class WaitAndParkTest(unittest.TestCase):
    def _run(self, waiting_rows, nh_rows, info):
        def items(repo, label):
            return waiting_rows if label == "waiting" else nh_rows
        with patch("consumer.liveness._list_items", side_effect=items), \
                patch("consumer.liveness._target_info", return_value=info):
            return liveness.stuck_waits_and_parks("o/r")

    def test_wait_on_a_bare_needs_human_pr_is_reported(self):
        info = {"state": "open", "labels": ["needs-human"], "is_pr": True, "merged": False,
                "comments": [{"user": {"login": "biffo-fleet[bot]"}, "body": "Parked: PR_CLOSED"}]}
        lines = self._run([{"number": 5, "comments": [_rec("item(o/t#7)")]}], [], info)
        self.assertEqual(len(lines), 1)
        self.assertIn("o/r#5", lines[0])

    def test_wait_on_a_closed_unmerged_pr_is_reported(self):
        info = {"state": "closed", "labels": [], "is_pr": True, "merged": False, "comments": []}
        self.assertEqual(len(self._run([{"number": 5, "comments": [_rec("item(o/t#7)")]}], [], info)), 1)

    def test_wait_with_a_live_target_is_not_reported(self):
        info = {"state": "open", "labels": ["waiting"], "is_pr": False, "merged": False, "comments": []}
        self.assertEqual(self._run([{"number": 5, "comments": [_rec("item(o/t#7)")]}], [], info), [])

    def test_wait_with_a_check_is_not_reported(self):
        info = {"state": "open", "labels": ["needs-human"], "is_pr": True, "merged": False, "comments": []}
        rows = [{"number": 5, "comments": [_rec("item(o/t#7)", "check(tag_exists, o/r, v1)")]}]
        self.assertEqual(self._run(rows, [], info), [])

    def test_decision_with_options_is_not_reported_and_bare_is(self):
        decision = {"number": 8, "comments": [{"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": "Reserved-decision options proposed -- labelled needs-human"}]}
        bare = {"number": 9, "comments": [{"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": "Parked."}]}
        lines = self._run([], [decision, bare], None)
        self.assertEqual(len(lines), 1)
        self.assertIn("o/r#9", lines[0])


class LeaseProbeTest(unittest.TestCase):
    def test_held_since(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {"FLEET_STATE_DIR": d}):
            self.assertIsNone(lease.held_since("x"))
            with lease.hold("x"):
                since = lease.held_since("x")
                self.assertAlmostEqual(since, time.time(), delta=5)
                with lease.hold("x") as second:  # a refused contender does not move the time
                    self.assertFalse(second)
                self.assertEqual(lease.held_since("x"), since)
            self.assertIsNone(lease.held_since("x"))


if __name__ == "__main__":
    unittest.main()
