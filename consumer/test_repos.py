import shutil
import tempfile
import unittest
from pathlib import Path

from consumer.repos import load_enabled_repos


class LoadEnabledReposTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmpdir, True)
        self.path = self.tmpdir / "enabled-repos.txt"

    def test_missing_file_means_nothing_enabled(self):
        self.assertEqual(load_enabled_repos(self.path), frozenset())

    def test_reads_plain_repo_names(self):
        self.path.write_text("owner/repo-a\nowner/repo-b\n")
        self.assertEqual(load_enabled_repos(self.path), frozenset({"owner/repo-a", "owner/repo-b"}))

    def test_ignores_comments_and_blank_lines(self):
        self.path.write_text("# a comment\nowner/repo-a\n\n  \nowner/repo-b  # inline note\n")
        self.assertEqual(load_enabled_repos(self.path), frozenset({"owner/repo-a", "owner/repo-b"}))

    def test_a_pure_comment_file_means_nothing_enabled(self):
        self.path.write_text("# nothing enabled yet\n")
        self.assertEqual(load_enabled_repos(self.path), frozenset())


if __name__ == "__main__":
    unittest.main()
