import os
import json
import unittest
from unittest.mock import MagicMock, patch

from consumer import epic_state


def completed(returncode=0, stdout="", stderr=""):
    return MagicMock(returncode=returncode, stdout=stdout, stderr=stderr)


FAKE_ENV = {**os.environ, "GH_TOKEN": "fake-token-for-tests"}


class MarkAsEpicTest(unittest.TestCase):
    @patch("consumer.epic_state.env_for")
    @patch("consumer.epic_state._run")
    def test_applies_the_epic_label(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(0)
        self.assertTrue(epic_state.mark_as_epic("owner/repo", 42))
        args = mock_run.call_args[0][0]
        self.assertIn("epic", args)

    @patch("consumer.epic_state.env_for")
    @patch("consumer.epic_state._run")
    def test_gh_failure_returns_false(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(1)
        self.assertFalse(epic_state.mark_as_epic("owner/repo", 42))


class CurrentIssueLabelsTest(unittest.TestCase):
    @patch("consumer.epic_state.env_for")
    @patch("consumer.epic_state._run")
    def test_parses_labels(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(0, stdout=json.dumps(["epic", "lane:in-repo"]))
        self.assertEqual(epic_state.current_issue_labels("owner/repo", 42), {"epic", "lane:in-repo"})

    @patch("consumer.epic_state.env_for")
    @patch("consumer.epic_state._run")
    def test_gh_failure_returns_none(self, mock_run, mock_env):
        mock_env.return_value = FAKE_ENV
        mock_run.return_value = completed(1)
        self.assertIsNone(epic_state.current_issue_labels("owner/repo", 42))


if __name__ == "__main__":
    unittest.main()
