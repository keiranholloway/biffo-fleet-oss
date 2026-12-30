import json
import os
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from consumer import capability_gap, poll


class FakeGitHub:
    def __init__(self):
        self.issues, self.comments, self.repos = [], [], []

    def run(self, args, **kw):
        self.repos.append(args[args.index("--repo") + 1] if "--repo" in args else args[2])
        if args[:2] == ["gh", "api"]:
            out = "".join(json.dumps(i) + "\n" for i in self.issues)
            return subprocess.CompletedProcess(args, 0, out, "")
        if args[:3] == ["gh", "issue", "create"]:
            n = len(self.issues) + 100
            self.issues.append({"number": n, "title": args[args.index("--title") + 1], "body": args[args.index("--body") + 1],
                                "user": {"login": "biffo-fleet[bot]", "type": "Bot"}})
            return subprocess.CompletedProcess(args, 0, f"https://github.com/x/y/issues/{n}\n", "")
        if args[:3] == ["gh", "issue", "comment"]:
            self.comments.append(args[3])
            return subprocess.CompletedProcess(args, 0, "", "")
        raise AssertionError(args)


class CapabilityGapTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        p = patch.dict(os.environ, {"FLEET_STATE_DIR": d.name})
        p.start()
        self.addCleanup(p.stop)
        self.gh = FakeGitHub()
        for target in ("subprocess.run",):
            q = patch(f"consumer.capability_gap.{target}", self.gh.run)
            q.start()
            self.addCleanup(q.stop)
        q = patch("consumer.capability_gap.env_for", return_value={})
        q.start()
        self.addCleanup(q.stop)
        q = patch("consumer.poll._is_waiting", return_value=False)  # its label read (gh) is not the subject
        q.start()
        self.addCleanup(q.stop)

    def test_five_threads_one_issue_plus_instance_comments(self):
        results = []
        threads = [
            threading.Thread(target=lambda i=i: results.append(
                capability_gap.file_capability_gap("FLEET FAULT (Standard): gap", "body", instance=f"r{i}/x#1")))
            for i in range(5)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(self.gh.issues), 1)
        self.assertEqual(len(self.gh.comments), 4)
        self.assertEqual(len(set(results)), 1)

    def test_names_triggering_item_as_live_instance(self):
        capability_gap.file_capability_gap("FLEET FAULT (Standard): x", "body", instance="o/r#7")
        self.assertIn("### Live instances\n- o/r#7: leaves needs-human", self.gh.issues[0]["body"])

    def test_always_files_into_fleet(self):
        capability_gap.file_capability_gap("FLEET FAULT (Standard): other", "b", instance="some/other-repo#3")
        self.assertEqual(set(self.gh.repos) - {f"repos/{capability_gap.FLEET_REPO}/issues?state=open&per_page=100"},
                         {capability_gap.FLEET_REPO})

    def test_credentials_gap_from_any_repo_files_in_fleet(self):
        from pathlib import Path
        from consumer import credentials
        credentials._file_missing_readonly_issue("example-owner/biffo-template", "missing")
        self.assertEqual(len(self.gh.issues), 1)
        self.assertNotIn("example-owner/biffo-template", self.gh.repos)

    def test_fleet_capability_issue_skips_triage(self):
        with patch.object(poll, "check_ready_for_triage") as triage, \
                patch.object(poll, "check_issue_closure") as done:
            out = poll.dispatch_issue_triage(
                capability_gap.FLEET_REPO, 5, "FLEET FAULT (Standard): gap", "Blocker class: FLEET FAULT\n\nx", "main")
        triage.assert_not_called()
        done.assert_not_called()
        self.assertTrue(out.startswith("SKIPPED"))

    def test_non_fleet_issue_still_triaged(self):
        with patch.object(poll, "check_ready_for_triage", return_value="READY") as triage, \
                patch.object(poll, "check_issue_closure", return_value="OPEN"):
            poll.dispatch_issue_triage("example-owner/other", 5, "FLEET FAULT (Standard): gap", "b", "main")
        triage.assert_called_once()

    def test_marker_only_at_start_of_body(self):
        f = lambda body: capability_gap.is_fleet_capability_issue(capability_gap.FLEET_REPO, "x", body)
        m = capability_gap.CAPABILITY_MARKER
        self.assertTrue(f(f"{m}\n\nx"))
        self.assertTrue(f(f"<!-- k: 1 -->\n{m}\n\nx"))
        self.assertFalse(f(f"The comment quotes {m} in a paragraph."))
        self.assertFalse(f(f"Intro\n\n- {m}\n- other"))

    def test_marker_mentioned_in_body_goes_to_triage(self):
        with patch.object(poll, "check_ready_for_triage", return_value="READY") as triage, \
                patch.object(poll, "check_issue_closure", return_value="OPEN"):
            poll.dispatch_issue_triage(capability_gap.FLEET_REPO, 5, "Route", "Post\n\n- Blocker class: FLEET FAULT", "main")
        triage.assert_called_once()

    def _body_detected(self, file):
        file()
        self.assertEqual(len(self.gh.issues), 1)
        body = self.gh.issues[0]["body"]
        self.assertTrue(capability_gap.is_fleet_capability_issue(capability_gap.FLEET_REPO, "plain", body))

    def test_tmp_hygiene_body_detected(self):
        from consumer import tmp_hygiene
        self._body_detected(lambda: tmp_hygiene.file_headroom_issue("/tmp full"))

    def test_bounds_body_detected(self):
        from consumer import bounds
        self._body_detected(lambda: bounds.enforce("states", "no-such-state-xyz", "setter", "o/r", 1))

    def test_credentials_body_detected(self):
        from consumer import credentials
        self._body_detected(lambda: credentials._file_missing_readonly_issue("o/r", "missing"))


if __name__ == "__main__":
    unittest.main()


class FleetFaultTitleTest(unittest.TestCase):
    """ADR-0021: a fleet fault is titled `FLEET FAULT (<severity>): ...`, and the owner's grade holds."""

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        for p in (patch.dict(os.environ, {"FLEET_STATE_DIR": d.name}),
                  patch("consumer.capability_gap.env_for", return_value={})):
            p.start()
            self.addCleanup(p.stop)
        self.gh = FakeGitHub()
        p = patch("consumer.capability_gap.subprocess.run", self.gh.run)
        p.start()
        self.addCleanup(p.stop)

    def test_a_repeat_lands_on_the_open_fault_whatever_its_grade(self):
        self.gh.issues.append({"number": 7, "title": "FLEET FAULT (Low): the same fault", "body": "b",
                               "user": {"login": "biffo-fleet[bot]", "type": "Bot"}})
        got = capability_gap.file_capability_gap("FLEET FAULT (High): the same fault", "body", instance="o/r#1")
        self.assertEqual(got, 7)  # the owner's re-grade to Low stands: no second issue
        self.assertEqual(len(self.gh.issues), 1)
        self.assertEqual(self.gh.comments, ["7"])

    def test_only_the_four_severities_make_a_fault_title(self):
        for severity in capability_gap.SEVERITIES:
            title = f"FLEET FAULT ({severity}): x"
            self.assertTrue(capability_gap.is_fleet_capability_issue(capability_gap.FLEET_REPO, title, ""), title)
            self.assertEqual(capability_gap.fault_text(title), "x")
        for title in ("FLEET FAULT (Urgent): x", "CAPABILITY: x", "FLEET FAULT: x"):
            self.assertFalse(capability_gap.is_fleet_capability_issue(capability_gap.FLEET_REPO, title, ""), title)

    def test_every_fault_title_in_the_code_names_a_severity(self):
        import re
        from pathlib import Path

        root = Path(__file__).resolve().parent
        found = []
        for path in root.glob("*.py"):
            if path.name.startswith("test_"):
                continue
            for m in re.finditer(r"FLEET FAULT \(([A-Za-z]+)\)", path.read_text()):
                found.append((path.name, m.group(1)))
        self.assertTrue(found)
        self.assertEqual([f for f in found if f[1] not in capability_gap.SEVERITIES], [])

    def test_the_fleet_files_each_fault_at_its_recorded_severity(self):
        from consumer import credentials, escalate, no_verdict, precondition, retry

        self.assertTrue(escalate.gap_title("x").startswith("FLEET FAULT (Critical): "))
        self.assertTrue(no_verdict.GAP_TITLE.startswith("FLEET FAULT (High): "))
        self.assertTrue(retry.GAP_TITLE.startswith("FLEET FAULT (High): "))
        self.assertTrue(retry.FAULT_GAP_TITLE.startswith("FLEET FAULT (Standard): "))
        self.assertTrue(precondition.gap_title("closer", "BLOCKED", "d").startswith("FLEET FAULT (Standard): "))
        self.assertIn("FLEET FAULT (Critical): read-only GitHub App token", Path_text(credentials))


def Path_text(module) -> str:
    from pathlib import Path

    return Path(module.__file__).read_text()


class RetryFaultBodyTest(unittest.TestCase):
    """retry picks a fault's body by its title, with or without the `(owner/repo#N)` suffix: the severity's own
    parentheses (ADR-0021) must not be taken for that suffix."""

    def test_the_body_matches_the_title_with_and_without_its_suffix(self):
        from consumer import retry
        from consumer.transition import Item

        for title in (retry.FAULT_GAP_TITLE, f"{retry.FAULT_GAP_TITLE} (o/r#5)"):
            with self.subTest(title=title), \
                    patch("consumer.capability_gap.file_capability_gap", return_value=None) as filed:
                retry._file(title, Item("o/r", 5), "why")
                self.assertIn(retry._BODIES[retry.FAULT_GAP_TITLE], filed.call_args.args[1])
