"""The bounds check reads a PR's diff; GitHub refuses one over 20,000 lines (HTTP 406). A PR
(205 vendored files, +59,836 lines) was held at needs-human on every attempt as "could not read the PR diff"."""
import json
import unittest
from unittest.mock import MagicMock, patch

from consumer import decide as D

TOO_LARGE = ("could not find pull request diff: HTTP 406: Sorry, the diff exceeded the maximum number of lines (20000) "
             "PullRequest.diff too_large")


def _proc(rc=0, out="", err=""):
    return MagicMock(returncode=rc, stdout=out, stderr=err)


def _files(*entries):
    return "\n".join(json.dumps(e) for e in entries) + "\n"


class LargeDiffTest(unittest.TestCase):
    def diff(self, *results):
        with patch("consumer.decide._run", side_effect=list(results)) as run, \
                patch("consumer.decide.env_for", return_value={}), patch("consumer.decide.time.sleep"):
            return D.pr_diff("o/r", 269), run

    def test_too_large_is_rebuilt_from_the_files_api(self):
        listed = _files({"filename": "plugins/marketing/a.py", "previous_filename": None, "patch": "@@ -0,0 +1 @@\n+x"},
                        {"filename": "plugins/marketing/big.json", "previous_filename": None, "patch": None})
        diff, run = self.diff(_proc(1, err=TOO_LARGE), _proc(0, listed))
        self.assertIn("files?per_page=100", " ".join(run.call_args_list[1].args[0]))
        self.assertEqual(sorted(D.parse_diff(diff)), ["plugins/marketing/a.py", "plugins/marketing/big.json"])
        self.assertEqual(D.bounds_touched(diff), ([], False))

    def test_a_bounds_change_is_still_seen_and_a_pure_shrink_still_recognised(self):
        shrink = _files({"filename": "fleet-bounds.yml", "previous_filename": None,
                         "patch": "@@ -1,2 +1 @@\n labels:\n-  - \"old\""})
        diff, _ = self.diff(_proc(1, err=TOO_LARGE), _proc(0, shrink))
        self.assertEqual(D.bounds_touched(diff), (["fleet-bounds.yml"], True))
        mixed = _files({"filename": "fleet-bounds.yml", "previous_filename": None, "patch": "@@ -1 +1,2 @@\n+  - \"new\""},
                       {"filename": "x.py", "previous_filename": None, "patch": "@@ -0,0 +1 @@\n+y"})
        diff, _ = self.diff(_proc(1, err=TOO_LARGE), _proc(0, mixed))
        self.assertEqual(D.bounds_touched(diff), (["fleet-bounds.yml"], False))

    def test_a_rename_away_from_an_owned_path_is_still_seen(self):
        listed = _files({"filename": "docs/old-bounds.yml", "previous_filename": "fleet-bounds.yml", "patch": None})
        diff, _ = self.diff(_proc(1, err=TOO_LARGE), _proc(0, listed))
        self.assertEqual(D.bounds_touched(diff)[0], ["fleet-bounds.yml"])

    def test_still_fails_closed_when_the_list_cannot_be_trusted(self):
        cap = _files(*({"filename": f"f{i}", "previous_filename": None, "patch": None} for i in range(D.FILES_API_CAP)))
        for name, after in (("files API failed", [_proc(1)] * 3), ("list at the 3,000-file cap", [_proc(0, cap)]),
                            ("unparseable", [_proc(0, "not json")])):
            with self.subTest(name):
                self.assertIsNone(self.diff(_proc(1, err=TOO_LARGE), *after)[0])

    def test_any_other_diff_failure_fails_closed_without_the_fallback(self):
        diff, run = self.diff(*[_proc(1, err="HTTP 502")] * 3)
        self.assertIsNone(diff)
        self.assertEqual(run.call_count, 3)
        self.assertEqual({call.args[0][1] for call in run.call_args_list}, {"pr"})


if __name__ == "__main__":
    unittest.main()
