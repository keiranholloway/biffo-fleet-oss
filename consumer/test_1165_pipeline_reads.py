"""#1165: a GitHub or git read that fails is never acted on as "absent", "no" or "empty" (the #997 defect class).

The remaining pipeline readers return COULD_NOT_READ, or leave the step for redelivery (pool.RecordUnread), or take the
documented safe outcome, when their read fails. The table test covers each reader and caller once; the separate tests
cover the owner reply clearing no waits, the conflict list that pushes nothing, and a
claim whose labels cannot be read."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from consumer import closure, discard_pr, fail_predates_deploy, merged_check, open_pr_dependency as opd
from consumer import poll, pool, rebase, reads
from consumer.extensions.biffo import core_upgrade, core_wait
from consumer.reads import COULD_NOT_READ
from consumer.transition import Item

REPO = "o/r"


def failed(stderr="HTTP 502"):
    return subprocess.CompletedProcess([], 1, stdout="", stderr=stderr)


def ok(stdout):
    return subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")


def unread(fn, *args, **kwargs):
    """What `fn` gives when its read fails: its return value, or the pool.RecordUnread it raised."""
    try:
        return fn(*args, **kwargs)
    except pool.RecordUnread:
        return "DEFERRED"


class ReadersAndCallersTest(unittest.TestCase):
    """One row per fixed reader or caller: a failed read gives COULD_NOT_READ, a deferral, or the safe outcome."""

    def test_a_failed_read_is_never_absent(self):
        rows = []

        def row(name, got, want):
            rows.append((name, got, want))

        # Readers: COULD_NOT_READ, never [] / None / False.
        with patch("consumer.open_pr_dependency._run", return_value=failed()), \
                patch("consumer.open_pr_dependency.env_for", return_value={}):
            row("list_open_prs: gh failed", opd.list_open_prs(REPO), COULD_NOT_READ)
            row("find_open_prs_for_issue: gh failed", opd.find_open_prs_for_issue(REPO, 1), COULD_NOT_READ)
        with patch("consumer.open_pr_dependency._run", return_value=ok("not json")), \
                patch("consumer.open_pr_dependency.env_for", return_value={}):
            row("list_open_prs: bad json", opd.list_open_prs(REPO), COULD_NOT_READ)
        with patch("consumer.open_pr_dependency._run", return_value=ok("{}")), \
                patch("consumer.open_pr_dependency.env_for", return_value={}):
            row("list_open_prs: not a list", opd.list_open_prs(REPO), COULD_NOT_READ)
        with patch("consumer.open_pr_dependency._run", return_value=ok("[]")), \
                patch("consumer.open_pr_dependency.env_for", return_value={}):
            row("list_open_prs: a real empty list stays []", opd.list_open_prs(REPO), [])
        with patch("consumer.open_pr_dependency.env_for", side_effect=RuntimeError("no token")):
            row("list_open_prs: no token", opd.list_open_prs(REPO), COULD_NOT_READ)

        with patch("consumer.owner_comments.fetch_raw_comments", return_value=None):
            row("resolved_discards: comments unreadable", discard_pr.resolved_discards(REPO, 1, "t", "b"),
                COULD_NOT_READ)
            row("poll._resolved_choice: comments unreadable", poll._resolved_choice(Item(REPO, 1)), COULD_NOT_READ)
        with patch("consumer.owner_comments.fetch_raw_comments", side_effect=RuntimeError("no token")):
            row("poll._resolved_choice: no token", poll._resolved_choice(Item(REPO, 1)), COULD_NOT_READ)
        with patch("consumer.owner_comments.fetch_raw_comments", return_value=[]), \
                patch("consumer.owner_comments.fleet_bot_login", return_value="bot"):
            row("resolved_discards: no decision stays []", discard_pr.resolved_discards(REPO, 1, "t", "b"), [])
            row("poll._resolved_choice: no choice stays None", poll._resolved_choice(Item(REPO, 1)), None)
        with patch("consumer.discard_pr.list_open_prs", return_value=COULD_NOT_READ):
            row("discarded_pr_numbers: PRs unreadable",
                discard_pr.discarded_pr_numbers(REPO, 1, "t", "b", "discard the PR", "Discard", "d"), COULD_NOT_READ)
            row("close_discarded_prs: PRs unreadable defers",
                unread(discard_pr.close_discarded_prs, REPO, 1, "t", "b", "discard the PR", "Discard", "d"),
                "DEFERRED")

        with patch("consumer.rebase._run", return_value=failed("fatal: bad index")):
            row("list_conflicted_files: git failed", rebase.list_conflicted_files(Path("/nonexistent")),
                COULD_NOT_READ)

        with patch("consumer.owner_comments.fetch_raw_comments", return_value=None):
            row("predates_deploy: comments unreadable", fail_predates_deploy.predates_deploy(REPO, 1, "main"),
                COULD_NOT_READ)
        with patch("consumer.fail_predates_deploy._record_time", return_value="2031-01-01"), \
                patch("consumer.waiting._gh_json", return_value=None):
            row("predates_deploy: merged PRs unreadable", fail_predates_deploy.predates_deploy(REPO, 1, "main"),
                COULD_NOT_READ)
        with patch("consumer.fail_predates_deploy._record_time", return_value="2031-01-01"), \
                patch("consumer.fail_predates_deploy._merged_at", return_value=("2031-01-02", "")), \
                patch("consumer.deploy_gate.deploy_workflows", return_value=["deploy.yml"]), \
                patch("consumer.waiting._gh_json", return_value=None):
            row("predates_deploy: runs unreadable", fail_predates_deploy.predates_deploy(REPO, 1, "main"),
                COULD_NOT_READ)
        with patch("consumer.fail_predates_deploy._record_time", return_value=None):
            row("predates_deploy: no record stays None", fail_predates_deploy.predates_deploy(REPO, 1, "main"), None)
        with patch("consumer.fail_predates_deploy._record_time", return_value="2031-01-01"), \
                patch("consumer.fail_predates_deploy._merged_at", return_value=None):
            row("predates_deploy: no merged PR stays None", fail_predates_deploy.predates_deploy(REPO, 1, "main"),
                None)

        # Callers: a deferral, or the documented safe outcome.
        with patch("consumer.open_pr_dependency.list_open_prs", return_value=COULD_NOT_READ):
            row("route_to_open_pr: PRs unreadable defers",
                unread(opd.route_to_open_pr, REPO, 1, "t", "b", on_failed=lambda *_: "x"), "DEFERRED")
            row("route_missing_symbols: PRs unreadable defers",
                unread(opd.route_missing_symbols, REPO, 1, "/w", "main", ["sym"], on_failed=lambda *_: "x"),
                "DEFERRED")
            row("core_upgrade.wait_on_open_upgrade_pr: PRs unreadable defers",
                unread(core_upgrade.wait_on_open_upgrade_pr, REPO, 1), "DEFERRED")
        with patch("consumer.extensions.biffo.core_upgrade.list_open_prs", return_value=COULD_NOT_READ), \
                patch("consumer.extensions.biffo.core_upgrade.run_bounded") as closer:
            row("core_upgrade.supersede_stuck_upgrade: PRs unreadable closes nothing",
                core_upgrade.supersede_stuck_upgrade(REPO), None)
            closer.assert_not_called()
        with patch("consumer.open_pr_dependency.list_open_prs", return_value=COULD_NOT_READ), \
                patch("consumer.extensions.biffo.core_upgrade.open_staleness_issue", return_value=None):
            row("core_wait._core_upgrade_target: PRs unreadable", core_wait._core_upgrade_target(REPO), COULD_NOT_READ)

        with patch("consumer.discard_pr.resolved_discards", return_value=COULD_NOT_READ):
            from consumer import triage

            row("triage: decision unreadable defers",
                unread(triage._check_ready_for_triage, REPO, 1, "t", "b", "main"), "DEFERRED")

        with patch("consumer.merged_check.find_open_tracking_issue", return_value=None), \
                patch("consumer.merged_check.failed_check_details",
                      return_value=[{"name": "lint", "detail": "d", "runner_lost": None}]), \
                patch("consumer.merged_check.required_check_contexts", return_value=[]), \
                patch("consumer.merged_check.file_red_check_issue") as file:
            outcome = merged_check.check_merged_pr(REPO, 3, "abc", "main")
            row("check_merged_pr: dedup lookup failed", outcome, "lint: dedup lookup failed, not filed")
            file.assert_not_called()

        for name, got, want in rows:
            with self.subTest(name):
                if want is COULD_NOT_READ:
                    self.assertIs(got, COULD_NOT_READ)
                elif want is None:
                    self.assertIsNone(got)
                else:
                    self.assertEqual(got, want)
        self.assertGreaterEqual(len(rows), 20)

    def workdir(self) -> Path:
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        return Path(d)

    def test_a_failed_conflict_less_merge_is_a_failure_not_a_conflict(self):
        """checkout_and_start_merge: a merge exit != 0 is a conflict only when git lists unmerged files."""
        def run(args, cwd=None, env=None, timeout=None):
            if args[:2] == ["git", "merge"]:
                return failed("fatal: refusing to merge unrelated histories")
            return ok("")

        for listing, why in ((ok(""), "no unmerged files"), (failed("fatal"), "unlistable")):
            with self.subTest(why), \
                    patch("consumer.rebase._run", side_effect=lambda a, **k: listing if a[:2] == ["git", "diff"] else run(a)), \
                    patch("consumer.rebase.make_fleet_dir", return_value=self.workdir()), \
                    patch("consumer.rebase.env_for", return_value={}), \
                    patch("consumer.rebase.cleanup") as cleanup:
                with self.assertRaises(RuntimeError):
                    rebase.checkout_and_start_merge(REPO, "head", "main")
                cleanup.assert_called_once()
        with patch("consumer.rebase._run", side_effect=lambda a, **k: ok("a.py\n") if a[:2] == ["git", "diff"] else run(a)), \
                patch("consumer.rebase.make_fleet_dir", return_value=self.workdir()), \
                patch("consumer.rebase.env_for", return_value={}):
            def conflicted(a, **k):
                if a[:2] == ["git", "merge"]:
                    return failed("CONFLICT")
                return ok("a.py\n") if a[:2] == ["git", "diff"] else ok("")

            with patch("consumer.rebase._run", side_effect=conflicted):
                _, has_conflict = rebase.checkout_and_start_merge(REPO, "head", "main")
            self.assertTrue(has_conflict)


class OwnerReplyTest(unittest.TestCase):
    """An owner reply whose choice (or the PRs it discards) cannot be read clears no waits and records nothing."""

    def setUp(self):
        for name, value in (("consumer.poll.current_issue_labels", None), ("consumer.poll._stalled_choice", None),
                            ("consumer.poll.fleet_bot_login", "fleet-bot"),
                            ("consumer.poll.current_issue_view", (False, {"needs-human"}))):
            p = patch(name, return_value=value)
            p.start()
            self.addCleanup(p.stop)

    def reply(self):
        issue = {"number": 5, "title": "t", "body": "b", "default_branch": "main", "labels": ["needs-human"]}
        return poll.owner_reply(Item(REPO, 5), {"body": "B"}, issue)

    def test_an_unreadable_choice_clears_no_waits(self):
        with patch("consumer.owner_comments.fetch_raw_comments", return_value=None), \
                patch("consumer.waiting.clear_waits") as clear, patch("consumer.waiting.record_choice") as record, \
                patch("consumer.poll.retriage_parked_issue") as retriage:
            with self.assertRaises(pool.RecordUnread):
                self.reply()
        clear.assert_not_called()
        record.assert_not_called()
        retriage.assert_not_called()

    def test_unreadable_open_prs_clear_no_waits_when_the_choice_discards(self):
        from consumer.test_owner_reply import DISCARD_NAME, DISCARD_PROPOSAL, _raw

        with patch("consumer.owner_comments.fetch_raw_comments", return_value=_raw(DISCARD_PROPOSAL, DISCARD_NAME)), \
                patch("consumer.discard_pr.list_open_prs", return_value=COULD_NOT_READ), \
                patch("consumer.waiting.clear_waits") as clear, patch("consumer.waiting.record_choice") as record, \
                patch("consumer.poll.retriage_parked_issue") as retriage:
            with self.assertRaises(pool.RecordUnread):
                self.reply()
        clear.assert_not_called()
        record.assert_not_called()
        retriage.assert_not_called()

    def test_the_stalled_choice_defers_and_the_deferral_is_not_swallowed(self):
        patch.stopall()
        with patch("consumer.stall.escalated", return_value=True), \
                patch("consumer.waiting.find_record", return_value=(1, {})), \
                patch("consumer.poll._resolved_choice", return_value=COULD_NOT_READ):
            with self.assertRaises(pool.RecordUnread):
                poll._stalled_choice(Item(REPO, 5), "ctx")

    def test_a_readable_choice_still_clears_the_waits(self):
        from consumer.test_owner_reply import PROPOSAL, _raw

        with patch("consumer.owner_comments.fetch_raw_comments", return_value=_raw(PROPOSAL, "B")), \
                patch("consumer.waiting.find_record", return_value=(None, None)), \
                patch("consumer.waiting.clear_waits", return_value=True) as clear, \
                patch("consumer.waiting.record_choice", return_value=True), \
                patch("consumer.poll.retriage_parked_issue", return_value="ok"):
            self.assertEqual(self.reply(), "ok")
        clear.assert_called_once()


class ConflictListTest(unittest.TestCase):
    """A conflict list that cannot be read (or is empty after a failed merge) dispatches and pushes nothing."""

    def workdir(self) -> Path:
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        return Path(d)

    def resolve(self, listing):
        workdir = self.workdir()
        with patch("consumer.rebase.checkout_and_start_merge", return_value=(workdir, True)), \
                patch("consumer.rebase.list_conflicted_files", return_value=listing), \
                patch("consumer.rebase.write_dispatch_status"), patch("consumer.rebase.cleanup") as cleanup, \
                patch("consumer.rebase.install_dependencies") as install, \
                patch("consumer.rebase.no_verdict.settle") as settle, patch("consumer.rebase.run_rebase") as run, \
                patch("consumer.rebase.finish_merge_and_push") as push, patch("consumer.rebase._run") as git, \
                patch("consumer.rebase.apply_route") as route:
            with self.assertRaises(RuntimeError):
                rebase.resolve_conflict(REPO, 5, "head", "main", "t")
        for mock in (install, settle, run, push, git, route):
            mock.assert_not_called()
        cleanup.assert_called_once_with(workdir)

    def test_an_unreadable_list_pushes_nothing(self):
        self.resolve(COULD_NOT_READ)

    def test_an_empty_list_after_a_failed_merge_pushes_nothing(self):
        self.resolve([])


class ClaimReleaseTest(unittest.TestCase):
    """A claim whose labels cannot be read is not put back to `ready` or routed blind, and the exception that was
    being raised is the one that propagates."""

    def run_work(self, error, labels):
        from consumer.issue_state import STATE_IN_PROGRESS

        read = labels if callable(labels) else (lambda *a: labels)
        with patch("consumer.poll.current_issue_labels", side_effect=read), \
                patch("consumer.poll.transition") as transition, patch("consumer.poll.apply_route") as route, \
                patch("consumer.poll.log") as log:
            with self.assertRaises(type(error)) as caught:
                with poll._claimed_work(REPO, 5) as held:
                    self.assertTrue(held)
                    raise error
        self.assertIs(caught.exception, error)
        del STATE_IN_PROGRESS
        return transition, route, log

    def test_unreadable_labels_write_no_state_and_reraise_the_original(self):
        for error in (ValueError("boom"), pool.UsageLimited("limit"), pool.RecordUnread("unread")):
            with self.subTest(type(error).__name__):
                transition, route, log = self.run_work(error, None)
                transition.assert_not_called()
                route.assert_not_called()
                self.assertTrue(any("could not be released" in str(c) and "recover_leaked_claims" in str(c)
                                    for c in log.call_args_list))

    def test_no_token_for_the_repo_is_unreadable_and_does_not_replace_the_exception(self):
        def no_token(*_):
            raise RuntimeError("no token for o/r")

        transition, route, log = self.run_work(ValueError("boom"), no_token)
        transition.assert_not_called()
        route.assert_not_called()

    def test_labels_unreadable_for_a_run_of_tries_then_read_are_acted_on(self):
        from consumer.issue_state import STATE_IN_PROGRESS

        answers = iter([None, None, {STATE_IN_PROGRESS}])
        transition, route, _ = self.run_work(pool.UsageLimited("limit"), lambda *a: next(answers))
        transition.assert_called_once()

    def test_readable_in_progress_labels_still_release_the_claim(self):
        from consumer.issue_state import STATE_IN_PROGRESS

        transition, route, _ = self.run_work(pool.UsageLimited("limit"), {STATE_IN_PROGRESS})
        transition.assert_called_once()
        transition, route, _ = self.run_work(ValueError("boom"), {STATE_IN_PROGRESS})
        route.assert_called_once()

    def test_readable_labels_without_in_progress_write_nothing(self):
        transition, route, _ = self.run_work(ValueError("boom"), {"ready"})
        transition.assert_not_called()
        route.assert_not_called()

    def test_recover_leaked_claims_moves_on_from_an_unreadable_repo_and_releases_blind_nothing(self):
        from consumer.issue_state import STATE_IN_PROGRESS

        listings = {"a/one": RuntimeError("no token"), "b/two": None, "c/three": {7}, "d/four": {8}}
        labels = {("c/three", 7): None, ("d/four", 8): {STATE_IN_PROGRESS}}

        def listing(repo):
            value = listings[repo]
            if isinstance(value, Exception):
                raise value
            return value

        with patch("consumer.poll.load_enabled_repos", return_value=list(listings)), \
                patch("consumer.poll.in_progress_issue_numbers", side_effect=listing), \
                patch("consumer.poll.current_issue_labels", side_effect=lambda r, n: labels[(r, n)]), \
                patch("consumer.implement.post_comment_on_issue"), \
                patch("consumer.transition.transition") as transition:
            poll.recover_leaked_claims()
        self.assertEqual([c.args[0] for c in transition.call_args_list], [Item("d/four", 8)])


class OwnerInputDeferralTest(unittest.TestCase):
    def test_pr_owner_input_section_lets_the_deferral_through(self):
        from consumer import dispatch

        with patch("consumer.dispatch.owner_input", side_effect=pool.RecordUnread("unread")):
            with self.assertRaises(pool.RecordUnread):
                dispatch.pr_owner_input_section(REPO, 5)
        with patch("consumer.dispatch.owner_input", side_effect=ValueError("other")):
            self.assertEqual(dispatch.pr_owner_input_section(REPO, 5), "")


class ClosureDeferralTest(unittest.TestCase):
    def test_the_closure_defers_when_predates_deploy_could_not_read(self):
        # closure.py's call site is inside _closure_check(), whose only `try` has a `finally`: the deferral is not
        # swallowed. Read from source so a handler added later around it is noticed.
        import inspect

        source = inspect.getsource(closure._closure_check)
        self.assertIn("if why is COULD_NOT_READ", source)
        self.assertNotIn("except Exception", source.split("if why is COULD_NOT_READ")[0].split("try:")[-1])


if __name__ == "__main__":
    unittest.main()
