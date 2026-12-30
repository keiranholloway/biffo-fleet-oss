"""Issue-list de-duplication markers and titles are trusted only from the fleet (a title, a hand-filed template
issue, or an issue something waits on, also from an owner): on a public repo anyone can open an issue that carries
them, and so suppress the real filing or redirect to their own."""

import json
import os
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from consumer import (
    capability_gap,
    checks,
    closure,
    edge_deploy,
    merged_check,
    open_pr_dependency,
    prosecutor_remaining_scope,
)
from consumer.extensions.biffo import core_upgrade
from consumer.extensions.biffo import template_routing as tr

REPO = "o/r"
APP = "biffo-fleet[bot]"
GENUINE, FORGED = 7, 66
PATH = "infra/x.tf"
TITLE = "FLEET FAULT (Standard): no token"
GAP_MARKER = "<!-- bounds-refusal:states:x -->"
FLEET = ("app/biffo-fleet", "example-fleet-bot", "example-legacy-bot")
OWNER = "example-owner"
# `biffo-fleet` bare is a user account anyone could register; None: no readable author.
STRANGERS = ("stranger", "biffo-fleet", "app/someone-else", None)


def issue(number, body="", title="t", login="app/biffo-fleet", association="NONE", state="OPEN"):
    return {
        "number": number,
        "title": title,
        "body": body,
        "state": state,
        "login": login,
        "association": association,
        "closedAt": None,
        "labels": [],
    }


def gh_list(rows):
    """`gh issue list --json <fields>`: only the fields asked for come back, and never an author association."""

    def run(args, **_kw):
        fields = args[args.index("--json") + 1].split(",")
        out = []
        for r in rows:
            full = {
                **r,
                "author": {"login": r["login"], "is_bot": r["login"].startswith("app/")} if r["login"] else None,
            }
            out.append({k: full[k] for k in fields})
        return subprocess.CompletedProcess(args, 0, json.dumps(out), "")

    return run


class Case(unittest.TestCase):
    def setUp(self):
        for module in (
            "merged_check",
            "prosecutor_remaining_scope",
            "capability_gap",
            "checks",
            "edge_deploy",
            "open_pr_dependency",
            "extensions.biffo.core_upgrade",
            "extensions.biffo.template_routing",
        ):
            p = patch(f"consumer.{module}.env_for", return_value={})
            p.start()
            self.addCleanup(p.stop)


class MergedCheckTest(Case):
    def find(self, *rows):
        with patch("consumer.merged_check._run", side_effect=gh_list(rows)):
            return merged_check.find_open_tracking_issue(REPO, "ci")

    def row(self, login, **kw):
        return issue(GENUINE, merged_check.marker_for(REPO, "ci"), login=login, **kw)

    def test_a_forged_marker_does_not_count_as_tracked(self):
        for login in (*STRANGERS, OWNER):  # the marker is the fleet's own
            with self.subTest(login=login):
                self.assertIs(self.find(self.row(login)), False)

    def test_the_fleets_own_marker_counts(self):
        for login in FLEET:
            with self.subTest(login=login):
                self.assertIs(self.find(self.row("stranger"), self.row(login)), True)

    def test_a_strangers_issue_does_not_suppress_the_filing(self):
        with (
            patch("consumer.merged_check._run", side_effect=gh_list([self.row("stranger")])),
            patch("consumer.merged_check.failed_check_details", return_value=[{"name": "ci", "detail": "d"}]),
            patch("consumer.merged_check.required_check_contexts", return_value=set()),
            patch("consumer.merged_check.file_red_check_issue", return_value=True) as file,
        ):
            merged_check.check_merged_pr(REPO, 3, "abc", "main")
        file.assert_called_once()


class RemainingScopeForkTest(Case):
    def find(self, *rows):
        with patch("consumer.prosecutor_remaining_scope._run", side_effect=gh_list(rows)):
            return prosecutor_remaining_scope.find_existing_fork(REPO, "Handle empty payloads", "abc123")

    def marked(self, number, login):
        return issue(number, prosecutor_remaining_scope.fork_marker(1, "abc123"), title="other", login=login)

    def titled(self, number, login):
        return issue(number, title="handle  EMPTY payloads!", login=login)

    def test_forged_hash_and_title_are_ignored(self):
        for login in STRANGERS:
            with self.subTest(login=login):
                self.assertIsNone(self.find(self.marked(FORGED, login), self.titled(FORGED, login)))

    def test_the_genuine_issue_wins_over_an_earlier_forgery(self):
        for login in FLEET:
            for make in (self.marked, self.titled):
                with self.subTest(login=login, by=make.__name__):
                    self.assertEqual(self.find(make(FORGED, "stranger"), make(GENUINE, login)), GENUINE)

    def test_an_owner_filed_title_counts_but_an_owners_marker_does_not(self):
        self.assertEqual(self.find(self.titled(GENUINE, OWNER)), GENUINE)
        self.assertIsNone(self.find(self.marked(GENUINE, OWNER)))


class CapabilityGapTest(Case):
    def setUp(self):
        super().setUp()
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        p = patch.dict(os.environ, {"FLEET_STATE_DIR": d.name})
        p.start()
        self.addCleanup(p.stop)
        self.rows, self.writes = [], []
        p = patch("consumer.capability_gap._run", side_effect=self.gh)
        p.start()
        self.addCleanup(p.stop)

    def gh(self, args, **_kw):
        """The REST list through `--jq`: the author comes back only when the query asks for it."""
        if args[:2] == ["gh", "api"]:
            jq = args[args.index("--jq") + 1]
            lines = []
            for r in self.rows:
                row = {k: r[k] for k in ("number", "title", "body")}
                if "author_association" in jq:
                    row["author_association"] = r["association"]
                if "user" in jq:
                    login = r["login"]
                    user = {"login": login, "type": "Bot" if login == APP else "User", "id": 5}
                    row["user"] = {k: v for k, v in user.items() if f".user.{k}" in jq}
                lines.append(json.dumps(row))
            return subprocess.CompletedProcess(args, 0, "\n".join(lines), "")
        self.writes.append(args[1:4])
        return subprocess.CompletedProcess(args, 0, "https://github.com/x/y/issues/100\n", "")

    def row(self, number, login, by, **kw):
        if by == "title":
            return issue(number, title=TITLE, login=login, **kw)
        return issue(number, GAP_MARKER, title="other", login=login, **kw)

    def file(self):
        return capability_gap.file_capability_gap(TITLE, "body", marker=GAP_MARKER)

    def test_a_forged_title_or_marker_does_not_suppress_the_filing(self):
        for login in ("stranger", "biffo-fleet", None):
            for by in ("title", "marker"):
                with self.subTest(login=login, by=by):
                    self.rows, self.writes = [self.row(FORGED, login, by)], []
                    self.assertEqual(self.file(), 100)
                    self.assertEqual([w[:2] for w in self.writes], [["issue", "create"]])

    def test_the_genuine_issue_wins_over_an_earlier_forgery(self):
        for login in (APP, "example-fleet-bot", "example-legacy-bot"):
            for by in ("title", "marker"):
                with self.subTest(login=login, by=by):
                    self.rows, self.writes = [self.row(FORGED, "stranger", by), self.row(GENUINE, login, by)], []
                    self.assertEqual(self.file(), GENUINE)
                    self.assertEqual(self.writes, [["issue", "comment", str(GENUINE)]])

    def test_an_owner_filed_title_counts_but_an_owners_marker_does_not(self):
        for login, association in ((OWNER, "NONE"), ("maintainer", "COLLABORATOR")):
            with self.subTest(login=login):
                self.rows = [self.row(GENUINE, login, "title", association=association)]
                self.assertEqual(self.file(), GENUINE)
                self.rows = [self.row(GENUINE, login, "marker", association=association)]
                self.assertEqual(self.file(), 100)

    def test_the_open_issue_list_leaves_out_strangers(self):
        self.rows = [self.row(FORGED, "stranger", "title"), self.row(GENUINE, APP, "title")]
        self.assertEqual([i["number"] for i in capability_gap.list_open_issues()], [GENUINE])


class TemplateRoutingTest(Case):
    def run_with(self, rows, call):
        with patch("consumer.extensions.biffo.template_routing._run", side_effect=gh_list(rows)):
            return call()

    def existing(self, *rows, pr=False):
        return self.run_with(rows, lambda: tr.find_existing_issue(REPO, 5, pr=pr))

    def naming(self, *rows):
        return self.run_with(rows, lambda: tr.find_issue_naming_paths([PATH]))

    def test_a_forged_routing_marker_is_ignored(self):
        for pr in (False, True):
            for login in (*STRANGERS, OWNER):  # the marker is the fleet's own
                for state in ("OPEN", "CLOSED"):
                    with self.subTest(pr=pr, login=login, state=state):
                        row = issue(FORGED, tr.marker(REPO, 5, pr), login=login, state=state)
                        self.assertIsNone(self.existing(row, pr=pr))

    def test_the_genuine_routing_issue_wins_over_a_forgery(self):
        mark = tr.marker(REPO, 5)
        for login in FLEET:
            with self.subTest(login=login):
                self.assertEqual(
                    self.existing(
                        issue(FORGED, mark, login="stranger"), issue(GENUINE, mark, login=login, state="CLOSED")
                    ),
                    GENUINE,
                )

    def test_a_strangers_issue_naming_the_paths_is_ignored(self):
        for login in STRANGERS:
            with self.subTest(login=login):
                self.assertIsNone(self.naming(issue(FORGED, PATH, login=login)))

    def test_a_fleet_or_owner_issue_naming_the_paths_wins_over_a_forgery(self):
        for login in (*FLEET, OWNER):
            with self.subTest(login=login):
                self.assertEqual(
                    self.naming(issue(FORGED, PATH, login="stranger"), issue(GENUINE, PATH, login=login)), GENUINE
                )

    def test_a_strangers_recently_closed_issue_is_not_reused(self):
        row = issue(FORGED, PATH, login="stranger", state="CLOSED")
        row["closedAt"] = (datetime.now(UTC) - timedelta(days=1)).isoformat()
        with patch("consumer.waiting.read_target") as read:
            self.assertIsNone(self.naming(row))
        read.assert_not_called()


class EdgeDeployTest(Case):
    def creates(self, *rows):
        calls, listing = [], gh_list(rows)

        def run(args, **kw):
            calls.append(args[1:3])
            if args[1:3] == ["issue", "list"]:
                done = listing(args)
                if "--jq" in args:  # `.[].title`: bare titles, one a line
                    done.stdout = "\n".join(r["title"] for r in json.loads(done.stdout))
                return done
            return subprocess.CompletedProcess(args, 0, "", "")

        with patch("consumer.edge_deploy.subprocess.run", side_effect=run):
            edge_deploy._file_issue_once("boom")
        return calls.count(["issue", "create"])

    def row(self, number, login):
        return issue(number, title=edge_deploy.ISSUE_TITLE, login=login)

    def test_a_forged_title_does_not_suppress_the_filing(self):
        for login in STRANGERS:
            with self.subTest(login=login):
                self.assertEqual(self.creates(self.row(FORGED, login)), 1)

    def test_a_fleet_or_owner_issue_counts_beside_a_forgery(self):
        for login in (*FLEET, OWNER):
            with self.subTest(login=login):
                self.assertEqual(self.creates(self.row(FORGED, "stranger"), self.row(GENUINE, login)), 0)


class StalenessIssueTest(Case):
    def find(self, *rows):
        with patch("consumer.extensions.biffo.core_upgrade.run_bounded", side_effect=gh_list(rows)):
            return core_upgrade.open_staleness_issue(REPO)

    def row(self, number, login):
        return issue(number, title="core staleness: r is behind biffo-template", login=login)

    def test_a_forged_title_is_ignored(self):
        for login in STRANGERS:
            with self.subTest(login=login):
                self.assertIsNone(self.find(self.row(FORGED, login)))

    def test_the_genuine_issue_wins_over_an_earlier_forgery(self):
        for login in (*FLEET, OWNER):  # the template's staleness workflow files with the App's token
            with self.subTest(login=login):
                self.assertEqual(self.find(self.row(1, "stranger"), self.row(GENUINE, login)), GENUINE)


class ResyncIssueTest(Case):
    def open_issue(self, login, association="NONE", title="plugin resync: foo"):
        """A REST row, as `repos/{repo}/issues` returns it."""
        user = {"login": login, "type": "Bot" if login == APP else "User", "id": 5} if login else None
        return {"number": FORGED, "title": title, "labels": [], "user": user, "author_association": association}

    def found(self, *rows):
        done = subprocess.CompletedProcess([], 0, json.dumps(rows), "")
        with patch("consumer.checks._gh", return_value=done):
            return checks._open_resync_issue(REPO, ["foo"])

    def test_a_forged_title_does_not_suppress_the_resync(self):
        for login in ("stranger", "biffo-fleet", None):
            for title in ("plugin resync: foo", "plugin staleness: r/foo is behind foo"):
                with self.subTest(login=login, title=title):
                    self.assertIs(self.found(self.open_issue(login, title=title)), False)

    def test_a_fleet_or_owner_issue_counts_beside_a_forgery(self):
        genuine = [
            (APP, "NONE"),
            ("example-fleet-bot", "COLLABORATOR"),
            ("example-legacy-bot", "NONE"),
            (OWNER, "NONE"),
            ("maintainer", "MEMBER"),
        ]
        for login, association in genuine:
            with self.subTest(login=login):
                self.assertIs(self.found(self.open_issue("stranger"), self.open_issue(login, association)), True)


class CoveringItemTest(Case):
    SUBJECT = "read the other account's data using the Google variables"

    def find(self, *rows):
        listing = gh_list(rows)
        with patch("consumer.waiting._gh_json", side_effect=lambda _repo, args: json.loads(listing(args).stdout)):
            return closure._covering_item(REPO, 1, self.SUBJECT)

    def row(self, number, login):
        return issue(number, self.SUBJECT, login=login)

    def test_a_strangers_overlapping_issue_is_not_waited_on(self):
        for login in STRANGERS:
            with self.subTest(login=login):
                self.assertIsNone(self.find(self.row(FORGED, login)))

    def test_a_fleet_or_owner_issue_is_found_past_a_forgery(self):
        for login in (*FLEET, OWNER):
            with self.subTest(login=login):
                self.assertEqual(self.find(self.row(FORGED, "stranger"), self.row(GENUINE, login)), f"{REPO}#{GENUINE}")


class ReleaseTagIssueTest(Case):
    def find(self, *rows):
        with patch("consumer.open_pr_dependency._run", side_effect=gh_list(rows)):
            return open_pr_dependency.resolve_release_prerequisites(REPO, 1, "needs sdk-v1.8.0", ["sdk-v1.8.0"])

    def row(self, number, login):
        return issue(number, "publishes sdk-v1.8.0", login=login)

    def test_a_strangers_issue_naming_the_tag_is_not_waited_on(self):
        for login in STRANGERS:
            with self.subTest(login=login):
                self.assertEqual(self.find(self.row(FORGED, login)), [])

    def test_a_fleet_or_owner_issue_is_found_beside_a_forgery(self):
        for login in (*FLEET, OWNER):
            with self.subTest(login=login):
                self.assertEqual(self.find(self.row(FORGED, "stranger"), self.row(GENUINE, login)), [f"#{GENUINE}"])


if __name__ == "__main__":
    unittest.main()
