"""An agent's `### Could not run tests` section: parsed, filed as a Standard fault, the verdict untouched."""

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from consumer import build, capability_gap, config, could_not_run, dispatch, doctor, gh_app, implement, smoke
from consumer import decide as decide_module
from consumer._testing import no_decider
from consumer.owner_comments import OwnerInput
from consumer.prosecutor_confidence import parse_confidence_block
from consumer.prosecutor_defects import parse_defect_blocks

ROOT = Path(__file__).resolve().parent.parent
SECTION = "### Could not run tests\nCause: libcurl.so.4 is missing\nCommand: `scripts/test.sh`\n"
# The titles of biffo-fleet issues 1494, 1495 and 1499 to 1506, after the repo name.
WORDINGS = (
    "the fleet's consumer Python module is missing",
    "the fleet's consumer Python package is missing, so 12 test modules fail to import (CI clones it and sets "
    "PYTHONPATH )",
    "Python package consumer (from the fleet repository) is missing",
    "the fleet's consumer Python package is not available in this checkout (CI clones it separately)",
    "Python module consumer is missing (imported by tests/test_status_strip.py ; the full run had 12 errors)",
    "the Python module consumer is missing ( from consumer import usage_limit in tests/test_status_strip.py )",
    "Python module consumer is missing",
    "Python module consumer is missing (12 errors in the full suite; tests/test_export.py ran and passed)",
    "Python module consumer is missing (12 errors out of 223 tests; the export tests all ran and passed)",
    "Python module consumer (from the fleet's own code) is missing",
)


def section(cause):
    return f"### Could not run tests\nCause: {cause}\nCommand: scripts/test.sh\n"


UNVERIFIED = f"Could not check.\n\n### Confidence\nHIGH\nread the code.\n\n{SECTION}\nVERDICT: UNVERIFIED"


class FakeGh:
    """The issues capability_gap would read and write, in memory."""

    def __init__(self, fail: bool = False):
        self.issues: list[dict] = []
        self.comments: list[tuple[str, str]] = []
        self.fail = fail

    def __call__(self, args, env=None):
        if self.fail:
            raise OSError("gh is down")
        out = ""
        if args[1] == "api":
            out = "\n".join(json.dumps(i) for i in self.issues)
        elif args[1:3] == ["issue", "create"]:
            number = len(self.issues) + 1
            self.issues.append(
                {
                    "number": number,
                    "title": args[args.index("--title") + 1],
                    "body": args[args.index("--body") + 1],
                    "labels": [],
                }
            )
            out = f"https://github.com/o/fleet/issues/{number}\n"
        elif args[1:3] == ["issue", "comment"]:
            self.comments.append((args[3], args[args.index("--body") + 1]))
        return subprocess.CompletedProcess(args, 0, out, "")


class GhCase(unittest.TestCase):
    def setUp(self):
        self.gh = FakeGh()
        # report() keeps a record in the state directory, which other modules' `doctor` tests share
        self.addCleanup((config.get().state_dir / could_not_run.RECORD_NAME).unlink, missing_ok=True)
        for target, kw in (
            ("consumer.capability_gap._run", {"new": lambda *a, **k: self.gh(*a, **k)}),
            ("consumer.capability_gap.FLEET_REPO", {"new": "o/fleet"}),
            ("consumer.capability_gap.env_for", {"return_value": {}}),
            ("consumer.capability_gap.trusted_issues", {"new": lambda items, **k: items}),
            ("consumer.intake.may_reuse", {"return_value": True}),
            ("consumer.transition.transition", {"return_value": True}),
            ("consumer.owner_comments.fetch_raw_comments", {"new": lambda repo, n: self._comments(n)}),
        ):
            p = patch(target, **kw)
            p.start()
            self.addCleanup(p.stop)

    def _comments(self, number):
        author = {"login": gh_app.BOT_LOGIN, "type": "Bot"}
        return [{"body": body, "user": author} for n, body in self.gh.comments if n == str(number)]


class ParseTest(unittest.TestCase):
    def test_reads_cause_and_command(self):
        self.assertEqual(
            could_not_run.parse(f"x\n\n{SECTION}\nVERDICT: SURVIVES"), ("libcurl.so.4 is missing", "scripts/test.sh")
        )

    def test_absent_malformed_or_fenced_is_nothing(self):
        for text in (
            "all fine\nVERDICT: SURVIVES",
            "### Could not run tests\nit did not work\nVERDICT: SURVIVES",
            "### Could not run tests\nCause: libcurl\n\nVERDICT: SURVIVES",
            "### Could not run tests\nCause:\nCommand: npm test",
            "### Could not run tests\nCause: <the missing library>\nCommand: <the command>",
            f"```\n{SECTION}```\nVERDICT: SURVIVES",
            f"~~~markdown\n{SECTION}~~~\n",
        ):
            with self.subTest(text=text):
                self.assertIsNone(could_not_run.parse(text))

    def test_agent_text_is_length_limited(self):
        cause, command = could_not_run.parse(f"### Could not run tests\nCause: {'a' * 999}\nCommand: {'b' * 999}")
        self.assertEqual((len(cause), len(command)), (could_not_run.CAUSE_LIMIT, could_not_run.COMMAND_LIMIT))

    def test_does_not_end_up_in_another_blocks_body(self):
        text = f"### Unrelated defect found\nA title\nA body\n\n{SECTION}"
        self.assertEqual(parse_defect_blocks(text), [("A title", "A body")])

    def test_the_three_briefs_define_the_section_identically(self):
        sections = set()
        for name in ("prosecutor", "builder", "implementer"):
            text = (ROOT / f".claude/agents/{name}.md").read_text()
            sections.add(text.split("## Could not run tests\n", 1)[1].split("\n## ", 1)[0])
        self.assertEqual(len(sections), 1)
        self.assertIn("### Could not run tests\nCause: ", sections.pop())


class ReportTest(GhCase):
    def test_one_issue_for_two_prs_with_the_same_repo_and_cause(self):
        self.assertEqual(could_not_run.report("o/r", 7, SECTION, "prosecutor"), 1)
        self.assertEqual(could_not_run.report("o/r", 8, SECTION, "builder"), 1)
        [issue] = self.gh.issues
        self.assertEqual(issue["title"], "FLEET FAULT (Standard): tests could not run in o/r")
        self.assertIn("o/r#7", issue["body"])
        self.assertEqual(self.gh.comments, [])  # the cause is already recorded

    def test_ten_wordings_of_one_cause_are_one_issue(self):
        for number, cause in enumerate(WORDINGS, 1):
            self.assertEqual(could_not_run.report("o/r", number, section(cause), "prosecutor"), 1)
        self.assertEqual(len(self.gh.issues), 1)
        self.assertEqual(len(self.gh.comments), len(WORDINGS) - 1)
        for number, cause in enumerate(WORDINGS, 1):  # each is now recorded, in the body or a comment
            could_not_run.report("o/r", number + 20, section(cause.upper() + "."), "builder")
        self.assertEqual(len(self.gh.comments), len(WORDINGS) - 1)
        [entry] = could_not_run.recorded(config.get().state_dir).values()
        self.assertEqual(len(entry["causes"]), len(WORDINGS))

    def test_a_different_cause_is_added_to_the_repos_issue(self):
        could_not_run.report("o/r", 7, SECTION, "builder")
        could_not_run.report("o/r", 8, section("node 24 is missing"), "implementer")
        self.assertEqual(len(self.gh.issues), 1)
        [(number, note)] = self.gh.comments
        self.assertEqual(number, "1")
        for part in ("Cause: node 24 is missing", "Command: scripts/test.sh", "- o/r#8: can have its tests run"):
            self.assertIn(part, note)

    def test_a_repeat_of_a_cause_ending_in_a_lone_period_adds_nothing(self):
        cause = section("docker is missing for `docker build .`.")
        for number in (7, 8, 9):  # recorded in the body
            self.assertEqual(could_not_run.report("o/r", number, cause, "builder"), 1)
        self.assertEqual(self.gh.comments, [])
        self.assertEqual(could_not_run.report("o/other", 1, SECTION, "builder"), 2)
        for number in (7, 8, 9):  # recorded in a comment
            self.assertEqual(could_not_run.report("o/other", number, cause, "builder"), 2)
        self.assertEqual(len(self.gh.comments), 1)
        self.assertEqual(len(could_not_run.recorded(config.get().state_dir)["o/r"]["causes"]), 1)

    def test_unreadable_comments_add_nothing(self):
        could_not_run.report("o/r", 7, SECTION, "builder")
        with patch("consumer.owner_comments.fetch_raw_comments", return_value=None):
            self.assertEqual(could_not_run.report("o/r", 8, section("node 24 is missing"), "builder"), 1)
        self.assertEqual((len(self.gh.issues), self.gh.comments), (1, []))

    def test_another_repo_gets_its_own_issue_even_when_one_name_begins_the_other(self):
        self.assertEqual(could_not_run.report("o/r-extra", 1, SECTION, "builder"), 1)
        self.assertEqual(could_not_run.report("o/r", 2, SECTION, "builder"), 2)
        self.assertEqual(could_not_run.report("o/other", 3, SECTION, "builder"), 3)

    def test_an_open_fault_with_its_cause_in_the_title_is_reused(self):
        self.gh.issues.append(
            {
                "number": 1,
                "title": "FLEET FAULT (High): tests could not run in o/r: libcurl.so.4 is missing",  # re-graded
                "body": "```\nCause: libcurl.so.4 is missing\nCommand: scripts/test.sh\n```\n",
                "labels": [],
            }
        )
        self.assertEqual(could_not_run.report("o/r", 7, SECTION, "builder"), 1)
        self.assertEqual(self.gh.comments, [])
        self.assertEqual(could_not_run.report("o/r", 8, section("node 24 is missing"), "builder"), 1)
        self.assertEqual((len(self.gh.issues), len(self.gh.comments)), (1, 1))

    def test_a_closed_fault_lets_a_later_report_open_a_new_one(self):
        could_not_run.report("o/r", 7, SECTION, "builder")
        closed = self.gh.issues[0]
        self.gh.issues = [{**closed, "number": 9, "title": "unrelated"}]  # the fault is no longer listed as open
        self.assertEqual(could_not_run.report("o/r", 8, SECTION, "builder"), 2)

    def test_nothing_filed_without_a_well_formed_section(self):
        self.assertIsNone(could_not_run.report("o/r", 7, f"```\n{SECTION}```", "prosecutor"))
        self.assertEqual(self.gh.issues, [])


class RecordTest(GhCase):
    """The reports kept in the state directory, and `doctor`'s lines for them, with `[repos] fleet` empty."""

    NOW = 1_800_000_000.0  # 2027-01-15 UTC

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.record = Path(tmp.name) / could_not_run.RECORD_NAME
        self.cfg = MagicMock(
            state_dir=Path(tmp.name),
            fleet_repo="",
            smoke_commands={"o/r": "make smoke"},
            smoke_timeout_seconds=5,
        )
        self.cfg.enabled_repo_list.return_value = ["o/r"]
        self.clock = self.NOW
        for target, kw in (
            ("consumer.capability_gap.FLEET_REPO", {"new": ""}),
            ("consumer.could_not_run.config.get", {"return_value": self.cfg}),
            ("consumer.could_not_run.time.time", {"new": lambda: self.clock}),
        ):
            p = patch(target, **kw)
            p.start()
            self.addCleanup(p.stop)

    def _lines(self):
        return [r.detail for r in doctor.check_could_not_run(self.cfg)]

    def _doctor(self, cause):
        """The whole `doctor` report, with the real smoke.run() and a command that fails with `cause` or passes."""
        probes = MagicMock(smoke=smoke.run)
        stubbed = (
            "check_tools",
            "check_labels",
            "check_runtimes",
        )
        single = (
            "check_claude_login",
            "check_fleet_repo",
            "check_app_permissions",
            "check_agent_path",
            "check_readonly_extra_permissions",
            "check_ingress",
            "check_sqs",
        )
        with contextlib.ExitStack() as stack:
            for name in stubbed:
                stack.enter_context(patch.object(doctor, name, return_value=[]))
            for name in single:
                stack.enter_context(patch.object(doctor, name, return_value=doctor.Result(name, doctor.OK, "")))
            ok = doctor.Result("config", doctor.OK, "")
            stack.enter_context(patch.object(doctor, "check_config", return_value=(ok, self.cfg)))
            stack.enter_context(patch.object(smoke, "_checkout"))
            stack.enter_context(patch.object(smoke, "_smoke", return_value=cause))
            return [r for r in doctor.run_checks(probes, Path("unused")) if r.name == "could-not-run"]

    def test_doctor_shows_repo_cause_date_and_link(self):
        self.assertIsNone(could_not_run.report("o/r", 7, SECTION, "builder"))
        [result] = self._doctor("smoke command failed (exit 1)")  # a failing smoke command keeps the line
        self.assertEqual(result.status, doctor.WARN)
        for part in ("o/r:", "libcurl.so.4 is missing", "2027-01-15", "https://github.com/o/r/pull/7"):
            self.assertIn(part, result.detail)

    def test_the_implementers_link_is_the_issue(self):
        could_not_run.report("o/r", 5, SECTION, "implementer")
        self.assertIn("https://github.com/o/r/issues/5", self._lines()[0])

    def test_a_repeat_updates_the_entry(self):
        could_not_run.report("o/r", 7, SECTION, "builder")
        self.clock += 2 * 86400
        could_not_run.report("o/r", 8, SECTION, "prosecutor")
        [line] = self._lines()
        self.assertIn("2027-01-17", line)
        self.assertIn("/pull/8", line)

    def test_a_report_is_kept_with_a_fleet_repo_too(self):
        self.cfg.fleet_repo = "o/fleet"
        with patch.object(capability_gap, "FLEET_REPO", "o/fleet"):
            self.assertEqual(could_not_run.report("o/r", 7, SECTION, "builder"), 1)
        self.assertEqual(len(self._lines()), 1)

    def test_a_passing_smoke_command_drops_only_that_repos_entries(self):
        could_not_run.report("o/r", 7, SECTION, "builder")
        could_not_run.report("o/other", 9, SECTION, "builder")
        [left] = self._doctor(None)
        self.assertIn("o/other:", left.detail)
        self.assertEqual(len(self._lines()), 1)

    def test_one_entry_per_repo_including_those_kept_per_cause(self):
        old = {
            f"o/r: {cause}": {"repo": "o/r", "cause": cause, "link": f"https://x/{at}", "at": self.NOW - at}
            for at, cause in ((20, "no node"), (10, "no curl"))
        }
        self.record.write_text(json.dumps(old))
        [line] = self._lines()
        self.assertIn("no node; no curl", line)
        self.assertIn("https://x/10", line)
        could_not_run.report("o/r", 7, SECTION, "builder")
        [line] = self._lines()
        self.assertIn("no node; no curl; libcurl.so.4 is missing", line)
        self.assertEqual(len(json.loads(self.record.read_text())), 1)

    def test_an_entry_is_dropped_14_days_after_the_last_report(self):
        could_not_run.report("o/r", 7, SECTION, "builder")
        self.clock += 14 * 86400 - 1
        self.assertEqual(len(self._lines()), 1)
        self.clock += 1
        self.assertEqual(self._lines(), [])

    def test_a_missing_or_corrupt_record_file_breaks_nothing(self):
        self.assertEqual(self._lines(), [])
        self.assertEqual(self._doctor(None), [])
        for text in (
            "{not json",
            "[]",
            '{"a": 1}',
            '{"a": {"at": "x"}}',
            '{"a": {"where": "o/r#1", "at": 1800000000}}',
            "\udcff",
            "[" * 100_000,
        ):
            with self.subTest(text=text[:40]):
                self.record.write_bytes(text.encode("utf-8", "surrogatepass"))
                self.assertEqual(self._lines(), [])
                self.assertEqual(self._doctor(None), [])
                could_not_run.report("o/r", 7, SECTION, "builder")
                self.assertEqual(len(self._lines()), 1)
        # Valid JSON and UTF-8, but it escapes unpaired surrogates, which `print` cannot encode.
        entry = {"repo": "o/\udcff", "cause": "no \ud800 lib", "link": "https://x/\udfff", "at": self.NOW}
        self.record.write_text(json.dumps({"a": entry}))
        out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        with (
            patch.object(doctor, "run_checks", lambda: doctor.check_could_not_run(self.cfg)),
            contextlib.redirect_stdout(out),
        ):
            self.assertEqual(doctor.main(), 0)
        out.flush()
        printed = out.buffer.getvalue().decode("utf-8")
        for part in ("o/?:", "no ? lib", "https://x/?"):
            self.assertIn(part, printed)
        could_not_run.report("o/r", 7, SECTION, "builder")
        self.assertEqual(len(self._lines()), 2)

    def test_an_unwritable_record_file_still_files_the_fault(self):
        self.record.mkdir()
        with patch.object(capability_gap, "FLEET_REPO", "o/fleet"):
            self.assertEqual(could_not_run.report("o/r", 7, SECTION, "builder"), 1)
        could_not_run.forget("o/r")
        self.assertEqual(self._lines(), [])


class ProsecutorTest(GhCase):
    def _prosecute(self, token, text):
        result: dict = {}
        with (
            patch.object(dispatch, "checkout_pr", return_value=Path("/nonexistent/w")),
            patch.object(dispatch, "write_dispatch_status"),
            patch("consumer.no_verdict.held_without_a_run", return_value=None),
            patch("consumer.no_verdict.run_timeout", return_value=60),
            patch("consumer.no_verdict.forget_after_verdict"),
            patch.object(dispatch, "env_for", return_value={}),
            patch.object(dispatch, "install_dependencies", return_value=""),
            patch.object(dispatch, "fetch_claim_text", return_value="claim"),
            patch.object(dispatch, "pr_owner_input_section", return_value=""),
            patch("consumer.ci_evidence.pr_head_ci_evidence", return_value=""),
            patch.object(dispatch, "build_brief", return_value="b"),
            patch.object(dispatch, "run_prosecution", return_value=(token, text)),
            patch.object(dispatch, "_changes_requested", return_value=False),
            patch.object(dispatch, "post_comment"),
            patch.object(dispatch, "dispatch_prosecutor_defects"),
            patch.object(dispatch, "dispatch_prosecutor_remaining_scope"),
            patch.object(dispatch, "cleanup"),
        ):
            got = dispatch.prosecute_pr("o/r", 7, "abc", "t", "Refs #3", result=result)
        return got, result["full_text"]

    def _merges(self, token, text):
        with (
            patch.object(decide_module, "pr_diff", return_value=""),
            patch.object(decide_module, "current_head_sha", return_value="abc"),
            patch.object(decide_module, "open_high_severity_codeql_alerts", return_value=[]),
            patch.object(decide_module, "squash_body_with_trailers", return_value=None),
            patch.object(decide_module, "review_rejected", return_value=False),
            patch.object(decide_module, "merge", return_value=True) as merge,
            patch.object(decide_module, "_merged", return_value="merged"),
        ):
            decide_module.decide(
                "o/r",
                7,
                token,
                "abc",
                parse_confidence_block(text)[0] if token == "UNVERIFIED" else None,
                pr_body="Refs #3",
            )
        return merge.called

    def test_unverified_high_is_filed_and_still_merges(self):
        token, text = self._prosecute("UNVERIFIED", UNVERIFIED)
        self.assertEqual(len(self.gh.issues), 1)  # filed before decide() is ever called
        self.assertTrue(self._merges(token, text))

    def test_survives_is_filed(self):
        token, _ = self._prosecute("SURVIVES", f"held\n\n{SECTION}\nVERDICT: SURVIVES")
        self.assertEqual((token, len(self.gh.issues)), ("SURVIVES", 1))

    def test_a_filing_failure_keeps_the_verdict(self):
        self.gh.fail = True
        token, text = self._prosecute("UNVERIFIED", UNVERIFIED)
        self.assertEqual(token, "UNVERIFIED")
        self.assertTrue(self._merges(token, text))


@no_decider
class BuilderAndImplementerTest(GhCase):
    def setUp(self):
        super().setUp()
        for target in ("consumer.closure_gaps.fetch_raw_comments", "consumer.epic.owner_input"):
            p = patch(target, return_value=[] if "raw" in target else OwnerInput([], ""))
            p.start()
            self.addCleanup(p.stop)

    def test_builder_result_is_filed(self):
        message = f"cannot run them\n\n{SECTION}\nVERDICT: BOUNDS_EXTENSION_NEEDED"
        with (
            patch("consumer.poll.fetch_pr", return_value={}),
            patch.object(build, "update_from_base"),
            patch.object(build, "checkout_pr_branch", return_value=MagicMock()),
            patch.object(build, "write_dispatch_status"),
            patch.object(build, "install_dependencies", return_value=""),
            patch.object(build, "pr_owner_input_section", return_value=""),
            patch.object(build.refused_work, "restore"),
            patch.object(
                build.no_verdict,
                "settle",
                return_value=MagicMock(value=("BOUNDS_EXTENSION_NEEDED", message), waiting=None),
            ),
            patch.object(build, "_head_of", return_value="h"),
            patch("consumer.bounds_extension.route_pr", return_value="DECISION") as routed,
            patch.object(build, "env_for", return_value={}),
            patch.object(build, "cleanup"),
        ):
            self.assertEqual(build.fix_broken_pr("o/r", 7, "h", "t", findings="f"), "DECISION")
        routed.assert_called_once()
        self.assertIn("o/r#7", self.gh.issues[0]["body"])

    def test_implementer_result_is_filed(self):
        message = f"{SECTION}\nVERDICT: BOUNDS_EXTENSION_NEEDED"
        with (
            patch.object(implement, "checkout_new_branch", return_value=(MagicMock(), "b")),
            patch.object(implement, "route_to_open_pr", return_value=None),
            patch.object(implement, "install_dependencies", return_value=""),
            patch.object(implement, "owner_input", return_value=OwnerInput([], "")),
            patch.object(implement, "fetch_referenced_specs_section", return_value=""),
            patch.object(implement, "fetch_gaps_section", return_value=""),
            patch.object(implement, "build_implement_brief", return_value="b"),
            patch.object(
                implement.no_verdict,
                "settle",
                return_value=MagicMock(value=("BOUNDS_EXTENSION_NEEDED", message, None), waiting=None),
            ),
            patch("consumer.bounds_extension.route_issue", return_value="DECISION"),
            patch.object(implement, "env_for", return_value={}),
            patch.object(implement, "cleanup"),
        ):
            self.assertEqual(implement.implement_issue("o/r", 5, "t", "b", "main"), "DECISION")
        self.assertIn("o/r#5", self.gh.issues[0]["body"])


if __name__ == "__main__":
    unittest.main()
