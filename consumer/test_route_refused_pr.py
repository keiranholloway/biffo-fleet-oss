"""A builder's or rebaser's commit refused by the template-ownership guard is routed upstream
(template_routing.route_refused_pr), not sent to needs-human."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from consumer import build, dispatch, rebase
from consumer.extensions.biffo import template_routing as tr
from consumer.transition import Item

MANIFEST = {"templateOwned": ["infra/environments/dev/tests/"], "userOwned": ["app/"]}
FAKE_ENV = {**os.environ, "GH_TOKEN": "x"}
REFUSAL = "git commit failed: ✗ This change edits template-owned paths: infra/environments/dev/tests/knob_defaults/vars/a.tf"
TPATH = "infra/environments/dev/tests/knob_defaults/vars/a.tf"


def git(wd, *args):
    subprocess.run(["git", *args], cwd=wd, check=True, capture_output=True)


class Base(unittest.TestCase):
    def setUp(self):
        filed = patch("consumer.just_filed.record")  # one test's filing is not the next one's
        filed.start()
        self.addCleanup(filed.stop)
        self.wd = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.wd, True)
        git(self.wd, "init", "-q")
        git(self.wd, "config", "user.email", "t@t")
        git(self.wd, "config", "user.name", "t")
        (self.wd / "core-manifest.json").write_text(json.dumps(MANIFEST))
        (self.wd / "app").mkdir()
        (self.wd / "app/x.py").write_text("1\n")
        git(self.wd, "add", "-A")
        git(self.wd, "commit", "-qm", "init")
        git(self.wd, "update-ref", "refs/remotes/origin/feat", "HEAD")
        for p in (patch("consumer.extensions.biffo.template_routing.env_for", return_value=FAKE_ENV),
                  patch("consumer.extensions.biffo.template_routing.find_existing_issue", return_value=None),
                  patch("consumer.extensions.biffo.template_routing.find_issue_naming_paths", return_value=None),
                  patch("consumer.waiting.is_met", return_value=False),
                  patch("consumer.extensions.biffo.template_routing._run", wraps=tr._run)):
            p.start()
            self.addCleanup(p.stop)

    def edit(self, rel):
        f = self.wd / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("changed\n")


class RouteRefusedPrTest(Base):
    def test_files_issue_with_patch_and_log_and_waits_as_pr(self):
        self.edit(TPATH)
        with patch("consumer.extensions.biffo.template_routing.file_cross_repo_issue", return_value=33) as filed, \
                patch("consumer.extensions.biffo.template_routing.link_dependency", return_value=True) as link:
            out = tr.route_refused_pr(self.wd, "o/r", 5, "t", "builder", REFUSAL, "feat", context="FAILED check log")
        self.assertIn("biffo-template#33", out)
        body = filed.call_args.args[4]
        self.assertIn(TPATH, body)
        self.assertIn("+changed", body)
        self.assertIn("FAILED check log", body)
        self.assertIn("fleet-template-routing-pr: o/r#5", body)
        link.assert_called_once_with("o/r", 5, 33, kind="pr", step="builder")

    def test_existing_issue_is_linked_not_filed(self):
        self.edit(TPATH)
        with patch("consumer.extensions.biffo.template_routing.find_existing_issue", return_value=9), \
                patch("consumer.extensions.biffo.template_routing.file_cross_repo_issue") as filed, \
                patch("consumer.extensions.biffo.template_routing.link_dependency", return_value=True) as link:
            out = tr.route_refused_pr(self.wd, "o/r", 5, "t", "builder", REFUSAL, "feat")
        filed.assert_not_called()
        self.assertIn("#9", out)
        self.assertEqual(link.call_args.args[2], 9)

    def test_refusal_naming_no_template_path_is_not_routed(self):
        self.edit("app/x.py")
        with patch("consumer.extensions.biffo.template_routing.file_cross_repo_issue") as filed:
            out = tr.route_refused_pr(self.wd, "o/r", 5, "t", "builder", REFUSAL, "feat")
        self.assertIsNone(out)
        filed.assert_not_called()

    def test_other_refusal_is_not_routed(self):
        self.edit(TPATH)
        with patch("consumer.extensions.biffo.template_routing.file_cross_repo_issue") as filed:
            out = tr.route_refused_pr(self.wd, "o/r", 5, "t", "builder", "git commit failed: commitlint", "feat")
        self.assertIsNone(out)
        filed.assert_not_called()

    def test_filing_failure_is_not_routed(self):
        self.edit(TPATH)
        with patch("consumer.extensions.biffo.template_routing.file_cross_repo_issue", return_value=None):
            self.assertIsNone(tr.route_refused_pr(self.wd, "o/r", 5, "t", "builder", REFUSAL, "feat"))

    def test_pr_wait_is_recorded_on_the_pr(self):
        with patch("consumer.waiting.wait_on", return_value=True) as wait:
            self.assertTrue(tr.link_dependency("o/r", 5, 33, kind="pr", step="builder"))
        self.assertEqual(wait.call_args.args[0], Item("o/r", 5, "pr"))
        self.assertEqual(wait.call_args.args[1], ["example-owner/biffo-template#33"])


class BuilderTest(Base):
    def _fix(self, reason):
        self.edit(TPATH if "template" in reason else "app/x.py")
        with patch("consumer.build.update_from_base"), patch("consumer.build.checkout_pr_branch", return_value=self.wd), \
                patch("consumer.build.write_dispatch_status"), patch("consumer.build.install_dependencies", return_value=""), \
                patch("consumer.build.pr_owner_input_section", return_value=""), \
                patch("consumer.build.cleanup"), patch("consumer.build.env_for", return_value=FAKE_ENV), \
                patch("consumer.build.run_fix", return_value=("FIXED", "done")), \
                patch("consumer.build.commit_and_push", return_value=(False, reason)):
            with patch("consumer.build.apply_route") as route:
                out = build.fix_broken_pr("o/r", 5, "feat", "t", "findings: check X failed")
        return out, route

    def test_template_refusal_files_and_waits_with_builder_next(self):
        with patch("consumer.extensions.biffo.template_routing.file_cross_repo_issue", return_value=52) as filed, \
                patch("consumer.waiting.wait_on", return_value=True) as wait:
            out, route = self._fix(REFUSAL)
        filed.assert_called_once()
        self.assertIn("findings: check X failed", filed.call_args.args[4])
        self.assertEqual(wait.call_args.args[0], Item("o/r", 5, "pr"))
        self.assertEqual(wait.call_args.args[1], ["example-owner/biffo-template#52"])
        self.assertEqual(wait.call_args.args[2], "Waiting on an upstream template change")
        route.assert_not_called()  # no COULD_NOT_FIX
        self.assertIn("biffo-template#52", out)

    def test_refusal_without_template_path_still_needs_human(self):
        with patch("consumer.extensions.biffo.template_routing.file_cross_repo_issue") as filed, patch("consumer.waiting.wait_on") as wait:
            out, route = self._fix("git commit failed: lint")
        filed.assert_not_called()
        wait.assert_not_called()
        self.assertEqual(route.call_args.args[:2], ("builder", "COULD_NOT_FIX"))

    def test_routing_failure_still_needs_human(self):
        with patch("consumer.extensions.biffo.template_routing.file_cross_repo_issue", return_value=None):
            out, route = self._fix(REFUSAL)
        self.assertEqual(route.call_args.args[:2], ("builder", "COULD_NOT_FIX"))


class RebaserTest(Base):
    def _resolve(self, reason):
        self.edit(TPATH if "template" in reason else "app/x.py")
        with patch("consumer.rebase.checkout_and_start_merge", return_value=(self.wd, True)), \
                patch("consumer.rebase.list_conflicted_files", return_value=["app/x.py"]), \
                patch("consumer.rebase.install_dependencies", return_value=""), \
                patch("consumer.rebase.pr_owner_input_section", return_value=""), \
                patch("consumer.rebase.cleanup"), patch("consumer.rebase.env_for", return_value=FAKE_ENV), \
                patch("consumer.rebase.run_rebase", return_value=("RESOLVED", "ok")), \
                patch("consumer.rebase.finish_merge_and_push", return_value=(False, reason)), \
                patch("consumer.rebase.apply_route") as route:
            out = rebase.resolve_conflict("o/r", 5, "feat", "dev", "t")
        return out, route

    def test_template_refusal_files_and_waits_with_rebaser_next(self):
        with patch("consumer.extensions.biffo.template_routing.file_cross_repo_issue", return_value=53) as filed, \
                patch("consumer.waiting.wait_on", return_value=True) as wait:
            out, route = self._resolve(REFUSAL)
        filed.assert_called_once()
        self.assertEqual(wait.call_args.args[0], Item("o/r", 5, "pr"))
        self.assertEqual(wait.call_args.args[1], ["example-owner/biffo-template#53"])
        route.assert_not_called()
        self.assertIn("biffo-template#53", out)

    def test_refusal_without_template_path_still_needs_human(self):
        with patch("consumer.extensions.biffo.template_routing.file_cross_repo_issue") as filed, \
                patch("consumer.rebase._could_not_resolve") as fail:
            out, _ = self._resolve("git commit failed: lint")
        filed.assert_not_called()
        fail.assert_called_once()
        self.assertIn("needs-human", out)


if __name__ == "__main__":
    unittest.main()
