"""A stuck core-upgrade PR is superseded by an upgrade to the latest release, never repaired in place or waited on."""
import json
import unittest
from unittest.mock import MagicMock, patch

from consumer import waiting
from consumer.extensions.biffo import core_upgrade, template_routing as tr
from consumer.transition import Item

BP = "example-owner/biffo-platform"
OLD = {"number": 322, "headRefName": "biffo/core-upgrade-0.401.0-to-0.404.0", "labels": []}
LATEST = {"number": 330, "headRefName": "biffo/core-upgrade-0.401.0-to-0.407.0", "labels": []}


def done(out="", code=0):
    return MagicMock(returncode=code, stdout=out, stderr="")


def run_bounded(closed):
    def fake(args, **kw):
        if args[:3] == ["gh", "pr", "close"]:
            closed.append(args)
        if args[:2] == ["gh", "api"]:
            return done("refs/tags/core-v0.404.0\nrefs/tags/core-v0.407.0\nrefs/tags/core-v0.406.0\n")
        return done()
    return fake


class SupersedeTest(unittest.TestCase):
    def supersede(self, pr, failed=(), required=("Terraform Validate & Security",), rec=None, only=None):
        closed = []
        with patch("consumer.extensions.biffo.core_upgrade.list_open_prs", return_value=[pr]), \
                patch("consumer.extensions.biffo.core_upgrade.run_bounded", side_effect=run_bounded(closed)), \
                patch("consumer.extensions.biffo.core_upgrade.env_for", return_value={}), \
                patch("consumer.decide.failed_check_details", return_value=[{"name": n} for n in failed]), \
                patch("consumer.decide.base_branch_name", return_value="dev"), \
                patch("consumer.decide.required_check_contexts", return_value=set(required)), \
                patch("consumer.waiting.find_record", return_value=(1, rec)), \
                patch("consumer.extensions.biffo.core_upgrade.open_staleness_issue", return_value=320), \
                patch("consumer.waiting.recheck") as recheck:
            out = core_upgrade.supersede_stuck_upgrade(BP, only)
        return out, closed, recheck

    def test_failed_required_check_alone_is_not_superseded(self):
        out, closed, _ = self.supersede(OLD, failed=["Terraform Validate & Security"])
        self.assertIsNone(out)
        self.assertEqual(closed, [])

    def test_needs_human_with_failed_check_is_closed_and_rechecks_staleness(self):
        pr = {**OLD, "labels": [{"name": "needs-human"}]}
        out, closed, recheck = self.supersede(pr, failed=["Terraform Validate & Security"])
        self.assertEqual(out, 322)
        self.assertIn("core-v0.407.0", " ".join(closed[0]))
        recheck.assert_called_once_with(Item(BP, 320))

    def test_needs_human_on_older_release_is_closed(self):
        out, *_ = self.supersede({**OLD, "labels": [{"name": "needs-human"}]})
        self.assertEqual(out, 322)

    def test_waiting_on_a_template_change_is_closed(self):
        pr = {**OLD, "labels": [{"name": "waiting"}]}
        out, *_ = self.supersede(pr, rec={"targets": [("example-owner/biffo-template", 2492)]})
        self.assertEqual(out, 322)

    def test_latest_release_is_not_superseded(self):
        out, closed, _ = self.supersede(LATEST, failed=["Terraform Validate & Security"])
        self.assertIsNone(out)
        self.assertEqual(closed, [])

    def test_passing_or_pending_or_non_required_failure_is_not_superseded(self):
        self.assertIsNone(self.supersede(OLD)[0])
        self.assertIsNone(self.supersede(OLD, failed=["lint"])[0])
        self.assertIsNone(self.supersede({**OLD, "labels": [{"name": "waiting"}]},
                                         rec={"targets": [(BP, 400)]})[0])

    def test_wait_on_open_upgrade_pr_supersedes_and_lets_the_run_proceed(self):
        with patch("consumer.extensions.biffo.core_upgrade.list_open_prs", return_value=[OLD]), \
                patch("consumer.extensions.biffo.core_upgrade.supersede_stuck_upgrade", return_value=322), \
                patch("consumer.extensions.biffo.core_upgrade.depend_on_open_pr") as dep:
            self.assertIsNone(core_upgrade.wait_on_open_upgrade_pr(BP, 320))
        dep.assert_not_called()

    def test_wait_on_open_upgrade_pr_still_waits_when_not_stuck(self):
        with patch("consumer.extensions.biffo.core_upgrade.list_open_prs", return_value=[LATEST]), \
                patch("consumer.extensions.biffo.core_upgrade.supersede_stuck_upgrade", return_value=None), \
                patch("consumer.extensions.biffo.core_upgrade.depend_on_open_pr", return_value=True) as dep:
            out = core_upgrade.wait_on_open_upgrade_pr(BP, 320)
        self.assertIn("#330", out)
        self.assertEqual(dep.call_args.args[:3], (BP, 320, 330))

    def test_implement_runs_the_upgrade_after_superseding(self):
        """The superseded PR is closed, then implement_issue's run_upgrade runs and the issue waits on the new PR."""
        from consumer import implement

        title = "core staleness: biffo-platform is behind biffo-template"
        with patch("consumer.extensions.biffo.core_upgrade.list_open_prs", return_value=[OLD]), \
                patch("consumer.extensions.biffo.core_upgrade.supersede_stuck_upgrade", return_value=322), \
                patch("consumer.implement.route_to_open_pr", return_value=None), \
                patch("consumer.implement.checkout_new_branch", return_value=("/nonexistent", "b")) as checkout, \
                patch("consumer.implement.install_dependencies", side_effect=RuntimeError("stop")):
            with self.assertRaises(RuntimeError):
                implement.implement_issue(BP, 320, title, "", "dev")
        checkout.assert_called_once()  # not blocked on the stuck PR: the run went on to the upgrade


class StalenessWaitTest(unittest.TestCase):
    def test_recheck_supersedes_the_waited_pr_and_releases(self):
        item = Item(BP, 320)
        rec = {"targets": [(BP, 322)], "reason": waiting.OPEN_PR_REASON}
        with patch("consumer.waiting.current_issue_view", return_value=(False, {"waiting"})), \
                patch("consumer.waiting.find_record", return_value=(1, rec)), \
                patch("consumer.waiting.is_met", return_value=False), \
                patch("consumer.waiting._gh_json", return_value={"title": "core staleness: biffo-platform is behind biffo-template"}), \
                patch("consumer.waiting._read", return_value={"title": "core staleness: biffo-platform is behind biffo-template"}), \
                patch("consumer.extensions.biffo.core_upgrade.supersede_stuck_upgrade", return_value=322) as sup, \
                patch("consumer.waiting.enter_stateless"), patch("consumer.extensions.biffo.core_wait._core_wait", return_value=""), \
                patch("consumer.waiting._unreadable_wait", return_value=None), \
                patch("consumer.waiting.transition", return_value=True) as trans, \
                patch("consumer.waiting._clear"), patch("consumer.waiting.log"):
            out = waiting.recheck(item)
        sup.assert_called_once_with(BP, {322})
        self.assertEqual(out, "released to ready")
        self.assertEqual(trans.call_args.args[1], "ready")


class StalenessPostMergeClosedUnmergedTest(unittest.TestCase):
    def test_post_merge_record_with_both_upgrade_prs_closed_unmerged_is_released_to_ready(self):
        item = Item(BP, 320)
        rec = {"targets": [(BP, 321), (BP, 322)], "reason": waiting.POST_MERGE_REASON}

        def gh(repo, args):
            if args[0] == "issue":
                return {"title": "core staleness: biffo-platform is behind biffo-template"}
            n = int(args[1].rsplit("/", 1)[-1])
            if "/issues/" in args[1]:
                return {"number": n, "state": "closed", "pull_request": {"url": "x"}}
            return {"number": n, "state": "closed", "merged_at": None}

        with patch("consumer.waiting.current_issue_view", return_value=(False, {"waiting"})), \
                patch("consumer.waiting.find_record", return_value=(1, rec)), \
                patch("consumer.waiting.is_met", return_value=True), \
                patch("consumer.waiting._gh_json", side_effect=gh), \
                patch("consumer.waiting.enter_stateless"), patch("consumer.extensions.biffo.core_wait._core_wait", return_value=""), \
                patch("consumer.waiting._unreadable_wait", return_value=None), \
                patch("consumer.escalate.fail", return_value=True) as fail, \
                patch("consumer.waiting.transition", return_value=True) as trans, \
                patch("consumer.waiting._clear"), patch("consumer.waiting.log"):
            out = waiting.recheck(item)
        fail.assert_not_called()
        self.assertEqual(trans.call_args.args[1], "ready")
        self.assertIn("ready", out)


class UpgradePrTemplateRefusalTest(unittest.TestCase):
    def test_staleness_issue_waits_and_the_pr_records_no_wait(self):
        with patch("consumer.extensions.biffo.core_upgrade.open_staleness_issue", return_value=320), \
                patch("consumer.waiting.wait_on", return_value=True) as wait:
            stale = core_upgrade.wait_staleness_on_template_fix(BP, 35)
        self.assertEqual(stale, 320)
        self.assertEqual(wait.call_args.args[0], Item(BP, 320))
        self.assertEqual(wait.call_args.args[1], [f"{tr.TEMPLATE_REPO}#35"])

    def test_route_refused_pr_on_an_upgrade_branch_never_waits_the_pr_on_staleness(self):
        import json as _json
        import shutil
        import subprocess
        import tempfile
        from pathlib import Path

        wd = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, wd, True)
        def g(*a):
            subprocess.run(["git", *a], cwd=wd, check=True, capture_output=True)
        g("init", "-q"); g("config", "user.email", "t@t"); g("config", "user.name", "t")
        (wd / "core-manifest.json").write_text(_json.dumps({"templateOwned": ["infra/"], "userOwned": ["app/"]}))
        g("add", "-A"); g("commit", "-qm", "i"); g("update-ref", "refs/remotes/origin/biffo/core-upgrade-0.401.0-to-0.404.0", "HEAD")
        (wd / "infra").mkdir()
        (wd / "infra/a.tf").write_text("x\n")
        refusal = "✗ This change edits template-owned paths. infra/a.tf"
        with patch("consumer.extensions.biffo.template_routing.env_for", return_value={}), \
                patch("consumer.extensions.biffo.template_routing.find_existing_issue", return_value=None), \
                patch("consumer.extensions.biffo.template_routing.find_issue_naming_paths", return_value=None), \
                patch("consumer.extensions.biffo.template_routing.file_cross_repo_issue", return_value=2492), \
                patch("consumer.extensions.biffo.template_routing.link_dependency") as link, \
                patch("consumer.extensions.biffo.core_upgrade.wait_staleness_on_template_fix", return_value=320) as stale, \
                patch("consumer.escalate.fail", return_value=True) as fail:
            out = tr.route_refused_pr(wd, BP, 322, "t", "builder", refusal, "biffo/core-upgrade-0.401.0-to-0.404.0")
        self.assertIn("staleness issue #320", out)
        stale.assert_called_once_with(BP, 2492)
        link.assert_not_called()  # no wait from the PR to anything
        self.assertEqual(fail.call_args.args[0], Item(BP, 322, "pr"))


class DuplicateTemplateIssueTest(unittest.TestCase):
    PATH = "infra/environments/dev/tests/knob_defaults/vars/core-api-variables.core.tf"

    def test_open_issue_naming_the_path_is_linked_not_refiled(self):
        rows = [{"number": 36, "author": {"login": "app/biffo-fleet"}, "state": "OPEN", "closedAt": None, "body": f"symlink `{self.PATH}` dropped"},
                {"number": 99, "author": {"login": "app/biffo-fleet"}, "state": "OPEN", "closedAt": None, "body": "unrelated"}]
        with patch("consumer.extensions.biffo.template_routing.env_for", return_value={}), \
                patch("consumer.extensions.biffo.template_routing._run", return_value=done(json.dumps(rows))):
            self.assertEqual(tr.find_issue_naming_paths([self.PATH]), 36)

    def test_recently_closed_issue_with_a_released_fix_is_reused(self):
        from datetime import datetime, timedelta, timezone

        now = datetime.now(timezone.utc)
        rows = [{"number": 2400, "author": {"login": "app/biffo-fleet"}, "state": "CLOSED", "closedAt": (now - timedelta(days=2)).isoformat(), "body": self.PATH},
                {"number": 2300, "author": {"login": "app/biffo-fleet"}, "state": "CLOSED", "closedAt": (now - timedelta(days=20)).isoformat(), "body": self.PATH}]
        with patch("consumer.extensions.biffo.template_routing.env_for", return_value={}), \
                patch("consumer.extensions.biffo.template_routing._run", return_value=done(json.dumps(rows))), \
                patch("consumer.waiting.read_target", return_value={"state": "closed", "is_pr": False, "labels": []}), \
                patch("consumer.extensions.biffo.core_wait._template_commits", return_value=["abc"]), \
                patch("consumer.extensions.biffo.core_wait._first_release_containing", return_value="core-v0.406.0"):
            self.assertEqual(tr.find_issue_naming_paths([self.PATH]), 2400)

    def test_route_refused_pr_links_the_existing_issue_and_files_nothing(self):
        import shutil
        import subprocess
        import tempfile
        from pathlib import Path

        wd = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, wd, True)
        def g(*a):
            subprocess.run(["git", *a], cwd=wd, check=True, capture_output=True)
        g("init", "-q"); g("config", "user.email", "t@t"); g("config", "user.name", "t")
        (wd / "core-manifest.json").write_text(json.dumps({"templateOwned": ["infra/"], "userOwned": ["app/"]}))
        g("add", "-A"); g("commit", "-qm", "i"); g("update-ref", "refs/remotes/origin/feat", "HEAD")
        (wd / "infra").mkdir()
        (wd / "infra/a.tf").write_text("x\n")
        with patch("consumer.extensions.biffo.template_routing.env_for", return_value={}), \
                patch("consumer.extensions.biffo.template_routing.find_existing_issue", return_value=None), \
                patch("consumer.extensions.biffo.template_routing.find_issue_naming_paths", return_value=36), \
                patch("consumer.extensions.biffo.template_routing.file_cross_repo_issue") as filed, \
                patch("consumer.extensions.biffo.template_routing.link_dependency", return_value=True) as link:
            out = tr.route_refused_pr(wd, BP, 5, "t", "builder", "template-owned: infra/a.tf", "feat")
        filed.assert_not_called()
        self.assertEqual(link.call_args.args[:3], (BP, 5, 36))
        self.assertIn("#36", out)


if __name__ == "__main__":
    unittest.main()
