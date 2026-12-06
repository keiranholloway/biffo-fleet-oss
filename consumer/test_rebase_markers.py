"""The rebaser's marker check counts only the lines git writes, and markers the rebaser left get one more pass.

A rebaser resolved the conflict in
services/governance/tests/test_ddl_import_conventions.py, but that file (on both sides) holds a test whose SQL
fixture opens with "-- ======...". The check matched "=======" anywhere in the text, so no resolution of the file
could pass: the merge was not pushed and the PR went to needs-human.
"""
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from consumer import rebase

RESOLVED_TDIC = '''    def test_banner_comment_before_the_header_is_fine(self) -> None:
        sql = (
            "-- ============================================\\n"
            "-- Module 099: something\\n"
            "-- ============================================\\n"
            "\\n"
            "SET search_path TO exampleco, public;\\nSELECT 1;"
        )
        assert _header_schema(sql)[0] == "exampleco"
'''


class MarkerLinesTest(unittest.TestCase):
    def setUp(self):
        self.workdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.workdir, True)

    def found(self, text, name="a.py"):
        (self.workdir / name).write_text(text)
        return rebase.find_remaining_conflict_markers(self.workdir, [name])

    def test_resolved_file_with_a_banner_in_a_string_is_clear(self):
        self.assertEqual(self.found(RESOLVED_TDIC), [])

    def test_marker_text_that_is_not_a_git_marker_line_is_clear(self):
        cases = {
            "markdown heading underline": "Title\n=============\n\nbody\n",
            "string holding a marker": 'MARKERS = ("<<<<<<<", "=======", ">>>>>>>")\n',
            "indented separator": "x = 1\n    =======\n",
            "lone separator line, no opener or closer": "a\n=======\nb\n",
        }
        for name, text in cases.items():
            with self.subTest(name):
                self.assertEqual(self.found(text), [])

    def test_git_marker_lines_are_caught(self):
        cases = {
            "full block": "<<<<<<< HEAD\nfoo\n=======\nbar\n>>>>>>> origin/dev\n",
            "opener only": "a\n<<<<<<< HEAD\nb\n",
            "closer only": "a\n>>>>>>> origin/dev\n",
            "diff3 base": "<<<<<<< HEAD\nfoo\n||||||| merged common ancestors\nbase\n=======\nbar\n>>>>>>> dev\n",
            "bare opener": "a\n<<<<<<<\nb\n=======\nc\n>>>>>>>\n",
        }
        for name, text in cases.items():
            with self.subTest(name):
                self.assertEqual(self.found(text), ["a.py"])

    def test_marker_lines_name_file_and_line(self):
        (self.workdir / "a.py").write_text("ok\n<<<<<<< HEAD\nfoo\n=======\nbar\n>>>>>>> dev\n")
        self.assertEqual(rebase.remaining_marker_lines(self.workdir, ["a.py"]),
                         ["a.py:2: <<<<<<< HEAD", "a.py:4: =======", "a.py:6: >>>>>>> dev"])


class MarkersLeftGetOneMorePassTest(unittest.TestCase):
    """The rebaser reported RESOLVED but left marker lines: it is sent back at exactly those lines once,
    before anyone is asked."""

    def setUp(self):
        self.workdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.workdir, True)
        self.file = self.workdir / "a.py"
        self.file.write_text("<<<<<<< HEAD\nfoo\n=======\nbar\n>>>>>>> dev\n")
        for p in (patch("consumer.rebase.checkout_and_start_merge", return_value=(self.workdir, True)),
                  patch("consumer.rebase.list_conflicted_files", return_value=["a.py"]),
                  patch("consumer.rebase.install_dependencies", return_value=""),
                  patch("consumer.rebase.env_for", return_value={}),
                  patch("consumer.rebase.pr_owner_input_section", return_value=""),
                  patch("consumer.rebase.post_comment"), patch("consumer.rebase.cleanup")):
            p.start()
            self.addCleanup(p.stop)

    def run_pipeline(self, passes):
        """`passes` are (token, file text after the pass) for each rebaser run, in order."""
        runs = iter(passes)

        def rebaser(workdir, brief, repo, **_):
            token, text = next(runs)
            self.file.write_text(text)
            return token, f"pass verdict {token}"

        with patch("consumer.rebase.run_rebase", side_effect=rebaser) as run, \
                patch("consumer.rebase.finish_merge_and_push", return_value=(True, "pushed")) as finish, \
                patch("consumer.rebase.apply_route"), \
                patch("consumer.rebase._could_not_resolve") as cnr:
            out = rebase.resolve_conflict("o/r", 1526, "fleet/issue-1523", "dev", "t")
        return out, run, finish, cnr

    def test_a_second_pass_that_clears_them_is_pushed(self):
        left = "foo\n=======\nbar\n>>>>>>> dev\n"
        out, run, finish, cnr = self.run_pipeline([("RESOLVED", left), ("RESOLVED", "foo\nbar\n")])
        self.assertEqual(run.call_count, 2)
        retry_brief = run.call_args_list[1].args[1]
        self.assertIn("a.py:2: =======", retry_brief)
        self.assertIn("a.py:4: >>>>>>> dev", retry_brief)
        finish.assert_called_once()
        cnr.assert_not_called()
        self.assertIn("pushed", out)

    def test_markers_still_left_after_the_second_pass_is_needs_human(self):
        left = "foo\n=======\nbar\n>>>>>>> dev\n"
        out, run, finish, cnr = self.run_pipeline([("RESOLVED", left), ("RESOLVED", left)])
        self.assertEqual(run.call_count, 2)  # one more pass, not a loop
        finish.assert_not_called()
        cnr.assert_called_once()
        self.assertIn("a.py:4: >>>>>>> dev", cnr.call_args.args[2])
        self.assertIn("needs-human", out)

    def test_a_second_pass_that_gives_up_is_needs_human(self):
        left = "foo\n=======\nbar\n>>>>>>> dev\n"
        out, run, finish, cnr = self.run_pipeline([("RESOLVED", left), ("COULD_NOT_RESOLVE", "foo\nbar\n")])
        finish.assert_not_called()
        cnr.assert_called_once()
        self.assertIn("COULD_NOT_RESOLVE", cnr.call_args.args[2])

    def test_a_clean_first_pass_runs_the_rebaser_once(self):
        out, run, finish, cnr = self.run_pipeline([("RESOLVED", RESOLVED_TDIC)])
        self.assertEqual(run.call_count, 1)
        finish.assert_called_once()
        cnr.assert_not_called()


if __name__ == "__main__":
    unittest.main()
