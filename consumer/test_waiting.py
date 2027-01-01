"""ADR-0020 path 3: the WAITING record, wait_on(), re-checks and the one-shot migration."""
import json
import unittest
from unittest.mock import MagicMock, patch

from consumer import run_item
from consumer import poll, retry, waiting
from consumer.reads import COULD_NOT_READ
from consumer._testing import row_comments
from consumer.test_poll import SECRET, attrs, sign
from consumer.transition import CLOSED, Item, transition

REPO = "o/r"
ENABLED = ["o/r", "o/other"]


def cp(rc=0, out="", err=""):
    return MagicMock(returncode=rc, stdout=out, stderr=err)


class FakeGitHub:
    """In-memory issues: {(repo, n): {'state', 'labels', 'is_pr', 'record'}}."""

    def __init__(self, issues):
        self.issues = {k: {"state": "open", "labels": [], "is_pr": False, "targets": [], **v} for k, v in issues.items()}
        self.transitions = []
        self.comments = []

    def read_target(self, t):
        i = self.issues.get(t)
        return waiting.NOT_FOUND if i is None else {"state": i["state"], "labels": i["labels"], "is_pr": i["is_pr"]}

    def find_record(self, item):
        i = self.issues.get((item.repo, item.number))
        return (1, {"targets": list(i["targets"]), "reason": i.get("reason", "")}) if i and i["targets"] else (None, None)

    def write_record(self, item, cid, targets, reason, **extras):
        self.issues[(item.repo, item.number)]["targets"] = list(targets)
        self.issues[(item.repo, item.number)]["reason"] = reason
        return True

    def transition(self, item, state, *a, **k):
        self.transitions.append((item.repo, item.number, state))
        i = self.issues.get((item.repo, item.number))
        if i is not None:
            i["labels"] = [state]
        return True

    def fail(self, item, agent, outcome, cause, detail="", **kw):
        self.transition(item, "needs-human")
        self.comments.append(["gh", "issue", "comment", str(item.number), "--repo", item.repo, "--body", detail])
        return True

    def current_labels(self, repo, number):
        return set(self.issues[(repo, number)]["labels"])

    def current_view(self, repo, number):
        i = self.issues[(repo, number)]
        return i["state"] == "closed", set(i["labels"])

    def open_waiting(self, repo):
        return [(n, list(i["targets"])) for (r, n), i in self.issues.items()
                if r == repo and i["state"] == "open" and "waiting" in i["labels"]]

    def patches(self):
        return [
            patch("consumer.waiting.load_enabled_repos", return_value=ENABLED),
            patch("consumer.waiting.read_target", side_effect=self.read_target),
            patch("consumer.waiting.find_record", side_effect=self.find_record),
            patch("consumer.waiting._write_record", side_effect=self.write_record),
            patch("consumer.waiting.transition", side_effect=self.transition),
            patch("consumer.transition.transition", side_effect=self.transition),
            patch("consumer.escalate.fail", side_effect=self.fail),  # a refused wait is needs-human (escalate.fail)
            patch("consumer.escalate._default_branch", return_value=None),  # no decider: the diagnosis comment
            patch("consumer.escalate.post_issue_comment", side_effect=lambda r, n, b: self.comments.append(
                ["gh", "issue", "comment", str(n), "--repo", r, "--body", b]) or True),
            patch("consumer.waiting._ensure_waiting_label"),
            patch("consumer.waiting._run", side_effect=lambda args, env=None: self.comments.append(args) or cp()),
            patch("consumer.waiting.env_for", return_value={}),
            patch("consumer.waiting._open_waiting", side_effect=self.open_waiting),
            patch("consumer.waiting.current_issue_view", side_effect=self.current_view),
            patch("consumer.waiting._merged_referencing_pr_commits", return_value=["sha"]),
        ]

    def __enter__(self):
        for p in self.patches():
            p.start()
        return self

    def __exit__(self, *exc):
        patch.stopall()


class RecordTest(unittest.TestCase):
    def test_round_trip_and_marker(self):
        body = waiting.format_record([("o/r", 5), ("o/other", 6)], "because")
        self.assertTrue(body.startswith("<!-- fleet-record "))
        self.assertIn("- o/r#5", body)
        self.assertEqual(waiting.parse_record(body), {"targets": [("o/r", 5), ("o/other", 6)], "reason": "because"})

    def test_no_marker_is_not_a_record(self):
        self.assertIsNone(waiting.parse_record("plain comment"))


class UnreadableRecordTest(unittest.TestCase):
    def test_ansi_detail_round_trips_stripped(self):
        body = waiting.format_record([], "", failure={"agent": "implementer", "outcome": "X",
                                                        "detail": "\x1b[32mOK\x1b[0m and \\^[[32mmore\\^[[0m\x07"})
        rec = waiting.parse_record(body)
        self.assertEqual(rec["failure"]["detail"], "OK and more")

    def test_a_pre_fix_record_with_caret_escapes_is_recovered(self):
        src = ('{"conditions": ["item(o/r#2)"], "reason": "r", "attempts": [{"agent": "implementer", "n": 2}], '
               '"failure": {"agent": "implementer", "outcome": "RETRIES_EXHAUSTED", '
               '"detail": "\\^[[32mOK\\^[[0m   ruff-check"}}')
        self.assertRaises(json.JSONDecodeError, json.loads, src)
        rec = waiting.parse_record(f"<!-- fleet-record {src} -->")
        self.assertEqual(rec["targets"], [("o/r", 2)])
        self.assertEqual(rec["attempts"], [{"agent": "implementer", "n": 2}])
        self.assertEqual(rec["failure"]["detail"], "OK   ruff-check")
        self.assertNotIn("\\^", waiting.format_record(rec["targets"], rec["reason"], failure=rec["failure"]))

    def test_an_unparseable_newest_record_is_unknown_and_never_replaced(self):
        bad = '<!-- fleet-record {"conditions": [], "reason": "\\^[bad"} -->'
        lines = "\n".join(json.dumps({"id": i, "body": b, "user": {"login": "biffo-fleet[bot]"}}) for i, b in
                          ((5, waiting.format_record([], "old")), (7, bad)))
        calls = []

        def gh(repo, args):
            calls.append(args)
            return cp(0, lines)

        item = Item(REPO, 9)
        with patch("consumer.waiting._gh", side_effect=gh):
            cid, rec = waiting.find_record(item)
            self.assertEqual(cid, 7)
            self.assertIs(rec, waiting.RECORD_UNKNOWN)
            self.assertFalse(waiting.update_record(item, rerouted=True))
            waiting.clear_waits(item)  # writes nothing
            self.assertFalse(waiting._write_record(item, 7, [], ""))
        self.assertTrue(all(a[0] == "api" and "-X" not in a and "-f" not in a for a in calls))
        self.assertIs(waiting.record_from_comments([{"body": bad, "user": {"login": "biffo-fleet[bot]"}}]), waiting.RECORD_UNKNOWN)


class WaitOnTest(unittest.TestCase):
    def test_open_target_waits(self):
        with FakeGitHub({("o/r", 1): {"labels": ["ready"]}, ("o/r", 2): {}}) as gh:
            self.assertTrue(waiting.wait_on(Item(REPO, 1), [2], "why"))
        self.assertEqual(gh.transitions, [("o/r", 1, "waiting")])
        self.assertEqual(gh.issues[("o/r", 1)]["targets"], [("o/r", 2)])

    def test_all_met_goes_to_ready(self):
        with FakeGitHub({("o/r", 1): {}, ("o/r", 2): {"state": "closed"}}) as gh:
            self.assertTrue(waiting.wait_on(Item(REPO, 1), ["#2"], "why"))
        self.assertEqual(gh.transitions, [("o/r", 1, "ready")])

    def test_an_already_merged_pr_runs_the_post_merge_step_never_ready(self):
        # The issue's PR merged before its wait was recorded: `ready` would send finished work back to the implementer.
        with FakeGitHub({("o/r", 1): {"labels": ["fleet-in-progress"]}, ("o/r", 2): {"state": "closed", "is_pr": True}}) as gh, \
                patch("consumer.pool.submit_background") as bg:
            self.assertTrue(waiting.wait_for_merge(Item(REPO, 1), 2))
        self.assertEqual(gh.transitions, [("o/r", 1, "waiting")])
        self.assertEqual(gh.issues[("o/r", 1)]["targets"], [("o/r", 2)])  # the wait stays for _post_merge() to read
        bg.assert_called_once_with(waiting._recheck_one, Item(REPO, 1), "its already-met wait")

    def _refused(self, issues, target, problem, **patches):
        """A refused wait is the fleet's fault: the item waits on the fault gap (retry.fault()), never `needs-human`,
        and nothing is posted to the owner."""
        with FakeGitHub(issues) as gh, patch("consumer.retry.fault", return_value=True) as fault:
            self.assertFalse(waiting.wait_on(Item(REPO, 1), [target], "why"))
        self.assertEqual((gh.transitions, gh.comments), ([], []))
        fault.assert_called_once()
        self.assertIn(problem, fault.call_args.args[1])
        return gh

    def test_missing_target_is_refused(self):
        self._refused({("o/r", 1): {}}, 99, "does not exist")

    def test_refused_wait_with_pending_owner_answer_is_not_needs_human_either(self):
        with patch("consumer.waiting.unacted_answer", return_value={"at": "2031-10-06T13:52:56Z"}):
            self._refused({("o/r", 1): {"labels": ["waiting"]}}, 99, "does not exist")

    def test_cycle_is_refused(self):
        gh = self._refused({("o/r", 1): {}, ("o/r", 2): {"targets": [("o/r", 1)], "labels": ["waiting"]}}, 2, "cycle")
        self.assertEqual(gh.issues[("o/r", 1)]["targets"], [])

    def test_cycle_through_a_closer_wait_drops_that_edge_and_records_the_wait(self):
        # the owner ruled twice "wait on" an item, but that item's closer had
        # recorded an edge back to the waiter ("a push completes in time", its own done-when), so every wait was refused as a
        # cycle and parked. The closer's edge is an observation, not a prerequisite: it is dropped, the closer re-runs.
        issues = {("o/fleet", 448): {"labels": ["needs-human"]},
                  ("o/t", 2423): {"labels": ["waiting"], "targets": [("o/fleet", 448)],
                                  "reason": waiting.CLOSER_PENDING_REASON}}
        with FakeGitHub(issues) as gh, patch("consumer.waiting.load_enabled_repos", return_value=["o/fleet", "o/t"]), \
                patch("consumer.pool.submit_background") as bg:
            self.assertTrue(waiting.wait_on(Item("o/fleet", 448), ["o/t#2423"], "named by triage"))
        self.assertEqual(gh.issues[("o/fleet", 448)]["targets"], [("o/t", 2423)])
        self.assertEqual(gh.issues[("o/t", 2423)]["targets"], [])
        self.assertEqual(gh.transitions, [("o/fleet", 448, "waiting")])
        bg.assert_called_once_with(waiting._recheck_one, Item("o/t", 2423), "o/fleet#448")

    def test_a_refusal_goes_to_the_callers_handler_when_given_one(self):
        problems = []
        with FakeGitHub({("o/r", 1): {}}) as gh:
            self.assertFalse(waiting.wait_on(Item(REPO, 1), [99], "why", on_refusal=problems.append))
        self.assertEqual(gh.transitions, [])
        self.assertIn("does not exist", problems[0])

    def test_reaches_follows_recorded_waits(self):
        issues = {("o/r", 1): {"labels": ["waiting"], "targets": [("o/r", 2)]},
                  ("o/r", 2): {"labels": ["waiting"], "targets": [("o/r", 3)]}, ("o/r", 3): {}}
        with FakeGitHub(issues):
            self.assertTrue(waiting.reaches(("o/r", 1), ("o/r", 3)))
            self.assertFalse(waiting.reaches(("o/r", 3), ("o/r", 1)))

    def _chain(self, length):
        """Items 10, 11, ... each waiting on the next; `length` waits end to end below item 1's target."""
        issues = {("o/r", 1): {}}
        for k in range(length):
            issues[("o/r", 10 + k)] = {"targets": [("o/r", 11 + k)] if k < length - 1 else [], "labels": ["waiting"]}
        return issues

    def test_a_six_link_chain_with_no_cycle_is_recorded_and_the_item_waits(self):
        with FakeGitHub(self._chain(6)) as gh:
            self.assertTrue(waiting.wait_on(Item(REPO, 1), [10], "why"))
        self.assertEqual(gh.transitions, [("o/r", 1, "waiting")])
        self.assertEqual(gh.comments, [])

    def test_a_wait_that_closes_a_cycle_is_still_refused(self):
        issues = self._chain(6)
        issues[("o/r", 15)]["targets"] = [("o/r", 1)]  # the last link waits back on the item
        self._refused(issues, 10, "cycle")

    def test_a_closer_pending_wait_on_a_long_chain_is_recorded(self):
        with FakeGitHub(self._chain(12)) as gh:
            self.assertTrue(waiting.wait_on(Item(REPO, 1), [10], waiting.CLOSER_PENDING_REASON))
        self.assertEqual(gh.transitions, [("o/r", 1, "waiting")])

    def test_no_chain_limit_is_read_from_the_bounds_manifest(self):
        self.assertFalse(hasattr(waiting, "max_chain"))


class DepthRefusalRetryTest(unittest.TestCase):
    def test_a_needs_human_item_refused_for_depth_gets_its_wait_recorded(self):
        stuck = {"number": 5, "comments": [{"author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "body": waiting.format_record(
            [], "why", failure={"agent": "waiting", "outcome": "REFUSED", "at": "x", "detail": "",
                                "cause": "the wait could not be recorded: the dependency chain through "
                                         "o/r#9 would exceed max_" + "dependency_chain (3)"})}]}
        other = {"number": 6, "comments": []}
        with row_comments([stuck, other]), patch("consumer.waiting.load_enabled_repos", return_value=["o/r"]), \
                patch("consumer.waiting._gh_json", return_value=[stuck, other]), \
                patch("consumer.waiting.update_record") as upd, \
                patch("consumer.waiting.wait_on", return_value=True) as wait:
            out = waiting.retry_depth_refusals()
        wait.assert_called_once_with(Item("o/r", 5), ["o/r#9"], "why")
        upd.assert_called_once_with(Item("o/r", 5), failure=None)
        self.assertEqual(out, ["o/r#5: waiting on o/r#9"])


class ConditionTest(unittest.TestCase):
    def test_closed_target_is_met(self):
        with FakeGitHub({("o/r", 2): {"state": "closed"}}):
            self.assertTrue(waiting.is_met(("o/r", 2)))

    def test_an_issue_waiting_for_its_post_merge_step_with_its_pr_merged_is_met(self):
        with FakeGitHub({("o/r", 2): {"labels": ["waiting"], "targets": [("o/r", 7)],
                                      "reason": waiting.POST_MERGE_REASON}}):
            self.assertTrue(waiting.is_met(("o/r", 2)))

    def test_an_issue_waiting_on_anything_else_is_not_met(self):
        with FakeGitHub({("o/r", 2): {"labels": ["waiting"], "targets": [("o/r", 7)],
                                      "reason": waiting.CLOSER_PENDING_REASON}}):
            self.assertFalse(waiting.is_met(("o/r", 2)))

    def test_open_target_is_not_met(self):
        with FakeGitHub({("o/r", 2): {"labels": ["ready"]}}):
            self.assertFalse(waiting.is_met(("o/r", 2)))

    def test_waiting_for_the_post_merge_step_without_a_merged_pr_is_not_met(self):
        with FakeGitHub({("o/r", 2): {"labels": ["waiting"], "targets": [("o/r", 7)],
                                      "reason": waiting.POST_MERGE_REASON}}), \
                patch("consumer.waiting._merged_referencing_pr_commits", return_value=[]):
            self.assertFalse(waiting.is_met(("o/r", 2)))


class RecheckTest(unittest.TestCase):
    def _issues(self):
        return {("o/r", 1): {"labels": ["waiting"], "targets": [("o/r", 2)]},
                ("o/r", 2): {"labels": ["ready"]},
                ("o/r", 3): {"labels": ["waiting"], "targets": [("o/r", 9)]},
                ("o/r", 9): {"labels": ["ready"]}}

    def test_transition_closed_releases_the_waiter(self):
        with FakeGitHub(self._issues()) as gh, patch("consumer.transition._close_issue", return_value=True):
            gh.issues[("o/r", 2)]["state"] = "closed"
            self.assertTrue(transition(Item(REPO, 2), CLOSED))
        self.assertEqual(gh.transitions, [("o/r", 1, "ready")])

    def test_issues_closed_webhook_releases_the_waiter(self):
        payload = {"action": "closed", "repository": {"full_name": REPO, "default_branch": "main"},
                   "issue": {"number": 2, "title": "t", "labels": [], "state": "closed"},
                   "sender": {"login": "example-owner", "type": "User"}}
        body = json.dumps(payload)
        with FakeGitHub(self._issues()) as gh, patch("consumer.poll.load_enabled_repos", return_value=ENABLED):
            gh.issues[("o/r", 2)]["state"] = "closed"
            poll.route_message(SECRET, body, attrs("issues", sign(body)))
        self.assertEqual(gh.transitions, [("o/r", 1, "ready")])

    def test_closing_the_target_of_a_closed_waiter_clears_it_and_does_not_release(self):
        with FakeGitHub(self._issues()) as gh, patch("consumer.transition._close_issue", return_value=True):
            gh.issues[("o/r", 1)]["state"] = "closed"
            gh.issues[("o/r", 2)]["state"] = "closed"
            # a listing that lags the close still names the closed waiter
            patch("consumer.waiting._open_waiting", side_effect=lambda repo: [(1, [("o/r", 2)])] if repo == "o/r" else []).start()
            self.assertTrue(transition(Item(REPO, 2), CLOSED))
        self.assertEqual(gh.transitions, [("o/r", 1, None)])
        self.assertNotIn(("o/r", 1, "ready"), gh.transitions)

    def test_unrelated_target_change_leaves_other_waiters(self):
        with FakeGitHub(self._issues()) as gh:
            gh.issues[("o/r", 2)]["state"] = "closed"
            waiting.recheck_waiters(REPO, 2)
        self.assertNotIn(("o/r", 3, "ready"), gh.transitions)

    def test_still_open_condition_keeps_waiting(self):
        issues = self._issues()
        issues[("o/r", 1)]["targets"] = [("o/r", 2), ("o/r", 9)]
        with FakeGitHub(issues) as gh:
            gh.issues[("o/r", 2)]["state"] = "closed"
            waiting.recheck_waiters(REPO, 2)
        self.assertEqual(gh.transitions, [])

    def test_startup_recheck_releases_item_whose_target_closed_while_down(self):
        with FakeGitHub(self._issues()) as gh:
            gh.issues[("o/r", 2)]["state"] = "closed"  # no event was seen
            waiting.recheck_all_waiting()
        self.assertEqual(gh.transitions, [("o/r", 1, "ready")])


class FailedCheckTest(unittest.TestCase):
    """A check that can never be met (its run failed) moves the item on instead of waiting for ever."""
    CHECK = ("workflow_succeeded", ("o/r", "ci.yml", "b" * 40))

    def recheck(self, reason):
        rec = {"targets": [], "checks": [self.CHECK], "reason": reason}
        with patch("consumer.waiting.current_issue_view", return_value=(False, [waiting.STATE_WAITING])), \
             patch("consumer.waiting.find_record", return_value=(1, rec)), \
             patch("consumer.waiting.check_met", return_value=waiting.FAILED), \
             patch("consumer.waiting._write_record", return_value=True), \
             patch("consumer.waiting._clear"), \
             patch("consumer.closure.recheck_closure", return_value="CLOSE: closed") as closer, \
             patch("consumer.escalate.fail", return_value=True) as fail:
            out = waiting.recheck(Item("o/r", 1493))
        return out, closer, fail

    def test_a_closer_wait_whose_run_failed_reruns_the_closer(self):
        out, closer, fail = self.recheck(waiting.CLOSER_PENDING_REASON)
        closer.assert_called_once_with("o/r", 1493, trigger=run_item.MET_WAIT)
        fail.assert_not_called()
        self.assertIn("closure re-run", out)

    def test_any_other_wait_whose_run_failed_goes_to_needs_human(self):
        out, closer, fail = self.recheck("waiting on a fix")
        closer.assert_not_called()
        fail.assert_called_once()
        self.assertEqual(fail.call_args.args[1:3], ("waiting", "CHECK_FAILED"))
        self.assertIn("needs-human", out)

    def test_a_pr_waiting_on_a_failed_run_goes_back_to_its_pipeline(self):
        rec = {"targets": [], "checks": [self.CHECK], "reason": "x"}
        with patch("consumer.decide.current_labels", return_value={waiting.STATE_WAITING}), \
             patch("consumer.waiting.find_record", return_value=(1, rec)), \
             patch("consumer.waiting.check_met", return_value=waiting.FAILED), \
             patch("consumer.waiting._release_pr", return_value="released") as release:
            out = waiting.recheck_pr(Item("o/r", 7, "pr"))
        release.assert_called_once()
        self.assertEqual(out, "released")

    def test_check_met_reports_a_failed_result_as_failed(self):
        with patch("consumer.checks.workflow_succeeded", return_value={"ok": False, "evidence": "x", "failed": True}):
            self.assertEqual(waiting.check_met(self.CHECK), waiting.FAILED)

    def test_check_met_reports_a_nonexistent_commit_as_failed_not_plain_false(self):
        result = {"ok": False, "evidence": "no such commit in the repo", "unevaluable": True}
        with patch("consumer.checks.workflow_succeeded", return_value=result):
            out = waiting.check_met(self.CHECK)
        self.assertEqual(out, waiting.FAILED)
        self.assertIsNot(out, False)


class MigrationTest(unittest.TestCase):
    def test_ready_issue_with_two_depends_on_labels_ends_waiting_with_both_recorded(self):
        issues = {("o/r", 1): {"labels": ["ready"]}, ("o/r", 2): {}, ("o/other", 3): {"state": "closed"}}
        with FakeGitHub(issues) as gh, patch("consumer.waiting.retire_labels") as retire:
            converted = waiting.migrate_issue(REPO, 1, ["ready", "depends-on:#2", "depends-on:other#3"])
        self.assertTrue(converted)
        self.assertEqual(gh.issues[("o/r", 1)]["targets"], [("o/r", 2), ("o/other", 3)])
        self.assertEqual(gh.transitions, [("o/r", 1, "waiting")])
        self.assertEqual(sorted(retire.call_args.args[1]), ["depends-on:#2", "depends-on:other#3"])

    def test_issue_with_another_state_keeps_it(self):
        issues = {("o/r", 1): {"labels": ["needs-human"]}, ("o/r", 2): {}}
        with FakeGitHub(issues) as gh, patch("consumer.waiting.retire_labels"):
            waiting.migrate_issue(REPO, 1, ["needs-human", "depends-on:#2"])
        self.assertEqual(gh.transitions, [])
        self.assertEqual(gh.issues[("o/r", 1)]["targets"], [("o/r", 2)])

    def test_all_met_goes_ready(self):
        issues = {("o/r", 1): {}, ("o/r", 2): {"state": "closed"}}
        with FakeGitHub(issues) as gh, patch("consumer.waiting.retire_labels"):
            waiting.migrate_issue(REPO, 1, ["depends-on:#2"])
        self.assertEqual(gh.transitions, [("o/r", 1, "ready")])

    def test_issue_without_depends_on_is_untouched(self):
        with FakeGitHub({("o/r", 1): {}}) as gh:
            self.assertFalse(waiting.migrate_issue(REPO, 1, ["ready"]))
        self.assertEqual(gh.transitions, [])


if __name__ == "__main__":
    unittest.main()


class FleetChangeRunningTest(unittest.TestCase):
    """A wait on a fleet PR is met only once the running poller has its merge (the merge event released it on the old code, which re-parked it)."""

    FLEET = ("example-owner/biffo-fleet", 613)

    def _met(self, pr, includes=False):
        info = {"state": "closed", "labels": [], "is_pr": True}
        with patch("consumer.waiting.read_target", return_value=info), \
                patch("consumer.waiting._gh_json", return_value=pr), \
                patch("consumer.self_deploy.running_includes", return_value=includes) as running:
            return waiting.is_met(self.FLEET), running

    def test_merged_but_not_yet_running_is_pending(self):
        met, running = self._met({"merged_at": "2031-10-10T15:00:00Z", "merge_commit_sha": "abc"})
        self.assertFalse(met)
        running.assert_called_once_with("abc")

    def test_merged_and_running_is_met(self):
        self.assertTrue(self._met({"merged_at": "2031-10-10T15:00:00Z", "merge_commit_sha": "abc"}, includes=True)[0])

    def test_closed_unmerged_is_met_as_today(self):
        met, running = self._met({"merged_at": None})
        self.assertTrue(met)
        running.assert_not_called()

    def test_unreadable_pr_is_not_met(self):
        self.assertFalse(self._met(None)[0])

    def test_other_repos_closed_prs_are_met_without_the_deploy_check(self):
        info = {"state": "closed", "labels": [], "is_pr": True}
        with patch("consumer.waiting.read_target", return_value=info), \
                patch("consumer.self_deploy.running_includes") as running:
            self.assertTrue(waiting.is_met(("example-org/example-platform", 1)))
        running.assert_not_called()


class RunningIncludesTest(unittest.TestCase):
    def test_uses_the_running_sha_not_the_clone_head(self):
        from consumer import self_deploy

        with patch.object(self_deploy, "RUNNING_SHA", "old"), \
                patch("consumer.self_deploy._git", return_value=MagicMock(returncode=1)) as git:
            self.assertFalse(self_deploy.running_includes("new"))
        git.assert_called_once_with("merge-base", "--is-ancestor", "new", "old")

    def test_unknown_running_sha_is_not_a_yes(self):
        from consumer import self_deploy

        with patch.object(self_deploy, "RUNNING_SHA", None), \
                patch("consumer.self_deploy.current_sha", return_value="unknown"):
            self.assertIs(self_deploy.running_includes("abc"), COULD_NOT_READ)


class UnreadableTargetRetryTest(unittest.TestCase):
    """A closed target whose read failed in a re-check is retried by check_pass, then waits on a fleet gap."""

    def setUp(self):
        waiting._unreadable_targets.clear()
        retry.reset()
        self.addCleanup(waiting._unreadable_targets.clear)
        self.addCleanup(retry.reset)

    def test_a_closed_target_that_failed_to_read_once_releases_at_the_next_check_pass(self):
        reads = iter([None, {"state": "closed", "labels": [], "is_pr": False}])
        gh = FakeGitHub({("o/r", 1): {"labels": ["waiting"], "targets": [("o/r", 2)]}, ("o/r", 2): {"state": "closed"}})
        with gh, patch("consumer.waiting.read_target", side_effect=lambda t: next(reads)), \
                patch("consumer.waiting.waiting_with_checks", return_value=[]), \
                patch("consumer.waiting.enter_stateless"), patch("consumer.waiting._clear"):
            first = waiting.recheck(Item(REPO, 1))
            self.assertIn("still waiting", first)
            self.assertIsNotNone(retry.get(Item(REPO, 1)))
            outcomes = waiting.check_pass()
        self.assertEqual(gh.transitions, [("o/r", 1, "ready")])
        self.assertTrue(any("released to ready" in o for o in outcomes))
        self.assertIsNone(retry.get(Item(REPO, 1)))

    def test_reads_that_keep_failing_wait_on_a_fleet_gap(self):
        gh = FakeGitHub({("o/r", 1): {"labels": ["waiting"], "targets": [("o/r", 2)]}})
        with gh, patch("consumer.waiting.read_target", return_value=waiting.COULD_NOT_READ), \
                patch("consumer.waiting.enter_stateless"):
            with patch.object(waiting, "record_gap_wait", return_value=True) as gap_wait, \
                    patch("consumer.capability_gap.file_capability_gap", return_value=900):
                outcomes = [waiting.recheck(Item(REPO, 1)) for _ in range(retry.cap() + 1)]
        self.assertTrue(all("still waiting" in o for o in outcomes[:-1]))
        self.assertIn("fleet gap", outcomes[-1])
        gap_wait.assert_called_once()
        self.assertEqual(gh.transitions, [])


class UnreadableEpicMilestoneTest(unittest.TestCase):
    """An epic whose milestone cannot be read is retried by check_pass, then waits on a fleet gap."""

    def setUp(self):
        waiting._unreadable_targets.clear()
        retry.reset()
        self.addCleanup(waiting._unreadable_targets.clear)
        self.addCleanup(retry.reset)

    def _gh(self):
        return FakeGitHub({("o/r", 1): {"labels": ["waiting", "epic"], "targets": [("o/r", 2)]}})

    def test_milestone_read_failing_once_is_retried_by_check_pass(self):
        reads = iter([None, {"state": "closed", "labels": [], "is_pr": False}, {"state": "closed", "labels": [],
                                                                                 "is_pr": False}])
        with self._gh(), patch("consumer.waiting.read_target", side_effect=lambda t: next(reads)), \
                patch("consumer.waiting.waiting_with_checks", return_value=[]), \
                patch("consumer.waiting.enter_stateless"), \
                patch("consumer.epic.check_epic_completion", return_value="all 1 milestone(s) closed: ok") as done:
            first = waiting.recheck(Item(REPO, 1))
            self.assertIsNotNone(retry.get(Item(REPO, 1)))
            outcomes = waiting.check_pass()
        self.assertIn("closed", first)  # handed to the completion check on the first pass (unreadable = open)
        self.assertEqual(done.call_count, 2)
        self.assertTrue(any("milestone(s) closed" in o for o in outcomes))
        self.assertIsNone(retry.get(Item(REPO, 1)))

    def test_milestone_reads_that_keep_failing_wait_on_a_fleet_gap(self):
        gh = self._gh()
        with gh, patch("consumer.waiting.read_target", return_value=waiting.COULD_NOT_READ), \
                patch("consumer.waiting.enter_stateless"), \
                patch.object(waiting, "record_gap_wait", return_value=True) as gap_wait, \
                patch("consumer.capability_gap.file_capability_gap", return_value=900), \
                patch("consumer.epic.check_epic_completion", return_value="1 milestone(s) still open"):
            outcomes = [waiting.recheck(Item(REPO, 1)) for _ in range(retry.cap() + 1)]
        self.assertIn("fleet gap", outcomes[-1])
        gap_wait.assert_called_once()
        self.assertEqual(gh.transitions, [])


class StatelessTriageTrustTest(unittest.TestCase):
    def _run(self, trusted):
        issue = {"title": "t", "body": "b", "user": {"login": "stranger", "type": "User"}}
        with patch("consumer.waiting._gh_json", side_effect=[issue, {"default_branch": "main"}]), \
                patch("consumer.capability_gap.is_fleet_capability_issue", return_value=False), \
                patch("consumer.poll.issue_author_trusted", return_value=(trusted, "author stranger has no write access")), \
                patch("consumer.poll.dispatch_issue_triage", return_value="READY") as triage, \
                patch("consumer.waiting.log") as log:
            out = waiting._triage_stateless(("o/r", 5))
        return out, triage, log

    def test_outsider_issue_is_not_triaged(self):
        out, triage, log = self._run(False)
        triage.assert_not_called()
        self.assertIn("not triaged", out)
        self.assertTrue(any("not triaged" in str(c) for c in log.call_args_list))

    def test_trusted_issue_is_triaged(self):
        out, triage, _ = self._run(True)
        triage.assert_called_once()
