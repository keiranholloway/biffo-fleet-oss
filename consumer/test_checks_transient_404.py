"""A failed `gh` call means "does not exist" only on a real HTTP status: a transient error that quotes a URL
containing "404" (a repo named `o/r1404`) is unreadable."""

import unittest
from unittest.mock import MagicMock, patch

from consumer import checks, waiting

REPO = "o/r1404"
SHA = "a" * 40


def failed(stderr, stdout=""):
    return MagicMock(returncode=1, stdout=stdout, stderr=stderr)


TRANSIENT = failed(f'Get "https://api.github.com/repos/{REPO}/x/404/422": dial tcp: i/o timeout')
GONE = failed("gh: Not Found (HTTP 404)")


class TransientErrorIsNotAbsenceTest(unittest.TestCase):
    def gh(self, result):
        return patch("consumer.checks._gh", return_value=result)

    def test_read_file(self):
        with self.gh(TRANSIENT):
            self.assertEqual(checks._read_file(REPO, "p"), ("error", None))
        with self.gh(GONE):
            self.assertEqual(checks._read_file(REPO, "p"), ("absent", None))

    def test_workflow_lookup(self):
        with self.gh(TRANSIENT):
            self.assertEqual(checks.workflow_lookup(REPO, "ci.yml"), ("error", "ci.yml"))
        with self.gh(GONE):
            self.assertEqual(checks.workflow_lookup(REPO, "ci.yml"), ("missing", "ci.yml"))

    def test_dir_exists(self):
        with self.gh(TRANSIENT):
            self.assertIsNone(checks._dir_exists(REPO, "x"))
        with self.gh(GONE):
            self.assertIs(checks._dir_exists(REPO, "x"), False)

    def test_full_sha(self):
        with self.gh(TRANSIENT):
            self.assertIsNone(checks.full_sha(REPO, "abc1234"))
        for stderr in ("gh: Not Found (HTTP 404)", "gh: No commit found for SHA: abc1234 (HTTP 422)"):
            with self.gh(failed(stderr)):
                self.assertIs(checks.full_sha(REPO, "abc1234"), False)

    def test_workflow_runs_read(self):
        with self.gh(TRANSIENT):
            res = checks.workflow_succeeded(REPO, "ci.yml", SHA)
        self.assertFalse(res["ok"])
        self.assertNotIn("unevaluable", res)
        self.assertIn("gh error", res["evidence"])
        with self.gh(GONE):
            self.assertTrue(checks.workflow_succeeded(REPO, "ci.yml", SHA)["unevaluable"])

    def test_wait_validation_repo_probe(self):
        wait = [("tag_exists", (REPO, "v1"))]
        with patch("consumer.waiting._gh", return_value=TRANSIENT):
            waiting._validate_checks(wait)
        with patch("consumer.waiting._gh", return_value=GONE), self.assertRaises(waiting._Invalid):
            waiting._validate_checks(wait)


if __name__ == "__main__":
    unittest.main()
