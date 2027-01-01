"""One automatic round of review-filed issues, in every repo (#1524 M4)."""

import contextlib
import io
import json
import subprocess
import unittest
from unittest.mock import patch

from consumer import (
    capability_gap,
    cross_repo,
    epic,
    poll,
    prosecutor_defects,
    prosecutor_remaining_scope,
    review_round,
    verify,
)
from consumer.owner_comments import KNOWN_FLEET_LOGINS
from consumer.transition import Item

FLEET = "o/fleet"
OTHER = "o/other"
FLEET_USER = {
    "login": next(iter(sorted(x for x in KNOWN_FLEET_LOGINS if x.endswith("[bot]")))),
    "type": "Bot",
}
PERSON = {"login": "someone", "type": "User"}
# As filed before this change.
OLD_DEFECT = "Found by the prosecutor while reviewing PR #3, unrelated to that PR's own claim.\n\nbody"
OLD_SCOPE = (
    "Follow-up for the remaining scope the prosecutor found unaddressed while reviewing PR #3 "
    "(verdict SURVIVES-INCOMPLETE).\n\nbody"
)
DEFECT = (
    "### Unrelated defect found\nBroken link\nSeverity: High\nThe link is broken.\n"
)
SCOPE = "### Remaining scope\nHandle empty payloads\nImplement the handler for empty payloads.\n"


def row(body, user=FLEET_USER, state="open"):
    return {
        "title": "t",
        "body": body,
        "state": state,
        "labels": [],
        "user": user,
        "author_association": "NONE",
    }


class Case(unittest.TestCase):
    def patched(self, target, **kw):
        p = patch(target, **kw)
        mock = p.start()
        self.addCleanup(p.stop)
        return mock

    def setUp(self):
        self.patched("consumer.capability_gap.FLEET_REPO", new=FLEET)
        out = contextlib.redirect_stdout(io.StringIO())
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)


class OriginTest(Case):
    def held(self, rows, sources=(7,)):
        with patch(
            "consumer.review_round._read", side_effect=lambda repo, n: rows.get(n)
        ):
            return review_round.next_is_held(OTHER, sources)

    def test_origins(self):
        self.assertFalse(
            self.held({}, sources=())
        )  # no issue: the work came from something else
        self.assertFalse(self.held({7: row("A person's request.")}))
        self.assertFalse(
            self.held({7: row(OLD_DEFECT, user=PERSON)})
        )  # quoting the sentence is not filing
        for body in (OLD_DEFECT, OLD_SCOPE):  # filed before this change
            self.assertTrue(self.held({7: row(body)}))
        approved = capability_gap.approved_body(
            f"{capability_gap.HELD_ROUND}Low\n\n{OLD_SCOPE}"
        )
        self.assertTrue(
            self.held({7: row(approved)})
        )  # approval does not reset the limit
        self.assertTrue(self.held({}))  # unreadable
        self.assertTrue(
            self.held({7: row(f"x\n\n{review_round.APPENDED_HEADING}4\n", user=PERSON)})
        )
        part = "Part 1\n\n<!-- remaining-scope-fork parent:8 hash:abc -->"
        self.assertTrue(self.held({7: row(part), 8: row(OLD_DEFECT)}))
        self.assertFalse(
            self.held({7: row(part), 8: row("A person's request.", user=PERSON)})
        )

    def test_origin_is_followed_to_another_repo_and_through_a_pr(self):
        rows = {
            (OTHER, 7): row(f"Filed from {FLEET}#8\r\n\r\nbody"),
            (FLEET, 8): row("Part of #9\n\nbody"),
            (FLEET, 9): row(OLD_DEFECT),
        }
        with patch(
            "consumer.review_round._read",
            side_effect=lambda repo, n: rows.get((repo, n)),
        ):
            self.assertTrue(review_round.next_is_held(OTHER, (7,)))
            rows[(FLEET, 9)] = row("A person's request.", user=PERSON)
            self.assertFalse(review_round.next_is_held(OTHER, (7,)))
            del rows[(FLEET, 9)]  # unreadable further up
            self.assertTrue(review_round.next_is_held(OTHER, (7,)))
            # Filed from a PR (template routing of a refused push): the PR's own issue is the origin.
            rows[(FLEET, 8)] = {**row("Refs #9", user=PERSON), "pull_request": {}}
            rows[(FLEET, 9)] = row(OLD_SCOPE)
            self.assertTrue(review_round.next_is_held(OTHER, (7,)))
            # A person writing the line is not the fleet filing it.
            rows[(OTHER, 7)] = row(f"Part of {FLEET}#9\n", user=PERSON)
            self.assertFalse(review_round.next_is_held(OTHER, (7,)))

    def test_sources_of_a_pr(self):
        self.assertEqual(review_round.sources_of("Refs #4\n\nquoted Refs #9"), (4,))
        self.assertEqual(review_round.sources_of("Refs #4 and Refs #9"), (4, 9))
        self.assertEqual(review_round.sources_of(None), ())


class FilingTest(Case):
    def setUp(self):
        super().setUp()
        self.calls = []
        self.issues = {}
        for module in ("prosecutor_defects", "prosecutor_remaining_scope"):
            self.patched(f"consumer.{module}.env_for", return_value={})
            self.patched(f"consumer.{module}.already_filed", return_value=False)
            self.patched(f"consumer.{module}.post_filed_comment", return_value=True)
            self.patched(f"consumer.{module}._run", side_effect=self.gh)
        self.patched(
            "consumer.review_round._read",
            side_effect=lambda repo, n: self.issues.get(n),
        )
        self.patched(
            "consumer.closure.fetch_issue",
            side_effect=lambda repo, n, strict=False: self.issues.get(n),
        )
        self.existing = self.patched(
            "consumer.prosecutor_remaining_scope.find_existing_fork", return_value=None
        )
        self.hold = self.patched(
            "consumer.capability_gap.hold_fault", return_value=True
        )

    def gh(self, args, env=None):
        self.calls.append(args)
        if args[1] == "api" and "PATCH" not in args:
            number = int(args[2].rsplit("/", 1)[1])
            return subprocess.CompletedProcess(
                args, 0, json.dumps(self.issues[number]), ""
            )
        return subprocess.CompletedProcess(
            args, 0, "https://github.com/o/r/issues/12\n", ""
        )

    def created(self):
        args = next(a for a in self.calls if a[1:3] == ["issue", "create"])
        return args[args.index("--body") + 1]

    def file(self, kind, repo, source_body):
        # Worded anew each time: a repeat of the parent's own remainder is refused by is_fork_of_fork().
        self.rounds = getattr(self, "rounds", 0) + 1
        scope = SCOPE.replace("empty payloads.", f"empty payloads, case {self.rounds}.")
        self.calls.clear()
        self.hold.reset_mock()
        self.issues = {7: row(source_body)}
        if kind == "defect":
            prosecutor_defects.dispatch_prosecutor_defects(repo, 9, DEFECT, (7,))
        else:
            prosecutor_remaining_scope.dispatch_prosecutor_remaining_scope(
                repo, 9, scope, "", 7
            )
        return self.created()

    def test_first_round_is_worked_and_second_is_held(self):
        for repo in (OTHER, FLEET):
            for kind in ("defect", "scope"):
                with self.subTest(repo=repo, kind=kind):
                    first = self.file(kind, repo, "A person's request.")
                    self.assertIn(review_round.FIRST_ROUND, first)
                    m3 = (
                        repo == FLEET and kind == "defect"
                    )  # held on the first round already
                    self.assertEqual(capability_gap.is_held_finding(repo, first), m3)
                    second = self.file(
                        kind,
                        repo,
                        first if not m3 else capability_gap.approved_body(first),
                    )
                    self.assertIn(review_round.LATER_ROUND, second)
                    self.assertTrue(capability_gap.is_held_finding(repo, second))
                    self.hold.assert_called_once_with(12, repo)
                    approved = capability_gap.approved_body(second)
                    self.assertFalse(capability_gap.is_held_finding(repo, approved))
                    third = self.file(kind, repo, approved)
                    self.assertTrue(capability_gap.is_held_finding(repo, third))

    def test_unreadable_origin_is_held(self):
        prosecutor_defects.dispatch_prosecutor_defects(OTHER, 9, DEFECT, (7,))
        self.assertTrue(capability_gap.is_held_finding(OTHER, self.created()))

    def test_second_round_is_not_appended_or_linked_to_a_free_issue(self):
        self.issues = {7: row(OLD_DEFECT), 5: row("free")}
        prosecutor_defects.dispatch_prosecutor_defects(
            OTHER, 9, DEFECT.replace("Severity: High", "Same cause as #5"), (7,)
        )
        self.assertFalse([a for a in self.calls if "PATCH" in a])
        self.assertTrue(capability_gap.is_held_finding(OTHER, self.created()))
        self.calls.clear()
        self.existing.return_value = 5
        prosecutor_remaining_scope.dispatch_prosecutor_remaining_scope(
            OTHER, 9, SCOPE, "", 7
        )
        self.assertTrue(capability_gap.is_held_finding(OTHER, self.created()))

    def test_second_round_is_added_to_a_held_issue(self):
        held = f"{capability_gap.HELD_ROUND}Low\n\n{OLD_DEFECT}"
        self.issues = {7: row(OLD_DEFECT), 5: row(held)}
        prosecutor_defects.dispatch_prosecutor_defects(
            OTHER, 9, DEFECT.replace("The link", "Same cause as #5\nThe link"), (7,)
        )
        patched = next(a for a in self.calls if "PATCH" in a)[-1]
        self.assertIn(f"{capability_gap.HELD_ROUND}High", patched)
        self.existing.return_value = 5
        prosecutor_remaining_scope.dispatch_prosecutor_remaining_scope(
            OTHER, 9, SCOPE, "", 7
        )
        self.assertFalse([a for a in self.calls if a[1:3] == ["issue", "create"]])


class SplitOffTest(Case):
    """The bodies are the ones the filing code writes, so a change to their wording shows here."""

    def filed_body(self, module, file):
        calls = []

        def gh(args, env=None):
            calls.append(args)
            return subprocess.CompletedProcess(
                args, 0, "https://github.com/o/r/issues/12\n", ""
            )

        with (
            patch(f"consumer.{module}.env_for", return_value={}),
            patch(f"consumer.{module}._run", side_effect=gh),
        ):
            file()
        args = next(a for a in calls if a[1:3] == ["issue", "create"])
        return args[args.index("--body") + 1]

    def assert_origin_kept(self, repo, body_of):
        for source, expected in ((OLD_SCOPE, True), ("A person's request.", False)):
            with self.subTest(repo=repo, source=source):
                rows = {(FLEET, 4): row(source), (repo, 12): row(body_of())}
                with patch(
                    "consumer.review_round._read",
                    side_effect=lambda r, n, rows=rows: rows.get((r, n)),
                ):
                    self.assertEqual(review_round.next_is_held(repo, (12,)), expected)

    def test_an_epics_milestone(self):
        self.patched(
            "consumer.epic.resolve_milestone_repo",
            side_effect=lambda epic_repo, r: r or epic_repo,
        )
        for repo in (FLEET, OTHER):
            self.assert_origin_kept(
                repo,
                lambda repo=repo: self.filed_body(
                    "epic",
                    lambda: epic.create_milestone_issues(
                        FLEET, 4, [("M1", "Do it.")], repos={1: repo}
                    ),
                ),
            )

    def test_work_filed_in_another_repo(self):
        self.patched("consumer.cross_repo.is_known_owner", return_value=True)
        self.patched("consumer.cross_repo.filed_elsewhere", side_effect=lambda *a: {})
        self.patched("consumer.cross_repo.post_issue_comment", return_value=True)
        self.assert_origin_kept(
            OTHER,
            lambda: self.filed_body(
                "cross_repo",
                lambda: cross_repo.file_elsewhere(FLEET, 4, [(OTHER, "t", "b")]),
            ),
        )


class HeldElsewhereTest(Case):
    BODY = f"{capability_gap.HELD_ROUND}Standard\n\nbody"

    def test_no_route_dispatches_it_in_another_repo(self):
        self.patched("consumer.intake.require", return_value=True)
        self.patched("consumer.waiting.migrate_issue", return_value=False)
        self.patched("consumer.poll._is_waiting", return_value=False)
        for call in (
            poll.dispatch_issue_triage,
            poll.check_ready_for_triage,
            poll.dispatch_issue,
        ):
            self.assertTrue(
                call(OTHER, 5, "t", self.BODY, "main").startswith("SKIPPED")
            )
        row_ = {"title": "t", "body": self.BODY, "state": "open"}
        self.assertTrue(
            capability_gap.is_fault_row(OTHER, row_)
        )  # startup re-route, liveness, stateless triage
        self.patched("consumer.verify.fetch_issue", return_value=row_)
        self.assertIn(
            "SKIPPED", verify.verify_from_merged_pr(OTHER, 9, "Refs #5", "main")
        )  # the post-merge step

    def test_an_owners_approval_releases_it(self):
        self.patched("consumer.intake.require", return_value=True)
        self.patched("consumer.poll._owner_reply_labels", return_value={"needs-human"})
        self.patched("consumer.poll._issue_closed", return_value=False)
        self.patched("consumer.poll.env_for", return_value={})
        self.patched(
            "consumer.escalate._view", return_value={"title": "t", "body": self.BODY}
        )
        self.patched(
            "consumer.poll.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, "", ""),
        )
        triage = self.patched(
            "consumer.poll.retriage_parked_issue", return_value="READY"
        )
        comment = {"body": "Approve", "author_association": "OWNER", "user": PERSON}
        issue = {"title": "t", "body": self.BODY, "default_branch": "main"}
        self.assertEqual(poll.owner_reply(Item(OTHER, 5), comment, issue), "READY")
        self.assertFalse(
            capability_gap.is_held_finding(OTHER, triage.call_args.args[3])
        )


if __name__ == "__main__":
    unittest.main()
