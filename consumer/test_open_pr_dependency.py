import json
import unittest
from consumer.transition import Item
from unittest.mock import MagicMock, patch
from consumer.owner_comments import OwnerInput

from consumer import implement, open_pr_dependency as opd, triage
from verdict.triage_tokens import extract


def completed(returncode=0, stdout="", stderr=""):
    return MagicMock(returncode=returncode, stdout=stdout, stderr=stderr)


class DetectionTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.discard_pr.resolved_discards", return_value=[])  # its read: no resolved decision
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.triage.epic_issue_labels", return_value=set())
        p.start()
        self.addCleanup(p.stop)

    def test_body_keywords(self):
        for kw in ("Refs", "Fixes", "closes", "Resolves"):
            self.assertTrue(opd.pr_references_issue({"body": f"{kw} #554"}, 554))

    def test_body_does_not_match_longer_number_or_other_repo(self):
        self.assertFalse(opd.pr_references_issue({"body": "Refs #5541"}, 554))
        self.assertFalse(opd.pr_references_issue({"body": "Refs other/repo#554"}, 554))

    def test_branch_patterns(self):
        self.assertTrue(opd.pr_references_issue({"headRefName": "fleet/issue-554"}, 554))
        self.assertTrue(opd.pr_references_issue({"headRefName": "agent/554"}, 554))
        self.assertFalse(opd.pr_references_issue({"headRefName": "fleet/issue-5541"}, 554))
        self.assertFalse(opd.pr_references_issue({"headRefName": "agent/5541"}, 554))

    @patch("consumer.open_pr_dependency.env_for", return_value={})
    @patch("consumer.open_pr_dependency._run")
    def test_find_open_prs(self, mock_run, _env):
        mock_run.return_value = completed(0, json.dumps([
            {"number": 555, "body": "Refs #554", "headRefName": "x", "files": []},
            {"number": 600, "body": "", "headRefName": "y", "files": [{"path": "a/b.py"}]},
            {"number": 700, "body": "", "headRefName": "z", "files": []},
        ]))
        self.assertEqual(opd.find_open_prs_for_issue("o/r", 554, "t", "see a/b.py"), [555])

    @patch("consumer.open_pr_dependency.env_for", return_value={})
    @patch("consumer.open_pr_dependency._run")
    def test_file_mention_alone_is_not_a_match(self, mock_run, _env):
        # An issue named consumer/prosecutor_remaining_scope.py as context; a held PR
        # touched it -> depends-on on every claim, a deadlock.
        mock_run.return_value = completed(0, json.dumps([
            {"number": 62, "body": "Refs #53", "headRefName": "fleet/issue-53",
             "files": [{"path": "consumer/prosecutor_remaining_scope.py"}]},
        ]))
        self.assertEqual(opd.find_open_prs_for_issue(
            "o/r", 115, "t", "the fork already exists (`consumer/prosecutor_remaining_scope.py`)"), [])

    def test_refs_variants(self):
        for body in ("Refs: #554", "`Refs #554`", "**Refs** #554", "Refs `#554`", "Refs o/r#554"):
            self.assertTrue(opd.pr_references_issue({"body": body}, 554, "o/r"), body)
        self.assertFalse(opd.pr_references_issue({"body": "Refs x/y#554"}, 554, "o/r"))

    def test_issue_references_pr(self):
        prs = [{"number": 198, "body": "adds code", "headRefName": "x", "labels": []}]
        self.assertEqual(opd.select_linkable_prs(prs, 201, "t", "probably on an unmerged branch (PR #198)"), [198])

    def test_symbol_only_in_pr(self):
        def fake(args, env=None):
            if "grep" in args:
                return completed(1)
            return completed(0, "abc123 add handle_push_message\n")
        prs = [{"number": 104, "headRefName": "fleet/issue-83", "labels": []}]
        with patch("consumer.open_pr_dependency._run", side_effect=fake):
            self.assertEqual(opd.find_prs_introducing_symbols("/w", "main", prs, ["handle_push_message"]), [104])
        def present(args, env=None):
            return completed(0, "") if "grep" in args else completed(0, "x")
        with patch("consumer.open_pr_dependency._run", side_effect=present):
            self.assertEqual(opd.find_prs_introducing_symbols("/w", "main", prs, ["handle_push_message"]), [])

    def test_held_pr_not_linked(self):
        prs = [{"number": 62, "body": "Refs #53", "headRefName": "fleet/issue-53",
                "labels": [{"name": "needs-human"}]}]
        self.assertEqual(opd.select_linkable_prs(
            prs, 115, "t", "see PR #62 and `consumer/prosecutor_remaining_scope.py`"), [])

    def test_held_pr_referencing_the_issue_is_linked(self):
        prs = [{"number": 555, "body": "Refs #554", "headRefName": "x", "labels": [{"name": "needs-human"}]}]
        self.assertEqual(opd.select_linkable_prs(prs, 554, "t", "b", "o/r"), [555])

    def test_parse_missing_symbols(self):
        self.assertEqual(opd.parse_missing_symbols("### Missing symbol: `handle_push_message`\n### Missing symbol: x.py"),
                         ["handle_push_message", "x.py"])

    def test_empty_missing_symbol_heading_is_absent(self):
        for gap in ("\n", "\n\n", "  \t\n\n", "\r\n\r\n", " `\n", " ``\n"):
            text = f"### Missing symbol:{gap}VERDICT: BLOCKED_ON"
            self.assertEqual(opd.parse_missing_symbols(text), [], repr(text))
        self.assertEqual(opd.parse_missing_symbols("### Missing symbol: `foo\nVERDICT: BLOCKED_ON`"), ["foo"])
        self.assertEqual(opd.parse_missing_symbols(
            "### Missing symbol:\n### Missing symbol:\t`bar`\r\nVERDICT: BLOCKED_ON"), ["bar"])

    @patch("consumer.open_pr_dependency.depend_on_open_pr", return_value=True)
    @patch("consumer.open_pr_dependency.list_open_prs",
           return_value=[{"number": 104, "headRefName": "fleet/issue-83", "labels": []}])
    def test_route_missing_symbols_waits_on_pr(self, _l, dep):
        def fake(args, env=None):
            if "grep" in args:
                return completed(1)
            return completed(0, "abc add handle_push_message\n")
        with patch("consumer.open_pr_dependency._run", side_effect=fake), \
             patch("consumer.open_pr_dependency.env_for", return_value={}):
            out = opd.route_missing_symbols("o/r", 108, "/w", "main", ["handle_push_message"],
                                            on_failed=self.fail)
        self.assertIn("#104", out)
        self.assertEqual(dep.call_args.args[:3], ("o/r", 108, 104))

    @patch("consumer.triage.cleanup")
    @patch("consumer.triage.write_dispatch_status")
    @patch("consumer.triage.checkout_pr")
    @patch("consumer.triage.owner_input", return_value=OwnerInput([], ""))
    @patch("consumer.triage.fetch_referenced_specs_section", return_value="")
    @patch("consumer.triage.load_enabled_repos", return_value=[])
    @patch("consumer.triage.route_to_open_pr", return_value=None)
    @patch("consumer.triage.route_missing_symbols", return_value="BLOCKED_ON open PR(s) #104: wait recorded")
    def test_triage_not_ready_with_missing_symbol_waits(self, route, *_):
        with patch("consumer.triage.run_triage_check",
                   return_value=("NOT_READY", "### Missing symbol: handle_push_message")):
            out = triage.check_ready_for_triage("o/r", 108, "t", "b", "main")
        self.assertIn("#104", out)
        self.assertEqual(route.call_args.args[4], ["handle_push_message"])

    @patch("consumer.open_pr_dependency.env_for", return_value={})
    @patch("consumer.open_pr_dependency._run")
    def test_depend_refuses_held_pr(self, mock_run, _env):
        mock_run.return_value = completed(0, json.dumps({"labels": [{"name": "waiting"}]}))
        self.assertFalse(opd.depend_on_open_pr("o/r", 115, 62))

    @patch("consumer.open_pr_dependency.env_for", return_value={})
    @patch("consumer.open_pr_dependency._run", return_value=completed(1))
    def test_read_failure_is_could_not_read_not_no_match(self, _run, _env):
        # Not "no open PR": the implementer would open a second PR for work already in one (#1165).
        from consumer.reads import COULD_NOT_READ

        self.assertIs(opd.find_open_prs_for_issue("o/r", 1), COULD_NOT_READ)

    def test_parse_blocked_on(self):
        self.assertEqual(opd.parse_blocked_on("x\n### Blocked on: #198\n### Blocked on: #198\n"), [198])
        self.assertEqual(opd.parse_blocked_on("nothing"), [])

    def test_empty_blocked_on_heading_is_absent(self):
        for gap in ("\n", "\n\n", "  \t\n\n", "\r\n\r\n"):
            for ref in ("#123", "`o/r#123`"):
                text = f"### Blocked on:{gap}{ref}\nVERDICT: BLOCKED_ON"
                self.assertEqual(opd.parse_blocked_on(text), [], repr(text))
                self.assertEqual(opd.parse_blocked_targets(text, "o/r"), [], repr(text))
        text = "### Blocked on:\n### Blocked on:\t#7\r\nVERDICT: BLOCKED_ON"
        self.assertEqual(opd.parse_blocked_on(text), [7])
        self.assertEqual(opd.parse_blocked_targets(text, "o/r"), ["#7"])

    def test_blocked_on_token_extracts(self):
        self.assertEqual(extract("reasoning\nVERDICT: BLOCKED_ON"), "BLOCKED_ON")


class RoutingTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.discard_pr.resolved_discards", return_value=[])  # its read: no resolved decision
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.triage.epic_issue_labels", return_value=set())
        p.start()
        self.addCleanup(p.stop)

    @patch("consumer.open_pr_dependency._pr_held_live", return_value=False)
    @patch("consumer.open_pr_dependency.env_for", return_value={})
    @patch("consumer.open_pr_dependency._run", return_value=completed(0))
    @patch("consumer.waiting.wait_on", return_value=True)
    def test_depend_on_open_pr_records_a_wait(self, wait, _run, _env, _held):
        self.assertTrue(opd.depend_on_open_pr("o/r", 554, 555))
        wait.assert_called_once()
        self.assertEqual(wait.call_args.args[:2], (Item("o/r", 554), [555]))

    @patch("consumer.open_pr_dependency._pr_held_live", return_value=False)
    @patch("consumer.open_pr_dependency.env_for", return_value={})
    @patch("consumer.open_pr_dependency._run", return_value=completed(0))
    @patch("consumer.waiting.wait_on", return_value=False)
    def test_refused_wait_is_not_commented(self, wait, run, _env, _held):
        self.assertFalse(opd.depend_on_open_pr("o/r", 554, 555))
        run.assert_not_called()

    @patch("consumer.closure.owner_input", return_value=OwnerInput([], ""))
    def test_closure_pending_path_records_a_wait(self, _o):
        from pathlib import Path
        from consumer import closure
        text = "### Pending\n- x -- waits on: o/x#9\nVERDICT: UNVERIFIED"
        with patch("consumer.closure.env_for"), patch("consumer.closure.install_dependencies"), \
             patch("consumer.closure.cleanup"), patch("consumer.closure.checkout_pr", return_value=Path("/tmp/w")), \
             patch("consumer.closure.write_dispatch_status"), \
             patch("consumer.closure.run_closure_check", return_value=("UNVERIFIED", text)), \
             patch("consumer.transition._write_issue", return_value=True), \
             patch("consumer.epic.load_enabled_repos", return_value=frozenset({"o/r", "o/x"})), \
             patch("consumer.closure.post_issue_comment"), \
             patch("consumer.waiting.wait_on", return_value=True) as wait:
            closure.check_issue_closure("o/r", 5, "t", "b", "main")
        self.assertEqual(wait.call_args.args[:2], (Item("o/r", 5), ["o/x#9"]))

    @patch("consumer.triage.checkout_pr")
    @patch("consumer.triage.route_to_open_pr", return_value="BLOCKED_ON open PR(s) #555: wait recorded")
    def test_triage_skips_agent_when_pr_open(self, _route, mock_checkout):
        out = triage.check_ready_for_triage("o/r", 554, "t", "b", "main")
        self.assertTrue(out.startswith("BLOCKED_ON"))
        mock_checkout.assert_not_called()

    @patch("consumer.issue_state.current_issue_labels", return_value={"waiting"})
    @patch("consumer.transition._write_issue")
    @patch("consumer.implement.checkout_new_branch")
    @patch("consumer.implement.route_to_open_pr", return_value="BLOCKED_ON open PR(s) #555: wait recorded")
    def test_implementer_does_not_run_when_pr_open(self, _route, mock_checkout, mock_state, _labels):
        out = implement.implement_issue("o/r", 554, "t", "b", "main")
        self.assertTrue(out.startswith("BLOCKED_ON"))
        mock_checkout.assert_not_called()
        mock_state.assert_not_called()  # wait_on already moved it out of in-progress

    @patch("consumer.triage.cleanup")
    @patch("consumer.triage.write_dispatch_status")
    @patch("consumer.triage.checkout_pr")
    @patch("consumer.triage.owner_input", return_value=OwnerInput([], ""))
    @patch("consumer.triage.depend_on_target", return_value=True)
    @patch("consumer.triage.run_triage_check", return_value=("BLOCKED_ON", "lives in PR\n### Blocked on: #198"))
    @patch("consumer.triage.route_to_open_pr", return_value=None)
    def test_triage_blocked_on_verdict_applies_depends_on(self, _r, _run, mock_dep, *_):
        out = triage.check_ready_for_triage("o/r", 201, "t", "b", "main")
        self.assertIn("BLOCKED_ON", out)
        mock_dep.assert_called_once_with("o/r", 201, "#198", "named by triage")


class TriageAndTemplateRoutingTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.discard_pr.resolved_discards", return_value=[])  # its read: no resolved decision
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.triage.epic_issue_labels", return_value=set())
        p.start()
        self.addCleanup(p.stop)

    def _edits(self, is_run):
        return [c.args[0] for c in is_run.call_args_list if c.args[0][:3] == ["gh", "issue", "edit"]]

    @patch("consumer.open_pr_dependency._pr_held_live", return_value=False)
    @patch("consumer.waiting.wait_on", return_value=True)
    @patch("consumer.open_pr_dependency.env_for", return_value={})
    @patch("consumer.open_pr_dependency._run", return_value=completed(0))
    @patch("consumer.triage.cleanup")
    @patch("consumer.triage.run_triage_check",
           return_value=("BLOCKED_ON", "fix lives in a PR\n### Blocked on: #555\nVERDICT: BLOCKED_ON"))
    @patch("consumer.triage.checkout_pr")
    @patch("consumer.triage.write_dispatch_status")
    @patch("consumer.triage.owner_input", return_value=OwnerInput([], ""))
    @patch("consumer.triage.fetch_referenced_specs_section", return_value="")
    @patch("consumer.triage.load_enabled_repos", return_value=[])
    def test_triage_blocked_on_records_a_wait(self, *mocks):
        wait = mocks[9]
        with patch("consumer.open_pr_dependency.list_open_prs", return_value=[]):  # its read: no open PR links it
            outcome = triage.check_ready_for_triage("o/r", 554, "t", "b", "main")
        self.assertIn("wait recorded", outcome)
        self.assertEqual(wait.call_args.args[:2], (Item("o/r", 554), ["#555"]))

    @patch("consumer.extensions.biffo.template_routing.env_for", return_value={})
    @patch("consumer.extensions.biffo.template_routing._run", return_value=completed(0))
    @patch("consumer.waiting.wait_on", return_value=True)
    def test_template_link_records_a_wait(self, wait, _run, _env):
        from consumer.extensions.biffo import template_routing
        self.assertTrue(template_routing.link_dependency("o/r", 7, 12))
        self.assertEqual(wait.call_args.args[:2], (Item("o/r", 7), ["example-owner/biffo-template#12"]))

    @patch("consumer.extensions.biffo.template_routing.env_for", return_value={})
    @patch("consumer.extensions.biffo.template_routing._run", return_value=completed(0))
    @patch("consumer.waiting.wait_on", return_value=False)
    def test_template_link_refused_wait_posts_nothing(self, wait, run, _env):
        from consumer.extensions.biffo import template_routing
        self.assertFalse(template_routing.link_dependency("o/r", 7, 12))
        self.assertFalse([c for c in run.call_args_list if "comment" in c.args[0]])


class BlockedOnIssuesAndReleasesTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.discard_pr.resolved_discards", return_value=[])  # its read: no resolved decision
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.waiting.unacted_answer", return_value=None)
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.triage.epic_issue_labels", return_value=set())
        p.start()
        self.addCleanup(p.stop)

    def test_parse_targets(self):
        t = "### Blocked on: #2177\n### Blocked on: `o/r#5`\n### Blocked on: other/x#9\n### Blocked on: #2177"
        self.assertEqual(opd.parse_blocked_targets(t, "O/R"), ["#2177", "#5", "other/x#9"])

    def test_empty_unresolved_heading_is_absent(self):
        for gap in ("\n", "\n\n", "  \t\n\n", "\r\n\r\n"):
            text = f"### Unresolved prerequisite:{gap}VERDICT: BLOCKED_ON"
            self.assertEqual(opd.parse_unresolved_prerequisites(text), [], repr(text))
        self.assertEqual(opd.parse_unresolved_prerequisites(
            "### Unresolved prerequisite:\n### Unresolved prerequisite:\tsdk-v9.9.9\r\nVERDICT: BLOCKED_ON"),
            ["sdk-v9.9.9"])

    @patch("consumer.transition._write_issue")
    @patch("consumer.triage.post_issue_comment")
    @patch("consumer.triage.depend_on_target", return_value=True)
    @patch("consumer.triage.cleanup")
    @patch("consumer.triage.write_dispatch_status")
    @patch("consumer.triage.checkout_pr")
    @patch("consumer.triage.owner_input", return_value=OwnerInput([], ""))
    @patch("consumer.triage.fetch_referenced_specs_section", return_value="")
    @patch("consumer.triage.load_enabled_repos", return_value=[])
    @patch("consumer.triage.route_to_open_pr", return_value=None)
    @patch("consumer.triage.resolve_release_prerequisites", return_value=[])
    def _run_triage(self, text, _res, mock_route, _l, _s, _o, _c, _w, _cl, mock_dep, mock_post, mock_state):
        with patch("consumer.triage.run_triage_check", return_value=("BLOCKED_ON", text)):
            out = triage.check_ready_for_triage("o/r", 1, "t", "b", "main")
        return out, mock_dep, mock_post, mock_state

    def test_issue_and_release_targets_depend_without_ask(self):
        out, dep, post, state = self._run_triage("until #5 closes\n### Blocked on: #5\n### Blocked on: o/sdk#2178")
        self.assertEqual([c.args[2] for c in dep.call_args_list], ["#5", "o/sdk#2178"])
        post.assert_not_called()
        state.assert_not_called()
        self.assertIn("wait recorded", out)

    def test_unresolvable_prerequisite_asks_naming_it(self):
        out, dep, post, state = self._run_triage("### Unresolved prerequisite: sdk-v9.9.9 on PyPI")
        dep.assert_not_called()
        state.assert_called_once()
        self.assertIn("sdk-v9.9.9 on PyPI", post.call_args.args[2])
        self.assertIn("unresolvable", out)

    @patch("consumer.open_pr_dependency.env_for", return_value={})
    @patch("consumer.open_pr_dependency._run", return_value=completed(0))
    @patch("consumer.open_pr_dependency._pr_held_live", return_value=False)
    @patch("consumer.waiting.wait_on", return_value=True)
    def test_depend_on_target_routes_and_comments_once(self, wait, _h, run, _e):
        self.assertTrue(opd.depend_on_target("o/r", 1, "o/sdk#2178"))
        wait.assert_called_once()
        self.assertEqual(wait.call_args.args[:2], (Item("o/r", 1), ["o/sdk#2178"]))
        self.assertEqual(run.call_count, 1)


class ReleaseResolutionTest(unittest.TestCase):
    def _gh(self, mapping):
        def fake(args, env=None):
            if args[1:3] == ["issue", "list"]:
                return completed(0, json.dumps(mapping.get("list", [])))
            if args[1:3] == ["issue", "view"]:
                v = mapping.get(int(args[3]))
                return completed(0, json.dumps(v)) if v else completed(1)
            return completed(1)
        return fake

    @patch("consumer.open_pr_dependency.env_for", return_value={})
    def test_release_tag_in_open_issue_resolves(self, _e):
        m = {"list": [{"number": 2178, "title": "SDK auto-release", "body": "publishes sdk-v1.8.0",
                       "author": {"login": "app/biffo-fleet"}}]}
        with patch("consumer.open_pr_dependency._run", side_effect=self._gh(m)):
            self.assertEqual(opd.resolve_release_prerequisites(
                "o/r", 2174, "needs sdk-v1.8.0", ["sdk-v1.8.0 on PyPI"]), ["#2178"])

    @patch("consumer.open_pr_dependency.env_for", return_value={})
    def test_referenced_open_release_issue_resolves(self, _e):
        m = {2178: {"number": 2178, "title": "SDK auto-release", "state": "OPEN"},
             2177: {"number": 2177, "title": "Refactor thing", "state": "OPEN"}}
        with patch("consumer.open_pr_dependency._run", side_effect=self._gh(m)):
            self.assertEqual(opd.resolve_release_prerequisites(
                "o/r", 2174, "see #2177 and #2178 for context", ["sdk-v1.8.0 on PyPI"]), ["#2178"])

    @patch("consumer.open_pr_dependency.env_for", return_value={})
    def test_nothing_resolves(self, _e):
        with patch("consumer.open_pr_dependency._run", side_effect=self._gh({})):
            self.assertEqual(opd.resolve_release_prerequisites("o/r", 1, "x", ["sdk-v9.9.9"]), [])


class RetriggerWaitingTest(unittest.TestCase):
    @patch("consumer.poll.check_ready_for_triage")
    @patch("consumer.waiting.open_waits", return_value=["o/r#1524"])
    def test_owner_retrigger_with_open_wait_skips_triage(self, _o, mock_triage):
        from consumer import poll
        self.assertIsNone(poll.retriage_parked_issue("o/r", 1527, "t", "b", "main", "ctx"))
        mock_triage.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class BlockedOnWaitNeverStatelessTest(unittest.TestCase):
    """A BLOCKED_ON whose wait cannot be recorded must leave the issue with a state."""

    def setUp(self):
        p = patch("consumer.discard_pr.resolved_discards", return_value=[])  # its read: no resolved decision
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.waiting.unacted_answer", return_value=None)
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.triage.epic_issue_labels", return_value=set())
        p.start()
        self.addCleanup(p.stop)

    @patch("consumer.open_pr_dependency.env_for", return_value={})
    @patch("consumer.open_pr_dependency._run", return_value=completed(0))
    @patch("consumer.open_pr_dependency._pr_held_live", return_value=True)
    @patch("consumer.waiting.wait_on", return_value=True)
    def test_held_pr_records_a_wait_without_a_label(self, wait, _held, run, _env):
        self.assertTrue(opd.depend_on_target("o/r", 661, "#655"))
        self.assertEqual(wait.call_args.args[:2], (Item("o/r", 661), ["#655"]))
        self.assertFalse([c for c in run.call_args_list if "edit" in c.args[0]])  # no depends-on label

    def _triage(self, text, dep_ok, body="b", labels=frozenset(), pr_view=None):
        decide = MagicMock()
        decide.return_value.describe.return_value = "labelled needs-human"
        patches = [
            patch("consumer.triage.cleanup"), patch("consumer.triage.write_dispatch_status"),
            patch("consumer.triage.checkout_pr"),
            patch("consumer.triage.owner_input", return_value=OwnerInput([], "")),
            patch("consumer.triage.fetch_referenced_specs_section", return_value=""),
            patch("consumer.triage.load_enabled_repos", return_value=[]),
            patch("consumer.triage.route_to_open_pr", return_value=None),
            patch("consumer.triage.depend_on_target", return_value=dep_ok),
            patch("consumer.triage.run_triage_check", return_value=("BLOCKED_ON", text)),
            patch("consumer.triage.decide", decide),
            patch("consumer.issue_state.current_issue_labels", return_value=set(labels)),
            patch("consumer.open_pr_dependency.env_for", return_value={}),
            patch("consumer.open_pr_dependency._run",
                  return_value=pr_view or completed(1)),
            patch("consumer.triage.apply_route", return_value=True),
        ]
        mocks = [p.start() for p in patches]
        self.addCleanup(lambda: [p.stop() for p in patches])
        out = triage.check_ready_for_triage("o/r", 661, "t", body, "main")
        self.dep = mocks[7]
        return out, decide, mocks[-1]

    def test_failed_wait_without_state_escalates_to_needs_human(self):
        out, decide, _ = self._triage("### Blocked on: #655", False)
        decide.assert_called_once()
        self.assertIn("#655", decide.call_args.kwargs["fallback_comment"])
        self.assertIn("needs-human", out)

    def test_failed_wait_with_a_state_is_not_escalated_twice(self):
        _, decide, _ = self._triage("### Blocked on: #655", False, labels={"needs-human"})
        decide.assert_not_called()

    def test_fork_whose_parent_pr_is_merged_is_ready(self):
        body = "scope\n<!-- remaining-scope-fork parent:647 hash:abc123 -->"
        with patch("consumer.waiting.is_met", return_value=True):  # a merged PR is closed
            out, decide, route = self._triage("### Blocked on: #655", False, body=body)
        self.assertTrue(out.startswith("READY"), out)
        self.assertEqual(route.call_args.args[:2], ("triage", "READY"))
        decide.assert_not_called()

    def test_every_target_closed_routes_ready_with_no_wait(self):
        with patch("consumer.waiting.is_met", return_value=True):
            out, decide, route = self._triage("### Blocked on: example-org/example-platform#1457\n### Blocked on: #9", True)
        dep = self.dep
        self.assertTrue(out.startswith("READY"), out)
        self.assertEqual(route.call_args.args[:2], ("triage", "READY"))
        dep.assert_not_called()
        decide.assert_not_called()

    def test_only_the_open_target_is_waited_on(self):
        met = lambda t, *_: t[1] == 9  # noqa: E731
        with patch("consumer.waiting.is_met", side_effect=met):
            out, decide, route = self._triage("### Blocked on: #9\n### Blocked on: #10", True)
        dep = self.dep
        self.assertEqual([c.args[2] for c in dep.call_args_list], ["#10"])

    def test_every_wait_failed_path_goes_through_the_escalating_helper(self):
        import inspect
        import re
        src = inspect.getsource(triage)
        helper = inspect.getsource(triage._blocked_outcome)
        outside = src.replace(helper, "")
        self.assertNotIn("wait FAILED", outside)
        # The open-PR and missing-symbol routes build no failure outcome of their own: the caller routes it.
        self.assertNotIn("wait FAILED", inspect.getsource(opd))
