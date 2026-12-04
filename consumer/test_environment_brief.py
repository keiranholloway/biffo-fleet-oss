import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from consumer import dispatch, environment_brief as eb


class EnvironmentBriefTest(unittest.TestCase):
    def test_reflects_installed_browsers(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "chromium-1234").mkdir()
            (Path(d) / "webkit-99").mkdir()
            section = eb.build_environment_section(None, Path(d))
        self.assertIn("chromium, webkit", section)
        self.assertNotIn("firefox", section)

    def test_none_installed(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIn("none installed", eb.build_environment_section(None, Path(d)))
        self.assertIn("none installed", eb.build_environment_section(None, Path("/nonexistent/x")))

    def test_credentials_presence_without_values(self):
        with tempfile.TemporaryDirectory() as d:
            tok = Path(d) / "tok"
            tok.write_text("s3cret-value")
            with patch.object(eb.credentials, "KNOWN_OWNERS", {"o"}), \
                 patch.dict(eb.credentials.CLOUDWATCH_CREDENTIAL_FILES, {"o": Path(d) / "missing"}):
                section = eb.build_environment_section("o/r", Path(d))
        self.assertIn("GitHub token: present", section)
        self.assertIn("CloudWatch read-only AWS credentials: not present", section)
        self.assertIn("Live-test credentials: not present", section)
        self.assertNotIn("s3cret-value", section)

    def test_build_brief_includes_section(self):
        with patch("consumer.dispatch.build_environment_section", return_value="Available in this environment:\n- X"):
            brief = dispatch.build_brief("c", Path("/tmp/w"), repo_full_name="o/r")
        self.assertIn("Available in this environment:", brief)

    def test_build_brief_real_state(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "firefox-1").mkdir()
            with patch.dict("os.environ", {"PLAYWRIGHT_BROWSERS_PATH": d}):
                brief = dispatch.build_brief("c", Path("/tmp/w"))
        self.assertIn("Playwright browsers: firefox", brief)


if __name__ == "__main__":
    unittest.main()
