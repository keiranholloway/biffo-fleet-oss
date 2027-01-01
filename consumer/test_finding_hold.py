"""Unrelated findings in the fleet repo are held for the owner, with a severity (#1524 M3)."""

import contextlib
import io
import json
import subprocess
import unittest
from unittest.mock import patch

from consumer import capability_gap, owner_answer, poll, prosecutor_defects, waiting
from consumer.transition import Item

FLEET = "o/fleet"
OTHER = "o/other"
HELD_BODY = f"{capability_gap.HELD_FINDING}High\n\nbody"


def block(title, *lines):
    return "\n".join(["### Unrelated defect found", title, *lines]) + "\n\n"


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


class FilingTest(Case):
    def setUp(self):
        super().setUp()
        self.target = None
        self.calls = []
        for name in ("env_for", "already_filed", "post_filed_comment"):
            self.patched(
                f"consumer.prosecutor_defects.{name}",
                return_value={} if name == "env_for" else False,
            )
        self.patched("consumer.prosecutor_defects._run", side_effect=self.gh)
        self.hold = self.patched(
            "consumer.capability_gap.hold_fault", return_value=True
        )

    def gh(self, args, env=None):
        self.calls.append(args)
        if args[1] == "api" and "PATCH" not in args:
            if self.target is None:
                return subprocess.CompletedProcess(args, 1, "", "HTTP 500")
            return subprocess.CompletedProcess(args, 0, json.dumps(self.target), "")
        return subprocess.CompletedProcess(
            args, 0, "https://github.com/o/r/issues/12\n", ""
        )

    def created(self):
        args = next(a for a in self.calls if a[1:3] == ["issue", "create"])
        return args[args.index("--title") + 1], args[args.index("--body") + 1]

    def test_filed_held_with_severity(self):
        prosecutor_defects.dispatch_prosecutor_defects(
            FLEET, 9, block("T", "Severity: high", "b")
        )
        title, body = self.created()
        self.assertEqual(title, "T")
        self.assertTrue(body.startswith(f"{capability_gap.HELD_FINDING}High\n"))
        self.assertIn("Severity of this finding: High", body)
        self.assertTrue(capability_gap.is_held_finding(FLEET, body))
        self.hold.assert_called_once_with(12, FLEET)

    def test_missing_or_invalid_severity_is_standard(self):
        for lines in (("b",), ("Severity: urgent", "b")):
            self.calls.clear()
            prosecutor_defects.dispatch_prosecutor_defects(FLEET, 9, block("T", *lines))
            self.assertTrue(
                self.created()[1].startswith(f"{capability_gap.HELD_FINDING}Standard\n")
            )

    def test_highest_severity_and_no_fault_title(self):
        text = block("FLEET FAULT (Low): a", "Severity: Low", "x") + block(
            "b", "Severity: Critical", "y"
        )
        prosecutor_defects.dispatch_prosecutor_defects(FLEET, 9, text)
        title, body = self.created()
        self.assertEqual(title, "a")
        self.assertTrue(body.startswith(f"{capability_gap.HELD_FINDING}Critical\n"))
        self.assertIn("**b (Severity: Critical)**", body)

    def test_not_appended_to_a_free_or_unreadable_issue(self):
        for target in (
            {"state": "open", "title": "t", "body": "free", "labels": []},
            None,
        ):
            self.target = target
            self.calls.clear()
            prosecutor_defects.dispatch_prosecutor_defects(
                FLEET, 9, block("T", "Same cause as #7", "b")
            )
            self.assertFalse([a for a in self.calls if "PATCH" in a])
            self.assertIn("Held for the owner", self.created()[1])

    def test_appended_to_a_held_issue_raising_its_severity(self):
        self.target = {"state": "open", "title": "t", "body": HELD_BODY, "labels": []}
        prosecutor_defects.dispatch_prosecutor_defects(
            FLEET, 9, block("T", "Same cause as #7", "Severity: Critical", "b")
        )
        patched = next(a for a in self.calls if "PATCH" in a)[-1]
        self.assertIn(f"{capability_gap.HELD_FINDING}Critical", patched)
        self.assertIn("**T (Severity: Critical)**", patched)

    def test_another_repo_is_as_before(self):
        prosecutor_defects.dispatch_prosecutor_defects(
            OTHER, 9, block("T", "Severity: High", "b")
        )
        body = self.created()[1]
        self.assertTrue(body.startswith("Found by the prosecutor"))
        self.assertTrue(body.endswith("Severity: High\nb"))
        self.hold.assert_not_called()


class RouteTest(Case):
    def test_no_route_dispatches_a_held_finding(self):
        for call in (
            lambda: poll.dispatch_issue_triage(
                FLEET, 5, "t", HELD_BODY, "main"
            ),  # its own `opened` event
            lambda: poll.check_ready_for_triage(
                FLEET, 5, "t", HELD_BODY, "main"
            ),  # a body edit's re-triage
            lambda: poll.dispatch_issue(FLEET, 5, "t", "edited\n" + HELD_BODY, "main"),
        ):
            self.patched("consumer.intake.require", return_value=True)
            self.patched("consumer.waiting.migrate_issue", return_value=False)
            self.patched("consumer.poll._is_waiting", return_value=False)
            self.assertTrue(call().startswith("SKIPPED"))
        row = {"title": "t", "body": HELD_BODY}
        self.assertTrue(
            capability_gap.is_fault_row(FLEET, row)
        )  # startup re-route, liveness
        self.patched("consumer.waiting._gh_json", return_value=row)
        self.assertTrue(waiting._is_fault(Item(FLEET, 5)))  # a wait clearing
        self.assertFalse(capability_gap.is_fault_row(OTHER, row))


class ApprovalTest(Case):
    def setUp(self):
        super().setUp()
        self.patched("consumer.intake.require", return_value=True)
        self.patched("consumer.poll._owner_reply_labels", return_value={"needs-human"})
        self.patched("consumer.poll._issue_closed", return_value=False)
        self.patched("consumer.poll.fleet_bot_login", return_value="fleet[bot]")
        self.patched("consumer.poll.env_for", return_value={})
        self.view = self.patched(
            "consumer.escalate._view", return_value={"title": "t", "body": HELD_BODY}
        )
        self.write = self.patched(
            "consumer.poll.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, "", ""),
        )
        self.triage = self.patched(
            "consumer.poll.retriage_parked_issue", return_value="READY"
        )

    def reply(self, text, association="OWNER"):
        comment = {
            "body": text,
            "author_association": association,
            "user": {"login": "someone", "type": "User"},
        }
        return poll.owner_reply(
            Item(FLEET, 5),
            comment,
            {"title": "t", "body": HELD_BODY, "default_branch": "main"},
        )

    def test_an_owners_approval_releases_to_triage(self):
        self.assertEqual(self.reply("Approve"), "READY")
        body = self.triage.call_args.args[3]
        self.assertTrue(body.startswith(f"{capability_gap.APPROVED_FINDING}High"))
        self.assertFalse(capability_gap.is_held_finding(FLEET, body))
        self.assertEqual(self.write.call_args.args[0][-1], f"body={body}")

    def test_anything_else_leaves_it_held(self):
        for text in (
            "Why is this here?",
            "Approve?",
            "Rejected",
            "No",
            "wontfix",
            "close this",
            "not approved",
            "approved if the tests pass",
            "bump",
        ):
            self.assertIsNone(self.reply(text), text)
        self.assertIsNone(self.reply("Approve", association="NONE"))
        self.write.assert_not_called()
        self.triage.assert_not_called()

    def test_approval_forms(self):
        for text in ("Approved.", "Yes, go ahead", "I approve this, thanks"):
            self.assertTrue(owner_answer.states_approval(text), text)


if __name__ == "__main__":
    unittest.main()
