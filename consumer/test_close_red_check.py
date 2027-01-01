"""A red-check issue is closed by code when the named check passed on the default branch with the fix (ADR-0026)."""

import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import DEFAULT, patch
from urllib.parse import unquote

from consumer import close_by_code, merged_check
from consumer.reads import COULD_NOT_READ

REPO = "o/r"
NAME = "Dependency Audit"
FIX, HEAD, OLD = "f" * 40, "a" * 40, "b" * 40
CLOSED = "CLOSE: closed by code"
ROLLUP = json.loads((Path(__file__).parent / "fixtures" / "crm760_pr_view.json").read_text())["statusCheckRollup"]


def title_for(name):
    return f"Non-required check '{name}' is red on merged PR #5"


def body_for(name):
    return (f"{merged_check.marker_for(REPO, name)}\n\nPR #5 merged while it was failing.\n\n"
            "Failure detail: conclusion: FAILURE, workflow: CI, details: https://x/runs/1/job/2\n\n")


def run(name=NAME, status="completed", conclusion="success", id=9):
    return {"id": id, "name": name, "status": status, "conclusion": conclusion}


class RedCheckTest(unittest.TestCase):
    def close(self, *, name=NAME, title=None, body=None, runs=None, fixes=((FIX, "main"),), contains=(HEAD,),
              workflow="CI", branch="main", commits=(HEAD, OLD), login="fleet[bot]", live=None, blocks=None,
              owed=()):
        issue = {"title": title_for(name) if title is None else title, "state": "open",
                 "body": body_for(name) if body is None else body, "user": {"login": login}}
        runs = {HEAD: [run(name)]} if runs is None else runs

        def gh_json(repo, args):
            path = args[1]
            if "/check-runs?" in path:
                self.assertEqual(unquote(path.split("check_name=")[1]), name)
                found = runs.get(path.split("/")[4], [])
                return None if found is None else {"total_count": len(found), "check_runs": found}
            if "/actions/jobs/" in path:
                return {"workflow_name": workflow}
            return None if commits is None else [{"sha": s} for s in commits]

        answer = SimpleNamespace(returncode=0, stdout=json.dumps(issue), stderr="")
        gates = {"live_instance_gate": live, "owner_blocks_close": blocks,
                 "unanswered_owner_scope": owed if owed is COULD_NOT_READ else list(owed)}
        with (
            patch("consumer.closure._run", return_value=answer),
            patch("consumer.close_by_code.env_for", return_value={}),
            patch("consumer.close_by_code.trusted_issues",
                  side_effect=lambda rows, **kw: [r for r in rows if r["user"]["login"] != "stranger"]),
            patch("consumer.escalate._default_branch", return_value=branch),
            patch("consumer.waiting._referencing_prs", return_value=None if fixes is None else list(fixes)),
            patch("consumer.waiting._gh_json", side_effect=gh_json),
            patch("consumer.checks._compare",
                  side_effect=lambda repo, fix, sha: None if contains is None else sha in contains),
            patch("consumer.extensions.close_condition", return_value=None),
            patch.multiple("consumer.closure", **{k: DEFAULT for k in gates}) as mocks,
            patch("consumer.closure.post_issue_comment", return_value=True) as post,
            patch("consumer.close_by_code.apply_route", return_value=True) as route,
            patch("consumer.close_by_code.apply_label", return_value=True),
        ):
            for key, value in gates.items():
                mocks[key].return_value = value
            return close_by_code.close_if_met(REPO, 1), post, route

    def assert_left(self, **kwargs):
        outcome, post, route = self.close(**kwargs)
        self.assertIsNone(outcome)
        post.assert_not_called()
        route.assert_not_called()

    def test_met_closes_and_says_what_was_read(self):
        outcome, post, route = self.close()
        self.assertEqual(outcome, CLOSED)
        route.assert_called_once_with("closer", "CLOSE", REPO, 1)
        for said in (NAME, HEAD, FIX):
            self.assertIn(said, post.call_args.args[2])

    def test_a_running_newer_run_leaves_the_latest_completed_one(self):
        runs = {HEAD: [run(status="in_progress", conclusion=None)], OLD: [run()]}
        self.assertEqual(self.close(runs=runs, contains=(HEAD, OLD))[0], CLOSED)

    def test_left_to_the_closer(self):
        cases = {
            "failed": {"runs": {HEAD: [run(conclusion="failure")]}},
            "skipped": {"runs": {HEAD: [run(conclusion="skipped")], OLD: [run()]}},
            "still running": {"runs": {HEAD: [run(status="in_progress", conclusion=None)], OLD: [run()]}},
            "pass without the fix": {"runs": {OLD: [run()]}},
            "no run": {"runs": {}},
            "two checks of the name": {"runs": {HEAD: [run(), run(id=10)]}},
            "another workflow's job": {"workflow": "Nightly"},
            "no fix merged": {"fixes": ()},
            "fix on another branch": {"fixes": ((FIX, "dev"),)},
            "branch unread": {"branch": None},
            "fix unread": {"fixes": None},
            "commits unread": {"commits": None},
            "runs unread": {"runs": {HEAD: None}},
            "compare unread": {"contains": None},
            "anyone else": {"login": "stranger"},
            "another title": {"title": "something else"},
            "title names another check": {"title": title_for("Other")},
            "no marker": {"body": "text"},
        }
        for case, kwargs in cases.items():
            with self.subTest(case):
                self.assert_left(**kwargs)

    def test_a_cut_name_goes_to_the_closer(self):
        cut = [c["name"] for c in ROLLUP if c["name"].endswith(",")]
        self.assertTrue(cut)
        for name in [*cut, "build (a, b...", "build (a"]:
            with self.subTest(name):
                self.assert_left(name=name)

    def test_a_whole_name_with_a_comma_closes(self):
        self.assertEqual(self.close(name="test (3.13, linux)")[0], CLOSED)

    def test_each_gate_blocks_also_when_unread(self):
        for kwargs in ({"live": ["unmoved"]}, {"blocks": "@k: not done"}, {"blocks": COULD_NOT_READ},
                       {"owed": ["a choice"]}, {"owed": COULD_NOT_READ}):
            with self.subTest(str(kwargs)):
                self.assert_left(**kwargs)


class FiledNameTest(unittest.TestCase):
    def test_a_name_with_a_comma_is_filed_as_github_reports_it(self):
        for name in ("test (3.13, linux)", "JS Dependency Audit (non-blocking,"):
            with (
                patch("consumer.merged_check.env_for", return_value={}),
                patch("consumer.intake.create_args", side_effect=lambda repo, args: args),
                patch("consumer.merged_check._run", return_value=SimpleNamespace(returncode=0)) as sent,
            ):
                merged_check.file_red_check_issue(REPO, {"name": name, "detail": "d"}, 5, HEAD)
            args = sent.call_args.args[0]
            title, body = args[args.index("--title") + 1], args[args.index("--body") + 1]
            self.assertEqual(title, title_for(name))
            self.assertEqual(merged_check._filed_check(REPO, title, body), name)


if __name__ == "__main__":
    unittest.main()
