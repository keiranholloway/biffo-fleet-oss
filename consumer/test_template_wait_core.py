"""A wait from an instance on a closed biffo-template change is met only once the instance's core contains it.

An instance item waited on a template item; when that closed its implementer ran on a core
that lacked the change and ended RETRIES_EXHAUSTED. The merge commit must be an ancestor of `core-v<version>`, the
version in the instance's biffo.core.json."""
import subprocess
import unittest
from unittest.mock import patch

from consumer import waiting
from consumer.extensions.biffo import core_wait
from consumer.test_waiting import REPO, FakeGitHub
from consumer.transition import Item

TEMPLATE = ("example-owner/biffo-template", 37)
TAGS = ["core-v1.1.0", "core-v1.2.0", "core-v1.3.0"]
SHA = "abc1234"


def _contains(containing):
    return lambda repo, sha, tag: TAGS.index(tag) >= TAGS.index(containing) if containing else False


def _patches(version, containing, upgrade=None):
    return [
        patch("consumer.extensions.biffo.core_wait._core_version", return_value=version),
        patch("consumer.extensions.biffo.core_wait._template_commits", return_value=[SHA]),
        patch("consumer.extensions.biffo.core_wait._tag_contains", side_effect=_contains(containing)),
        patch("consumer.extensions.biffo.core_wait._first_release_containing", return_value=containing),
        patch("consumer.extensions.biffo.core_wait._core_upgrade_target", return_value=upgrade),
        patch("consumer.extensions.biffo.core_wait._file_staleness_issue", return_value=9),
        patch("consumer.waiting.update_record", return_value=True),
    ]


class TemplateWaitNeedsCoreTest(unittest.TestCase):
    def _gh(self):
        return FakeGitHub({(REPO, 1): {"labels": ["waiting"], "targets": [TEMPLATE], "reason": "why"},
                           TEMPLATE: {"state": "closed", "is_pr": False},
                           (REPO, 9): {}})

    def test_closed_template_issue_not_in_core_stays_waiting_and_names_the_release(self):
        with self._gh() as gh:
            for p in _patches("1.1.0", "core-v1.3.0"):
                p.start()
            outcome = waiting.recheck(Item(REPO, 1))
            self.assertFalse(waiting.is_met(TEMPLATE, REPO))
            self.assertIn("example-owner/biffo-template#37", waiting.open_waits(Item(REPO, 1)))
        self.assertIn("still waiting", outcome)
        self.assertIn("core-v1.3.0", outcome)
        self.assertNotIn((REPO, 1, "ready"), gh.transitions)
        # the release exists and no upgrade is open: one is made sure of, and the item waits on it too
        self.assertIn((REPO, 9), gh.issues[(REPO, 1)]["targets"])

    def test_no_release_contains_the_change_says_so_and_files_no_upgrade(self):
        with self._gh() as gh:
            for p in _patches("1.1.0", None):
                p.start()
            outcome = waiting.recheck(Item(REPO, 1))
        self.assertIn("no core release contains", outcome)
        self.assertEqual(gh.issues[(REPO, 1)]["targets"], [TEMPLATE])

    def test_open_upgrade_is_not_duplicated(self):
        with self._gh() as gh:
            for p in _patches("1.1.0", "core-v1.3.0", upgrade=(REPO, 9)):
                p.start()
            with patch("consumer.extensions.biffo.core_wait._file_staleness_issue") as filed:
                waiting.recheck(Item(REPO, 1))
        filed.assert_not_called()
        self.assertIn((REPO, 9), gh.issues[(REPO, 1)]["targets"])

    def test_released_once_the_instances_core_contains_the_commit(self):
        with self._gh() as gh:
            for p in _patches("1.3.0", "core-v1.3.0"):
                p.start()
            self.assertTrue(waiting.is_met(TEMPLATE, REPO))
            outcome = waiting.recheck(Item(REPO, 1))
        self.assertEqual(outcome, "released to ready")
        self.assertIn((REPO, 1, "ready"), gh.transitions)

    def test_a_repo_with_no_core_file_is_not_gated(self):
        with FakeGitHub({TEMPLATE: {"state": "closed"}}):
            with patch("consumer.extensions.biffo.core_wait._core_version", return_value=waiting.NOT_FOUND):
                self.assertTrue(waiting.is_met(TEMPLATE, "example-owner/biffo-fleet"))

    def test_an_unreadable_core_version_fails_closed(self):
        with FakeGitHub({TEMPLATE: {"state": "closed"}}):
            with patch("consumer.extensions.biffo.core_wait._core_version", return_value=None):
                self.assertFalse(waiting.is_met(TEMPLATE, REPO))


class CoreVersionReadFailureTest(unittest.TestCase):
    """Only a real HTTP 404 means the repo has no biffo.core.json; any other failed read fails closed."""

    def _read(self, stderr, stdout=""):
        failed = subprocess.CompletedProcess([], 1, stdout, stderr)
        with patch("consumer.waiting._gh", return_value=failed):
            return core_wait._core_version("o/r1404")

    def test_a_transient_error_quoting_a_404_url_is_unreadable(self):
        stderr = 'Get "https://api.github.com/repos/o/r1404/contents/biffo.core.json": dial tcp: i/o timeout'
        self.assertIsNone(self._read(stderr))
        failed = subprocess.CompletedProcess([], 1, "", stderr)
        with patch("consumer.waiting._gh", return_value=failed):
            found = core_wait.core_wait_reason("o/r1404", TEMPLATE, {"state": "closed", "is_pr": False})
        self.assertIn("could not read the core version", found[0])

    def test_404_or_not_found_text_without_the_status_is_unreadable(self):
        self.assertIsNone(self._read("dial tcp: lookup api.github.com: Not Found"))
        self.assertIsNone(self._read("gh: Server Error (HTTP 502)", '{"request_id": "404"}'))

    def test_a_real_http_404_is_not_an_instance(self):
        self.assertIs(self._read("gh: Not Found (HTTP 404)"), waiting.NOT_FOUND)


class OpenPostMergeTemplateTargetTest(unittest.TestCase):
    """An open template issue in the post-merge wait (its fix PR merged, awaiting release) is met for an instance only
    once the instance's core contains the fix."""

    def _gh(self):
        return FakeGitHub({(REPO, 1): {"labels": ["waiting"], "targets": [TEMPLATE], "reason": "why"},
                           TEMPLATE: {"state": "open", "is_pr": False, "labels": ["waiting"],
                                      "targets": [(TEMPLATE[0], 2487)], "reason": waiting.POST_MERGE_REASON},
                           (REPO, 9): {}})

    def _start(self, version, containing, upgrade=None):
        ps = _patches(version, containing, upgrade)
        ps[1] = patch("consumer.waiting._merged_referencing_pr_commits", return_value=[SHA])
        ps.append(patch("consumer.extensions.biffo.core_wait._in_published_release", return_value=True))
        for p in ps:
            p.start()
            self.addCleanup(p.stop)

    def test_instance_behind_the_release_is_not_met_and_gets_a_staleness_issue(self):
        with self._gh() as gh:
            self._start("1.2.0", "core-v1.3.0")
            self.assertFalse(waiting.is_met(TEMPLATE, REPO))
            outcome = waiting.recheck(Item(REPO, 1))
        self.assertIn("core-v1.3.0", outcome)
        self.assertNotIn((REPO, 1, "ready"), gh.transitions)
        self.assertIn((REPO, 9), gh.issues[(REPO, 1)]["targets"])

    def test_instance_on_the_release_is_met(self):
        with self._gh():
            self._start("1.3.0", "core-v1.3.0")
            self.assertTrue(waiting.is_met(TEMPLATE, REPO))

    def test_non_instance_waiter_keeps_the_published_release_check(self):
        with self._gh():
            self._start(waiting.NOT_FOUND, "core-v1.3.0")
            self.assertTrue(waiting.is_met(TEMPLATE, "example-owner/biffo-fleet"))
            self.assertTrue(waiting.is_met(TEMPLATE))


if __name__ == "__main__":
    unittest.main()
