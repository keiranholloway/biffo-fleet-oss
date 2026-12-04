"""A failed `gh issue create` after an agent run must log repo + gh stderr and preserve the issue text."""
import tempfile
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, patch
import contextlib
import os

from consumer import cross_repo, deploy_watch, epic, prosecutor_defects

FAKE_ENV = {**os.environ, "GH_TOKEN": "x"}
STDERR = "GraphQL: could not add label: 'deploy-failure' not found"


def failed():
    return MagicMock(returncode=1, stdout="", stderr=STDERR)


class FailedFilingTest(unittest.TestCase):
    def check(self, module, call, repo):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict(os.environ, {"FLEET_STATE_DIR": tmp}), \
                patch(f"consumer.{module}.env_for", return_value=FAKE_ENV), \
                patch(f"consumer.{module}._run", return_value=failed()), \
                contextlib.redirect_stdout(StringIO()) as out:
            result = call()
            texts = [p.read_text() for p in Path(tmp, "failed-filings").glob("*")]
        self.assertIn(result, (None, []))
        log = out.getvalue()
        self.assertIn(repo, log)
        self.assertIn(STDERR, log)
        self.assertEqual(len(texts), 1)
        text = texts[0]
        self.assertIn("DIAG-TITLE", text)
        self.assertIn("DIAG-BODY", text)
        self.assertIn(STDERR, text)

    def test_deploy_watch(self):
        self.check("deploy_watch", lambda: deploy_watch.file_deploy_failure_issue(
            "owner/repo", "DIAG-TITLE", "DIAG-BODY", "http://run"), "owner/repo")

    def test_cross_repo(self):
        with patch.object(cross_repo, "KNOWN_OWNERS", {"owner"}):
            self.check("cross_repo", lambda: cross_repo.file_cross_repo_issue(
                "src/repo", 1, "owner/target", "DIAG-TITLE", "DIAG-BODY"), "owner/target")

    def test_prosecutor_defects(self):
        self.check("prosecutor_defects", lambda: prosecutor_defects.file_defect_issue(
            "owner/repo", 5, "DIAG-TITLE", "DIAG-BODY"), "owner/repo")

    def test_epic_milestones(self):
        self.check("epic", lambda: epic.create_milestone_issues(
            "owner/repo", 9, [("DIAG-TITLE", "DIAG-BODY")]), "owner/repo")


if __name__ == "__main__":
    unittest.main()
