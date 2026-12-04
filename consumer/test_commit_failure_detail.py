import subprocess
import unittest

from consumer.dispatch import commit_failure_detail

E = "\x1b"
# A rebaser's commit, as git printed it. lint-staged PASSED; the
# commit-msg hook's core-ownership guard refused it.
PR_COMMIT_FAILURE = f"""[STARTED] Backing up original state...
[COMPLETED] Backed up original state in git stash (5450aac2)
[STARTED] Running tasks for staged files...
[STARTED] package.json \u2014 32 files
[SKIPPED] *.{{ts,tsx,js,jsx}} \u2014 no files
[COMPLETED] prettier --write
[COMPLETED] Running tasks for staged files...
[COMPLETED] Cleaning up temporary files...
{E}[33m\u26a0 .github/workflows/ci.yml{E}[0m {E}[2m\u2014 known divergence in .github/workflows/ci.yml{E}[0m

{E}[31m{E}[1m\u2717 This change edits template-owned paths.{E}[0m

    {E}[31mservices/api/src/api/ddl_order.py{E}[0m

{E}[1mWhy this is blocked{E}[0m
  core-manifest.json marks these as owned by biffo-template.
"""


def failed(stdout="", stderr=""):
    return subprocess.CompletedProcess(["git", "commit"], 1, stdout, stderr)


class CommitFailureDetailTest(unittest.TestCase):
    def test_the_hook_verdict_comes_first_not_lint_stageds_banner(self):
        detail = commit_failure_detail(failed(stderr=PR_COMMIT_FAILURE))
        self.assertEqual(detail.splitlines()[0], "\u2717 This change edits template-owned paths.")

    def test_lint_staged_progress_and_colour_codes_are_dropped(self):
        detail = commit_failure_detail(failed(stderr=PR_COMMIT_FAILURE))
        self.assertNotIn("[STARTED]", detail)
        self.assertNotIn("[COMPLETED]", detail)
        self.assertNotIn(E, detail)
        self.assertIn("services/api/src/api/ddl_order.py", detail)
        self.assertIn("Why this is blocked", detail)

    def test_a_failed_lint_task_leads_with_its_failure(self):
        out = "[STARTED] eslint --fix\n[FAILED] eslint --fix [FAILED]\n\u2716 eslint --fix:\n  src/a.ts\n    3:1  error  x is not defined"
        detail = commit_failure_detail(failed(stdout=out))
        self.assertTrue(detail.startswith("[FAILED] eslint --fix [FAILED]"))
        self.assertIn("x is not defined", detail)

    def test_output_with_no_hook_lines_is_unchanged(self):
        self.assertEqual(commit_failure_detail(failed(stderr="nothing to commit, working tree clean")),
                         "nothing to commit, working tree clean")


if __name__ == "__main__":
    unittest.main()
