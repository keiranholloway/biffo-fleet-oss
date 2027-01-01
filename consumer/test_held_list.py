"""One list of held items, approved in bulk (#1524 M5)."""

import contextlib
import io
import subprocess
import unittest
from unittest.mock import patch

from consumer import capability_gap, held_list, poll, pool
from consumer.transition import Item

FLEET, A, B = "o/fleet", "o/a", "o/b"
NOW = 1_800_000_000.0


def held(severity="Standard", line=capability_gap.HELD_ROUND):
    return f"{line}{severity}\n\nbody"


def row(number, title="t", body="", state="open", created="2026-12-01T00:00:00Z"):
    return {
        "number": number,
        "title": title,
        "body": body,
        "state": state,
        "created_at": created,
        "labels": [{"name": "needs-human"}],
    }


class Case(unittest.TestCase):
    def patched(self, target, **kw):
        p = patch(target, **kw)
        mock = p.start()
        self.addCleanup(p.stop)
        return mock

    def setUp(self):
        out = contextlib.redirect_stdout(io.StringIO())
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)
        self.issues = {FLEET: [], A: [], B: []}
        self.unread = set()
        self.commands = []
        self.patched("consumer.capability_gap.FLEET_REPO", new=FLEET)
        self.patched(
            "consumer.capability_gap.list_open_issues", side_effect=self.listing
        )
        self.patched(
            "consumer.held_list.load_enabled_repos", return_value={FLEET, A, B}
        )
        self.patched("consumer.reports.load_enabled_repos", return_value={FLEET, A, B})
        self.patched("consumer.intake.may_reuse", return_value=True)
        self.patched("consumer.intake.require", return_value=True)
        self.patched("consumer.waiting._gh_json", side_effect=self.read)
        self.patched("consumer.held_list.env_for", return_value={})
        self.patched("consumer.poll.env_for", return_value={})
        self.patched("consumer.liveness.env_for", return_value={})
        self.patched("consumer.held_list.fleet_bot_login", return_value="fleet[bot]")
        self.patched("consumer.poll._default_branch", return_value="main")
        self.run = self.patched("subprocess.run", side_effect=self.gh)
        self.triage = self.patched(
            "consumer.poll.retriage_parked_issue", return_value="READY"
        )

    def listing(self, repo=None):
        if repo in self.unread:
            return None
        return [r for r in self.issues[repo] if r["state"] == "open"]

    def read(self, repo, args):
        number = int(args[1].rsplit("/", 1)[-1])
        return next((r for r in self.issues[repo] if r["number"] == number), None)

    def gh(self, args, **kw):
        self.commands.append(args)
        if "PATCH" in args:
            repo = "/".join(args[4].split("/")[1:3])
            self.read(repo, ["api", args[4]])["body"] = args[-1].removeprefix("body=")
        return subprocess.CompletedProcess(args, 0, "", "")

    def reply(self, text, association="OWNER"):
        comment = {
            "id": 77,
            "body": text,
            "author_association": association,
            "user": {"login": "someone", "type": "User"},
        }
        return poll.owner_reply(
            Item(FLEET, 1), comment, {"title": held_list.TITLE, "body": "list"}
        )


class ListTest(Case):
    def test_order_and_contents(self):
        self.issues[FLEET] = [
            row(3, "FLEET FAULT (Critical): broken"),
            row(4, "ordinary", "free to build"),
        ]
        self.issues[A] = [
            row(5, "later", held("Low"), created="2026-12-02T00:00:00Z"),
            row(6, "no severity", held("")),
        ]
        self.issues[B] = [
            row(7, "high", held("High")),
            row(8, "unrelated elsewhere", held("High", capability_gap.HELD_FINDING)),
        ]
        items, unread = held_list.collect({FLEET, A, B})
        self.assertEqual(
            [(i["repo"], i["number"]) for i in items],
            [(FLEET, 3), (B, 7), (A, 6), (A, 5)],
        )
        text = held_list.format_list(items, unread, NOW)
        self.assertIn("[o/b#7](https://github.com/o/b/issues/7)", text)
        self.assertRegex(text, r"review finding, \d+d\): high")
        self.assertFalse(capability_gap.is_held_finding(FLEET, text))

    def test_released_closed_and_the_list_itself_are_left_out(self):
        self.issues[A] = [
            row(5, body=capability_gap.approved_body(held())),
            row(6, body=held(), state="closed"),
        ]
        self.issues[FLEET] = [row(1, held_list.TITLE, held())]
        self.assertEqual(held_list.collect({FLEET, A}), ([], []))

    def test_unreadable_repo_is_unread_not_empty(self):
        self.unread = {A}
        filed = self.patched(
            "consumer.capability_gap.file_capability_gap", return_value=1
        )
        self.assertIn("unread: o/a", held_list.update([A, B], NOW))
        self.assertIn("Unread (could not be read", filed.call_args.args[1])

    def test_edited_in_place_and_closed_when_empty(self):
        self.issues[FLEET] = [row(1, held_list.TITLE)]
        self.issues[A] = [row(5, body=held())]
        self.patched("consumer.capability_gap.file_capability_gap", return_value=1)
        held_list.update([A], NOW)
        self.assertEqual(self.commands[-1][1:3], ["issue", "edit"])
        self.issues[A] = []
        held_list.update([A], NOW)
        self.assertEqual(self.commands[-1][1:3], ["issue", "close"])

    def test_one_list_per_repo_with_no_fleet_repo(self):
        self.patched("consumer.capability_gap.FLEET_REPO", new="")
        self.issues[A] = [row(5, body=held())]
        self.issues[B] = [row(6, body=held())]
        filed = self.patched(
            "consumer.capability_gap.file_capability_gap", return_value=1
        )
        held_list.update([A, B], NOW)
        self.assertEqual([c.kwargs["repo"] for c in filed.call_args_list], [A, B])
        self.assertNotIn("o/b#", filed.call_args_list[0].args[1])

    def test_no_route_dispatches_the_list(self):
        self.patched("consumer.waiting.migrate_issue", return_value=False)
        self.patched("consumer.poll._is_waiting", return_value=False)
        for call in (poll.dispatch_issue_triage, poll.dispatch_issue):
            self.assertTrue(
                call(FLEET, 1, held_list.TITLE, "x", "main").startswith("SKIPPED")
            )


class ReplyTest(Case):
    def setUp(self):
        super().setUp()
        self.issues[A] = [row(5, body=held()), row(9, body=held())]
        self.issues[B] = [row(5, body=held()), row(6, body=held("High"))]
        self.issues[FLEET] = [row(3, "FLEET FAULT (High): broken")]

    def test_one_reply_approves_several(self):
        out = self.reply("Approve o/a#5, b#6 and #9")
        self.assertEqual(out.count("approved `"), 3)
        self.assertEqual(
            [c.args[:2] for c in self.triage.call_args_list], [(A, 5), (B, 6), (A, 9)]
        )
        self.assertFalse(capability_gap.is_held_finding(A, self.issues[A][0]["body"]))
        self.assertTrue(capability_gap.is_held_finding(B, self.issues[B][0]["body"]))

    def test_naming_alone_approves_by_url(self):
        self.reply("https://github.com/o/b/issues/6")
        self.assertEqual(self.triage.call_args.args[:2], (B, 6))

    def test_a_name_copied_from_the_list_approves(self):
        self.reply("Approve [o/b#6](https://github.com/o/b/issues/6)")
        self.assertEqual(self.triage.call_count, 1)

    def test_unknown_ambiguous_and_released_approve_nothing(self):
        self.issues[A].append(row(8, body=capability_gap.approved_body(held())))
        out = self.reply("Approve #5, o/a#404, o/a#8")
        self.assertIn("ambiguous, nothing approved", out)
        self.assertIn("`o/a#404`: unknown", out)
        self.assertIn("`o/a#8`: already released", out)
        self.triage.assert_not_called()

    def test_a_bare_name_with_a_repo_unread_approves_nothing(self):
        self.unread = {B}
        self.assertIn("could not be read", self.reply("Approve #9"))
        self.triage.assert_not_called()

    def test_a_fleet_fault_dispatches_nothing(self):
        self.assertIn("a fleet fault", self.reply("Approve o/fleet#3"))
        self.triage.assert_not_called()
        self.assertFalse([c for c in self.commands if "PATCH" in c])

    def test_not_an_owner_or_not_an_approval(self):
        self.assertIsNone(self.reply("Approve o/a#5", association="NONE"))
        for text in ("Why is o/a#5 here?", "reject o/a#5", "don't approve o/a#5"):
            self.assertIn("Nothing approved", self.reply(text), text)
        self.triage.assert_not_called()
        self.assertFalse([c for c in self.commands if "PATCH" in c])

    def test_a_redelivery_runs_the_triage_that_was_cut_off(self):
        self.triage.side_effect = pool.UsageLimited("limit")
        with self.assertRaises(pool.UsageLimited):
            self.reply("Approve o/a#5")
        self.triage.side_effect = None
        self.assertIn("approved `o/a#5`", self.reply("Approve o/a#5"))
        self.assertEqual(self.triage.call_count, 2)


if __name__ == "__main__":
    unittest.main()
