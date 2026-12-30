import os
import json
import subprocess
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from consumer import dispatch
from consumer.extensions.biffo import template_routing as tr

MANIFEST = {
    "templateOwned": ["_skeletons/", "core/"],
    "userOwned": ["core/local/", "app/"],
}
FAKE_ENV = {**os.environ, "GH_TOKEN": "x"}


def git(wd, *args):
    subprocess.run(["git", *args], cwd=wd, check=True, capture_output=True)


class ClassifyTest(unittest.TestCase):
    def test_template_prefix(self):
        self.assertEqual(tr.classify_path("_skeletons/a/uv.lock", MANIFEST), "template")

    def test_user_prefix(self):
        self.assertEqual(tr.classify_path("app/x.py", MANIFEST), "user")

    def test_longest_prefix_wins(self):
        self.assertEqual(tr.classify_path("core/local/x", MANIFEST), "user")
        self.assertEqual(tr.classify_path("core/x", MANIFEST), "template")

    def test_tie_goes_to_user(self):
        m = {"templateOwned": ["x/"], "userOwned": ["x/"]}
        self.assertEqual(tr.classify_path("x/a", m), "user")

    def test_glob_entry_matches_with_fnmatch(self):
        m = {"templateOwned": [".github/"], "userOwned": [".github/workflows/*.instance.yml"]}
        self.assertEqual(tr.classify_path(".github/workflows/x.instance.yml", m), "user")
        self.assertEqual(tr.classify_path(".github/workflows/ci.yml", m), "template")

    def test_unmatched_is_user(self):
        self.assertEqual(tr.classify_path("README.md", MANIFEST), "user")


class RouteTest(unittest.TestCase):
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
        (self.wd / "_skeletons").mkdir()
        (self.wd / "_skeletons/uv.lock").write_text("urllib3 2.7.0\n")
        (self.wd / "app").mkdir()
        (self.wd / "app/uv.lock").write_text("urllib3 2.7.0\n")
        git(self.wd, "add", "-A")
        git(self.wd, "commit", "-qm", "init")
        self.patches = [
            patch("consumer.extensions.biffo.template_routing.env_for", return_value=FAKE_ENV),
            patch("consumer.extensions.biffo.template_routing.find_existing_issue", return_value=None),
            patch("consumer.extensions.biffo.template_routing.link_dependency", return_value=True),
            patch("consumer.extensions.biffo.template_routing._fetch_template_head", return_value=False),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        dispatch.cleanup(self.wd)

    def _edit(self, rel):
        (self.wd / rel).write_text("urllib3 2.8.0\n")

    def _status(self):
        return subprocess.run(["git", "status", "--porcelain"], cwd=self.wd, capture_output=True, text=True).stdout

    @patch("consumer.extensions.biffo.template_routing.file_cross_repo_issue", return_value=42)
    def test_template_owned_hunk_files_cross_repo_and_links(self, file_issue):
        self._edit("_skeletons/uv.lock")
        with patch("consumer.extensions.biffo.template_routing.link_dependency", return_value=True) as link:
            res = tr.route_template_owned(self.wd, "o/inst", 7, "Bump")
        self.assertTrue(res.routed)
        self.assertEqual(res.template_issue, 42)
        self.assertEqual(res.user_paths, [])
        args = file_issue.call_args[0]
        self.assertEqual(args[:3], ("o/inst", 7, tr.TEMPLATE_REPO))
        self.assertIn("+urllib3 2.8.0", args[4])
        link.assert_called_once_with("o/inst", 7, 42)
        self.assertEqual(self._status(), "")  # reverted, nothing to commit

    @patch("consumer.extensions.biffo.template_routing.file_cross_repo_issue", return_value=42)
    def test_a_failed_fetch_is_said_in_the_filed_text(self, file_issue):
        self._edit("_skeletons/uv.lock")  # setUp's _fetch_template_head fails: the change could not be checked
        tr.route_template_owned(self.wd, "o/inst", 7, "Bump")
        self.assertIn("could not be checked", file_issue.call_args[0][4])

    @patch("consumer.extensions.biffo.template_routing.file_cross_repo_issue")
    def test_core_staleness_issue_skips_routing(self, file_issue):
        self._edit("_skeletons/uv.lock")
        res = tr.route_template_owned(self.wd, "o/inst", 7, "core staleness: inst is behind biffo-template")
        self.assertFalse(res.routed)
        self.assertEqual(res.error, "")
        file_issue.assert_not_called()
        self.assertIn("_skeletons/uv.lock", self._status())

    @patch("consumer.extensions.biffo.template_routing.file_cross_repo_issue")
    def test_user_owned_hunk_is_left_to_commit(self, file_issue):
        self._edit("app/uv.lock")
        res = tr.route_template_owned(self.wd, "o/inst", 7, "Bump")
        self.assertFalse(res.routed)
        self.assertEqual(res.user_paths, ["app/uv.lock"])
        file_issue.assert_not_called()
        self.assertIn("app/uv.lock", self._status())

    @patch("consumer.extensions.biffo.template_routing.file_cross_repo_issue", return_value=42)
    def test_mixed_diff_splits(self, file_issue):
        self._edit("_skeletons/uv.lock")
        self._edit("app/uv.lock")
        (self.wd / "_skeletons/new.txt").write_text("new\n")
        res = tr.route_template_owned(self.wd, "o/inst", 7, "Bump")
        self.assertTrue(res.routed)
        self.assertEqual(res.user_paths, ["app/uv.lock"])
        self.assertEqual(sorted(res.template_paths), ["_skeletons/new.txt", "_skeletons/uv.lock"])
        self.assertEqual((self.wd / "_skeletons/uv.lock").read_text(), "urllib3 2.7.0\n")
        self.assertFalse((self.wd / "_skeletons/new.txt").exists())
        self.assertEqual((self.wd / "app/uv.lock").read_text(), "urllib3 2.8.0\n")
        self.assertIn("app/uv.lock", self._status())
        self.assertNotIn("_skeletons", self._status())

    @patch("consumer.extensions.biffo.template_routing.file_cross_repo_issue", return_value=None)
    def test_filing_failure_reports_error_and_keeps_tree(self, _f):
        self._edit("_skeletons/uv.lock")
        res = tr.route_template_owned(self.wd, "o/inst", 7, "Bump")
        self.assertFalse(res.routed)
        self.assertIn("filing", res.error)
        self.assertIn("_skeletons/uv.lock", self._status())

    @patch("consumer.extensions.biffo.template_routing.find_existing_issue", return_value=9)
    @patch("consumer.extensions.biffo.template_routing.file_cross_repo_issue")
    def test_existing_upstream_issue_is_reused(self, file_issue, _find):
        self._edit("_skeletons/uv.lock")
        res = tr.route_template_owned(self.wd, "o/inst", 7, "Bump")
        self.assertEqual(res.template_issue, 9)
        file_issue.assert_not_called()

    @patch("consumer.extensions.biffo.template_routing.file_cross_repo_issue")
    def test_warn_only_path_is_committed_in_the_instance(self, file_issue):
        (self.wd / "biffo.divergence.json").write_text(json.dumps({"warnOnly": ["_skeletons/"]}))
        git(self.wd, "add", "-A")
        git(self.wd, "commit", "-qm", "div")
        self._edit("_skeletons/uv.lock")
        res = tr.route_template_owned(self.wd, "o/inst", 7, "Bump")
        self.assertFalse(res.routed)
        self.assertEqual(res.user_paths, ["_skeletons/uv.lock"])
        file_issue.assert_not_called()
        self.assertIn("_skeletons/uv.lock", self._status())

    @patch("consumer.extensions.biffo.template_routing.file_cross_repo_issue")
    def test_warn_only_objects_from_a_real_divergence_file(self, file_issue):
        real = {"warnOnly": [
            {"prefix": "services/api/src/api/dependencies.py", "reason": "core tenancy", "upstream": "example-platform#1500"},
            {"prefix": "services/api/src/api/routing/", "reason": "x", "upstream": "y"},
            "legacy/"]}
        (self.wd / "core-manifest.json").write_text(json.dumps(
            {"templateOwned": ["services/"], "userOwned": ["app/"]}))
        (self.wd / "biffo.divergence.json").write_text(json.dumps(real))
        dep = self.wd / "services/api/src/api/dependencies.py"
        dep.parent.mkdir(parents=True)
        dep.write_text("a\n")
        git(self.wd, "add", "-A")
        git(self.wd, "commit", "-qm", "div")
        dep.write_text("b\n")
        res = tr.route_template_owned(self.wd, "o/inst", 7, "Bump")
        self.assertFalse(res.routed)
        self.assertEqual(res.user_paths, ["services/api/src/api/dependencies.py"])
        file_issue.assert_not_called()
        self.assertEqual(tr.warn_only_prefixes(self.wd)[-1], "legacy/")

    def _template_tree(self, files):
        """A local bare-ish 'template' whose HEAD tree is `files`; _fetch_template_head points FETCH_HEAD at it."""
        tpl = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tpl, True)
        git(tpl, "init", "-q")
        git(tpl, "config", "user.email", "t@t")
        git(tpl, "config", "user.name", "t")
        for rel, text in files.items():
            (tpl / rel).parent.mkdir(parents=True, exist_ok=True)
            (tpl / rel).write_text(text)
        git(tpl, "add", "-A")
        git(tpl, "commit", "-qm", "t")

        def fetch(workdir, env):
            subprocess.run(["git", "fetch", "-q", "--depth", "1", str(tpl), "HEAD"], cwd=workdir, check=True,
                           capture_output=True)
            return True
        return patch("consumer.extensions.biffo.template_routing._fetch_template_head", side_effect=fetch)

    @patch("consumer.extensions.biffo.template_routing.file_cross_repo_issue")
    def test_new_file_the_template_does_not_ship_errors_naming_user_owned_location(self, file_issue):
        (self.wd / "_skeletons/new_test.py").write_text("x\n")
        with self._template_tree({"_skeletons/uv.lock": "urllib3 2.7.0\n"}):
            res = tr.route_template_owned(self.wd, "o/inst", 7, "t")
        self.assertIn("_skeletons/new_test.py", res.error)
        self.assertIn("userOwned", res.error)
        self.assertIn("services/api/tests/instance/", res.error)
        file_issue.assert_not_called()

    @patch("consumer.extensions.biffo.template_routing.file_cross_repo_issue")
    def test_hunk_that_does_not_apply_to_template_errors(self, file_issue):
        self._edit("_skeletons/uv.lock")
        with self._template_tree({"_skeletons/uv.lock": "something else entirely\n"}):
            res = tr.route_template_owned(self.wd, "o/inst", 7, "t")
        self.assertIn("does not apply", res.error)
        self.assertIn("_skeletons/uv.lock", res.error)
        file_issue.assert_not_called()

    @patch("consumer.extensions.biffo.template_routing.file_cross_repo_issue", return_value=42)
    def test_hunk_that_applies_is_still_routed(self, file_issue):
        self._edit("_skeletons/uv.lock")
        with self._template_tree({"_skeletons/uv.lock": "urllib3 2.7.0\n"}):
            res = tr.route_template_owned(self.wd, "o/inst", 7, "t")
        self.assertEqual(res.error, "")
        self.assertTrue(res.routed)
        file_issue.assert_called_once()

    def test_no_manifest_is_noop(self):
        (self.wd / "core-manifest.json").unlink()
        self._edit("_skeletons/uv.lock")
        self.assertFalse(tr.route_template_owned(self.wd, "o/inst", 7, "t").routed)


class FindExistingTest(unittest.TestCase):
    def _find(self, items):
        rows = [{**i, "author": {"login": "app/biffo-fleet"}} for i in items]
        out = subprocess.CompletedProcess([], 0, json.dumps(rows), "")
        with patch("consumer.extensions.biffo.template_routing._run", return_value=out) as run, \
                patch("consumer.extensions.biffo.template_routing.env_for", return_value=FAKE_ENV):
            n = tr.find_existing_issue("o/r", 7)
        self.assertIn("all", run.call_args[0][0])
        return n

    def test_reuses_closed_issue(self):
        self.assertEqual(self._find([{"number": 3, "state": "CLOSED", "body": tr.marker("o/r", 7)}]), 3)

    def test_prefers_open_over_newer_closed(self):
        self.assertEqual(self._find([{"number": 9, "state": "CLOSED", "body": tr.marker("o/r", 7)},
                                     {"number": 4, "state": "OPEN", "body": tr.marker("o/r", 7)}]), 4)

    def test_ignores_other_markers(self):
        self.assertIsNone(self._find([{"number": 3, "state": "CLOSED", "body": tr.marker("o/r", 70)}]))


class BounceTest(unittest.TestCase):
    BODY = "<!-- fleet-template-routing: o/inst#7 -->\nbody"

    def test_releases_source_before_closing_and_clears_wait(self):
        calls = []
        with patch("consumer.extensions.biffo.template_routing.env_for", return_value=FAKE_ENV), \
                patch("consumer.issue_state.current_issue_view", return_value=(False, {"waiting"})), \
                patch("consumer.waiting._clear", side_effect=lambda i: calls.append(("clear", i.number))), \
                patch("consumer.transition.transition",
                      side_effect=lambda i, st, *a: calls.append(("ready" if st == "ready" else "closed", i.number, st)) or True), \
                patch("consumer.extensions.biffo.template_routing._run",
                      side_effect=lambda args, **k: calls.append(tuple(args[:3])) or subprocess.CompletedProcess(args, 0, "", "")):
            tr.bounce(2399, self.BODY, "ask", "why")
        self.assertEqual(calls[0], ("clear", 7))
        self.assertEqual(calls[1], ("ready", 7, "ready"))
        self.assertEqual(calls[2], ("gh", "issue", "comment"))
        self.assertEqual(calls[3], ("gh", "issue", "comment"))
        # closed through transition() (clears state labels), never a raw `gh issue close`
        self.assertEqual(calls[4], ("closed", 2399, "closed"))
        self.assertNotIn(("gh", "issue", "close"), calls)



if __name__ == "__main__":
    unittest.main()
