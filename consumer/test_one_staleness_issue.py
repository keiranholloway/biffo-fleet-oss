"""One open core-staleness issue per instance repo, however many items need the upgrade at once."""

import json
import subprocess
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from consumer import merged_check
from consumer.extensions.biffo import core_upgrade, core_wait, template_routing
from consumer.reads import COULD_NOT_READ
from consumer.transition import Item

REPO = "example-owner/inst"
TITLE = "core staleness: inst is behind biffo-template"
TARGET = ("example-owner/biffo-template", 37)


def done(out="", code=0, err=""):
    return subprocess.CompletedProcess([], code, out, err)


class OneStalenessIssueTest(unittest.TestCase):
    """GitHub is faked at the gh calls: `listed` is what the search shows, `issues` what really exists."""

    def setUp(self):
        self.issues: dict[int, str] = {}  # number -> state
        self.listed: list[int] = []
        self.created: list[int] = []
        self.search_lags = True
        self.unreadable = False
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        for p in (
            patch.dict("os.environ", {"FLEET_STATE_DIR": state.name}),
            patch("consumer.extensions.biffo.core_upgrade.env_for", return_value={}),
            patch("consumer.just_filed.env_for", return_value={}),
            patch("consumer.extensions.biffo.core_upgrade.run_bounded", side_effect=self._list),
            patch("consumer.just_filed.run_bounded", side_effect=self._view),
            patch("consumer.waiting._gh", side_effect=self._create),
            patch("consumer.reads.sleep"),
        ):
            p.start()
            self.addCleanup(p.stop)

    def _list(self, args, **_):
        if self.unreadable:
            return done(code=1, err="HTTP 502")
        rows = [
            {"number": n, "title": TITLE, "author": {"login": "app/biffo-fleet"}}
            for n in self.listed
            if self.issues[n] == "open"
        ]
        time.sleep(0.02)  # the answer is already old: widens the gap between the lookup and the create
        return done(json.dumps(rows))

    def _view(self, args, **_):
        number = int(args[2].rsplit("/", 1)[1])
        return done(json.dumps({"state": self.issues[number], "title": TITLE}))

    def _create(self, repo, args):
        self.assertEqual(args[:2], ["issue", "create"])
        number = 100 + len(self.created)
        self.created.append(number)
        self.issues[number] = "open"
        if not self.search_lags:
            self.listed.append(number)
        return done(f"https://github.com/{repo}/issues/{number}\n")

    def test_concurrent_waits_create_one_issue_and_all_wait_on_it(self):
        for lags in (False, True):
            with self.subTest(search_lags=lags):
                self.search_lags = lags
                for n in self.issues:
                    self.issues[n] = "closed"
                before = len(self.created)
                waited: dict[int, list] = {}
                with (
                    patch("consumer.waiting.read_target", return_value={"state": "closed", "is_pr": False}),
                    patch(
                        "consumer.extensions.biffo.core_wait.core_wait_reason",
                        return_value=("needs core release core-v1.3.0", "core-v1.3.0"),
                    ),
                    patch("consumer.waiting.update_record", return_value=True),
                    patch("consumer.open_pr_dependency.list_open_prs", return_value=[]),
                    patch(
                        "consumer.waiting.wait_on",
                        side_effect=lambda item, targets, *a, w=waited, **k: w.__setitem__(item.number, targets),
                    ),
                    ThreadPoolExecutor(7) as pool,
                ):
                    list(pool.map(lambda n: core_wait._core_wait(Item(REPO, n), {}, [TARGET]), range(1, 8)))
                self.assertEqual(len(self.created) - before, 1)
                self.assertEqual(waited, {n: [(REPO, self.created[-1])] for n in range(1, 8)})

    def test_lookup_before_the_listing_shows_the_new_issue_files_no_second_one(self):
        first = core_wait._file_staleness_issue(REPO)
        self.assertEqual(core_upgrade.open_staleness_issue(REPO), first)
        self.assertEqual(core_wait._file_staleness_issue(REPO), first)
        self.assertEqual(self.created, [first])

    def test_an_open_listed_issue_is_reused(self):
        self.issues[5] = "open"
        self.listed.append(5)
        self.assertEqual(core_wait._file_staleness_issue(REPO), 5)
        self.assertEqual(self.created, [])

    def test_unreadable_lookup_files_nothing(self):
        self.unreadable = True
        self.assertIs(core_wait._file_staleness_issue(REPO), COULD_NOT_READ)
        self.assertEqual(self.created, [])

    def test_unreadable_read_of_the_filed_issue_files_nothing(self):
        core_wait._file_staleness_issue(REPO)
        with patch("consumer.just_filed.run_bounded", return_value=done(code=1, err="HTTP 502")):
            self.assertIs(core_wait._file_staleness_issue(REPO), COULD_NOT_READ)
        self.assertEqual(len(self.created), 1)

    def test_a_closed_issue_does_not_stop_a_new_one(self):
        first = core_wait._file_staleness_issue(REPO)
        self.issues[first] = "closed"
        second = core_wait._file_staleness_issue(REPO)
        self.assertNotEqual(first, second)
        self.assertEqual(self.created, [first, second])


class OtherFilingsTest(unittest.TestCase):
    """The same cause elsewhere: a routed biffo-template issue and a red-check issue."""

    def setUp(self):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        env = patch.dict("os.environ", {"FLEET_STATE_DIR": state.name})
        env.start()
        self.addCleanup(env.stop)

    def test_refused_prs_with_the_same_paths_file_one_template_issue_while_the_search_lags(self):
        tp = template_routing
        with (
            patch.object(tp, "load_manifest", return_value={}),
            patch.object(tp, "env_for", return_value={}),
            patch.object(tp, "split_paths", return_value=(["t/x"], [])),
            patch.object(tp, "warn_only_prefixes", return_value=[]),
            patch.object(tp, "_run", return_value=done("t/x\0")),
            patch.object(tp, "find_existing_issue", return_value=None),
            patch.object(tp, "find_issue_naming_paths", return_value=None),
            patch.object(tp, "file_cross_repo_issue", return_value=9) as file,
            patch.object(tp, "link_dependency", return_value=True) as linked,
            patch("consumer.just_filed.env_for", return_value={}),
            patch("consumer.just_filed.run_bounded", return_value=done(json.dumps({"state": "open"}))),
        ):
            for pr in (4, 5):
                tp.route_refused_pr(Path("."), REPO, pr, "t", "builder", "refused: template-owned t/x", "feature")
        self.assertEqual(file.call_count, 1)
        self.assertEqual(linked.call_count, 2)

    def test_two_merges_with_the_same_red_check_file_one_issue(self):
        filed = []

        def find(*_):
            found = bool(filed)
            time.sleep(0.02)
            return found

        with (
            patch.object(merged_check, "failed_check_details", return_value=[{"name": "lint"}]),
            patch.object(merged_check, "required_check_contexts", return_value=None),
            patch.object(merged_check, "find_open_tracking_issue", side_effect=find),
            patch.object(merged_check, "file_red_check_issue", side_effect=lambda *a: filed.append(a) or True),
            ThreadPoolExecutor(2) as pool,
        ):
            list(pool.map(lambda n: merged_check.check_merged_pr(REPO, n, "abc", "main"), (4, 5)))
        self.assertEqual(len(filed), 1)


if __name__ == "__main__":
    unittest.main()
