"""With `[intake] label` set, a lookup that reuses an existing issue leaves one without the label alone."""

from __future__ import annotations

import json
import subprocess
import unittest
from unittest.mock import patch

from consumer import (capability_gap, checks, closure, deploy_watch, epic, intake, liveness, merged_check, open_pr_dependency, pool,
                      prosecutor_defects, prosecutor_remaining_scope, usage_limit)
from consumer.reads import COULD_NOT_READ

REPO = "o/r"
LABEL = "fleet"
TITLE = "Reader treats a failed read as absent"


def done(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


def row(number, labels, **more):
    return {"number": number, "title": TITLE, "body": "b", "labels": [{"name": n} for n in labels],
            "author": {"login": "owner"}, **more}


class Base(unittest.TestCase):
    label = LABEL

    def setUp(self):
        for p in (patch.object(intake, "label", lambda: self.label),
                  patch.object(intake, "load_enabled_repos", lambda: frozenset({REPO}))):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(pool.clear_deferred)

    def patched(self, target, name, **kw):
        p = patch.object(target, name, **kw)
        self.addCleanup(p.stop)
        return p.start()


class AppendTest(Base):
    def setUp(self):
        super().setUp()
        self.patched(prosecutor_defects, "env_for", return_value={})
        self.patched(prosecutor_defects, "already_filed", return_value=False)
        self.patched(prosecutor_defects, "post_filed_comment", return_value=True)
        self.file = self.patched(prosecutor_defects, "file_defect_issue", return_value=12)
        self.calls: list = []
        self.issues: dict = {}
        self.patched(prosecutor_defects, "_run", side_effect=self.gh)

    def gh(self, args, env=None):
        self.calls.append(args)
        if "PATCH" in args:
            return done()
        labels = self.issues[int(args[2].rsplit("/", 1)[1])]
        if labels is None:
            return done(returncode=1, stderr="HTTP 502")
        if labels == "gone":
            return done(returncode=1, stderr="gh: Not Found (HTTP 404)")
        return done(json.dumps({"state": "open", "body": "a person's", "pr": False, "labels": labels}))

    def writes(self):
        return [c for c in self.calls if "PATCH" in c]

    def dispatch(self, *targets):
        text = "".join(f"### Unrelated defect found\nT{n}\nSame cause as #{n}\nBody {n}.\n\n" for n in targets)
        return prosecutor_defects.dispatch_prosecutor_defects(REPO, 9, text)

    def test_an_unlabelled_target_is_left_alone_and_the_finding_filed(self):
        self.issues = {7: ["bug"]}
        self.assertFalse(prosecutor_defects.append_to_issue(REPO, 7, 9, "t", "b"))
        self.dispatch(7)
        self.assertEqual(self.writes(), [])
        self.file.assert_called_once_with(REPO, 9, "T7", "Body 7.")

    def test_a_labelled_target_is_appended_to_in_any_case(self):
        self.issues = {7: ["Fleet"]}
        self.dispatch(7)
        self.assertEqual(len(self.writes()), 1)
        self.file.assert_not_called()

    def test_unreadable_labels_defer_before_any_write_or_filing(self):
        self.issues = {7: [LABEL], 8: None}
        with self.assertRaises(pool.RecordUnread):
            self.dispatch(7, 8)
        self.assertEqual(self.writes(), [])
        self.file.assert_not_called()

    def test_a_target_that_does_not_exist_is_filed_not_deferred(self):
        self.issues = {7: "gone"}
        self.dispatch(7)
        self.file.assert_called_once()


class LookupTest(Base):
    def test_remaining_scope_fork_skips_an_unlabelled_issue(self):
        self.patched(prosecutor_remaining_scope, "env_for", return_value={})
        self.patched(prosecutor_remaining_scope, "trusted_issues", side_effect=lambda i, **kw: i)
        self.patched(prosecutor_remaining_scope, "_run",
                     return_value=done(json.dumps([row(3, []), row(4, [LABEL])])))
        self.assertEqual(prosecutor_remaining_scope.find_existing_fork(REPO, TITLE, "x"), 4)

    def test_pending_remainder_on_an_unlabelled_parent_is_filed_instead(self):
        m = prosecutor_remaining_scope
        self.patched(m, "already_filed", return_value=False)
        self.patched(m, "classify_remainder", return_value=m.KIND_OWNER)
        self.patched(m, "find_existing_fork", return_value=None)
        self.patched(m, "post_filed_comment", return_value=True)
        record = self.patched(m, "record_pending")
        filed = self.patched(m, "file_scope_issue", return_value=12)
        self.patched(closure, "fetch_issue", return_value={"body": "parent"})
        self.patched(intake, "current_issue_labels", return_value=["bug"])
        m.dispatch_prosecutor_remaining_scope(REPO, 9, "### Remaining scope\nT\nbody\n", parent_issue=7)
        record.assert_not_called()
        filed.assert_called_once()

    def gap(self, repo_rows, fleet_repo):
        self.patched(capability_gap, "FLEET_REPO", new=fleet_repo)
        self.patched(capability_gap, "env_for", return_value={})
        self.patched(capability_gap, "_list_open", return_value=repo_rows)
        self.patched(capability_gap.usage_limit, "github_holds", return_value=False)
        run = self.patched(capability_gap, "_run",
                           return_value=done(f"https://github.com/{fleet_repo}/issues/12\n"))
        number = capability_gap.file_capability_gap(TITLE, "body")
        return number, [c.args[0][2] for c in run.call_args_list]

    def test_fault_report_is_not_commented_onto_an_unlabelled_issue(self):
        self.assertEqual(self.gap([row(3, [])], REPO), (12, ["create"]))

    def test_fault_report_in_a_repo_that_is_not_enabled_dedupes_as_before(self):
        self.assertEqual(self.gap([row(3, [])], "o/fleet"), (3, ["comment"]))

    def test_red_check_tracking_issue_without_the_label_does_not_count(self):
        marker = merged_check.marker_for(REPO, "c")
        self.patched(merged_check, "env_for", return_value={})
        self.patched(merged_check, "trusted_issues", side_effect=lambda i, **kw: i)
        run = self.patched(merged_check, "_run", return_value=done(json.dumps([row(3, [], body=marker)])))
        self.assertIs(merged_check.find_open_tracking_issue(REPO, "c"), False)
        run.return_value = done(json.dumps([row(3, [LABEL], body=marker)]))
        self.assertIs(merged_check.find_open_tracking_issue(REPO, "c"), True)

    def test_deploy_failure_issue_without_the_label_does_not_suppress(self):
        self.patched(deploy_watch, "_list_open", side_effect=lambda reader, repo, args, parse: parse(done("3\n")))
        labels = self.patched(intake, "current_issue_labels", return_value=[])
        self.assertFalse(deploy_watch.already_has_open_deploy_failure_issue(REPO))
        labels.return_value = [LABEL]
        self.assertTrue(deploy_watch.already_has_open_deploy_failure_issue(REPO))
        labels.return_value = None
        with self.assertRaises(pool.RecordUnread):
            deploy_watch.already_has_open_deploy_failure_issue(REPO)


class EpicExistingTest(Base):
    """A plan milestone is not stood in for by an open issue the fleet would never work."""

    PLAN = "### Milestone: Do it\nExisting: #5\n"

    def setUp(self):
        super().setUp()
        self.issue: object = {"state": "OPEN", "title": "Do it", "url": "https://github.com/o/r/issues/5",
                              "labels": []}
        self.patched(epic, "load_enabled_repos", return_value=frozenset({REPO}))
        self.patched(epic, "_read_issue", side_effect=lambda repo, number, fields: self.issue)

    def approve(self, plan=PLAN):
        from consumer import waiting

        self.patched(epic, "current_issue_labels", return_value={epic.STATE_NEEDS_HUMAN})
        self.patched(epic, "epic_decision_phase", return_value=epic.PHASE_PLAN)
        self.patched(epic, "find_latest_plan_comment", return_value=plan)
        self.patched(epic, "_issue_text", return_value="Epic\nsee #5")
        self.patched(epic, "post_issue_comment")
        self.patched(epic, "env_for", return_value={})
        self.run_ = self.patched(epic, "_run", return_value=done("https://github.com/o/r/issues/9\n"))
        self.wait = self.patched(waiting, "wait_or_keep", return_value=True)
        return epic._process_plan_approval(REPO, 1)

    def filed_body(self):
        args = self.run_.call_args.args[0]
        self.assertEqual(args[args.index("--label") + 1], LABEL)
        return args[args.index("--body") + 1]

    def test_an_unlabelled_one_is_not_a_referenced_issue(self):
        self.assertEqual(epic.open_referenced_issues(REPO, "see #5"), {})
        self.issue["labels"] = [{"name": "Fleet"}]
        self.assertEqual(epic.open_referenced_issues(REPO, "see #5"), {(REPO, 5): "Do it"})

    def test_unreadable_labels_are_not_read_as_either_answer(self):
        del self.issue["labels"]
        self.patched(intake, "current_issue_labels", return_value=None)
        self.assertIs(epic.open_referenced_issues(REPO, "see #5"), COULD_NOT_READ)
        with self.assertRaises(pool.RecordUnread):
            epic._file_unlabelled_existing(REPO, 1, [("Do it", "")], {}, {1: (REPO, 5)})
        with self.assertRaises(pool.RecordUnread):
            self.approve()
        self.run_.assert_not_called()

    def test_an_unlabelled_existing_milestone_is_filed_and_waited_on(self):
        self.approve()
        self.assertIn(f"Spec: {REPO}#5.", self.filed_body())
        self.assertEqual(self.wait.call_args.args[1], [9])

    def test_a_title_match_with_an_unlabelled_one_files_the_milestone(self):
        self.approve("### Milestone: Do it\nBody.\n")
        self.assertIn("Body.", self.filed_body())
        self.assertEqual(self.wait.call_args.args[1], [9])

    def test_a_labelled_or_closed_existing_one_is_kept(self):
        for change in ({"labels": [{"name": LABEL}]}, {"state": "CLOSED"}):
            self.issue.update(change)
            existing = {1: (REPO, 5)}
            epic._file_unlabelled_existing(REPO, 1, [("Do it", "")], {}, existing)
            self.assertEqual(existing, {1: (REPO, 5)}, change)

    def test_one_in_another_enabled_repo_is_filed_there(self):
        for module in (intake, epic):
            self.patched(module, "load_enabled_repos", return_value=frozenset({REPO, "o/other"}))
        milestones, repos, existing = [("Do it", "")], {}, {1: ("o/other", 5)}
        epic._file_unlabelled_existing(REPO, 1, milestones, repos, existing)
        self.assertEqual((repos, existing), ({1: "o/other"}, {}))

    def test_one_in_a_repo_that_is_not_enabled_is_kept_unread(self):
        self.issue = COULD_NOT_READ
        existing = {1: ("x/elsewhere", 5)}
        epic._file_unlabelled_existing(REPO, 1, [("Do it", "")], {}, existing)
        self.assertEqual(existing, {1: ("x/elsewhere", 5)})


class ResyncIssueTest(Base):
    """An unlabelled resync issue in an enabled repo does not stand for the delivery."""

    def setUp(self):
        super().setUp()
        self.row = {"number": 4, "title": "Plugin staleness: scout", "labels": []}
        self.patched(checks, "trusted_issues", side_effect=lambda i, **kw: i)
        self.patched(checks, "_gh", side_effect=lambda args, repo: done(json.dumps([self.row])))
        self.due = self.patched(checks, "_resync_due", return_value=False)
        cfg = self.patched(checks.config, "get")
        cfg.return_value.template_repo = "o/template"

    def start(self):
        return checks._start_resync("o/plugin", "a" * 40, [REPO], ["scout"])

    def test_an_unlabelled_one_does_not_count(self):
        self.assertIs(checks._open_resync_issue(REPO, ["scout"]), False)
        self.assertIn("already dispatched", self.start())
        self.due.assert_called_once()

    def test_a_labelled_one_counts(self):
        self.row["labels"] = [{"name": "Fleet"}]
        self.assertIs(checks._open_resync_issue(REPO, ["scout"]), True)
        self.assertIn("already open", self.start())

    def test_unreadable_labels_are_not_read_as_either_answer(self):
        del self.row["labels"]
        self.patched(intake, "current_issue_labels", return_value=None)
        self.assertIs(checks._open_resync_issue(REPO, ["scout"]), COULD_NOT_READ)
        self.assertIn("could not be read", self.start())
        self.due.assert_not_called()


class ReleasePrerequisiteTest(Base):
    """An unlabelled issue is not taken as the one that will produce a release."""

    def resolve(self, labels, text=""):
        issue = {"number": 5, "title": "SDK release", "body": "publishes sdk-v1.8.0", "state": "OPEN"}
        if labels is not None:
            issue["labels"] = [{"name": n} for n in labels]
        self.patched(open_pr_dependency, "env_for", return_value={})
        self.patched(open_pr_dependency, "trusted_issues", side_effect=lambda i, **kw: i)
        self.patched(open_pr_dependency, "_run", side_effect=lambda args, **kw: done(
            json.dumps(([] if text else [issue]) if "list" in args else issue)))
        return open_pr_dependency.resolve_release_prerequisites(REPO, 1, text, ["sdk-v1.8.0 on PyPI"])

    def test_an_unlabelled_one_does_not_resolve_it(self):
        self.assertEqual(self.resolve([]), [])
        self.assertEqual(self.resolve([], "see #5"), [])

    def test_a_labelled_one_does(self):
        self.assertEqual(self.resolve([LABEL]), ["#5"])
        self.assertEqual(self.resolve([LABEL], "see #5"), ["#5"])

    def test_unreadable_labels_are_not_read_as_either_answer(self):
        self.patched(intake, "current_issue_labels", return_value=None)
        self.assertIs(self.resolve(None), COULD_NOT_READ)


class LivenessReportTest(Base):
    """The liveness scan takes only a report that may be reused as the open one."""

    def setUp(self):
        super().setUp()
        self.patched(intake, "load_enabled_repos", return_value=frozenset({capability_gap.FLEET_REPO}))
        self.found = self.patched(liveness, "find_stuck", return_value=[])
        self.listing = self.patched(capability_gap, "list_open_issues")
        self.file = self.patched(capability_gap, "file_capability_gap", return_value=30)
        self.edit = self.patched(liveness, "_edit", return_value=True)

    def report(self, number, labels):
        return {"number": number, "title": liveness.TITLE, "labels": labels}

    def test_the_labelled_report_is_closed_and_the_unlabelled_one_left_alone(self):
        self.listing.return_value = [self.report(20, ["Fleet"]), self.report(7, ["bug"])]  # newest first
        self.assertEqual(liveness.scan([REPO]), "nothing stuck, closed #20")
        self.assertEqual([c.args[1] for c in self.edit.call_args_list], [20])

    def test_only_an_unlabelled_one_is_neither_closed_nor_commented_on(self):
        self.listing.return_value = [self.report(7, [])]
        self.assertEqual(liveness.scan([REPO]), "nothing stuck")
        self.edit.assert_not_called()

    def test_findings_are_not_written_into_an_unlabelled_one(self):
        self.listing.return_value = [self.report(7, [])]
        self.found.return_value = ["- o/r#1 -- stuck"]
        self.assertEqual(liveness.scan([REPO]), "1 stuck, reported in #30")
        self.edit.assert_not_called()

    def test_with_no_label_set_it_is_closed_as_before(self):
        self.label = ""
        self.listing.return_value = [self.report(7, [])]
        self.assertEqual(liveness.scan([REPO]), "nothing stuck, closed #7")


class UsageLimitIssueTest(Base):
    """The usage-limit and lost-login issues are found by a recorded number: the label is checked before a write."""

    def setUp(self):
        super().setUp()
        self.patched(intake, "load_enabled_repos", return_value=frozenset({capability_gap.FLEET_REPO}))
        self.labels = self.patched(intake, "current_issue_labels", return_value=set())
        self.file = self.patched(capability_gap, "file_capability_gap", return_value=42)
        self.ask = self.patched(usage_limit, "_ask", return_value=True)
        self.patched(usage_limit, "ask_reasons", return_value=["r"])
        self.patched(usage_limit, "_issue_body", return_value="b")
        self.patched(usage_limit, "_login_body", return_value="b")
        self.gh = self.patched(usage_limit, "_gh", return_value=done('{"state": "CLOSED", "closedAt": null}'))
        self.record = {"auth_issue": 7, "decision": {"number": 7, "asked": True}}
        self.now = usage_limit._now()

    def verbs(self):
        return [c.args[0][1] for c in self.gh.call_args_list]

    def test_an_unlabelled_one_is_left_alone_and_filed_afresh(self):
        self.assertEqual(usage_limit._write_notice(self.record), 42)
        self.assertEqual(self.verbs(), [])
        self.assertEqual(usage_limit._file_or_reuse(self.record, self.now), {"number": 42, "asked": True})
        usage_limit._close_notice(7)
        self.assertEqual(self.verbs(), ["view"])  # the decision's state is read; nothing is written
        self.ask.assert_called_once_with(42, capability_gap.FLEET_REPO)

    def test_unreadable_labels_write_nothing(self):
        self.labels.return_value = None
        self.assertIsNone(usage_limit._write_notice(self.record))
        self.assertIsNone(usage_limit._file_or_reuse(self.record, self.now))
        usage_limit._close_notice(7)
        self.assertEqual(self.verbs(), ["view"])
        self.file.assert_not_called()

    def test_a_labelled_one_is_reused(self):
        self.labels.return_value = {LABEL}
        self.assertEqual(usage_limit._write_notice(self.record), 7)
        self.assertEqual(usage_limit._file_or_reuse(self.record, self.now), {"number": 7, "asked": True})
        self.assertEqual(self.verbs(), ["view", "reopen", "comment", "view", "reopen", "edit"])
        self.file.assert_not_called()


if __name__ == "__main__":
    unittest.main()
