"""A node of the wait graph that cannot be read is unknown, never "waits on nothing": no cycle is accepted."""

from __future__ import annotations

import json
import unittest
from typing import ClassVar
from unittest.mock import MagicMock, patch

from consumer import gh_app, pool, reads, waiting
from consumer.transition import Item

REPO = "o/r"
ITEM = Item(REPO, 1)


class Gh:
    """Stands in for waiting._gh: open issues whose records are `waits` ({number: [numbers it waits on]}).
    `fail[(kind, number)]` reads of that kind ("target" or "comments") fail first."""

    def __init__(self, waits, fail=None, bad=()):
        self.waits, self.fail, self.bad = waits, dict(fail or {}), set(bad)
        self.writes: list[list[str]] = []
        self.reads: list[tuple[str, int]] = []

    def __call__(self, repo, args):
        if any(a.startswith("body=") for a in args):
            self.writes.append(args)
            return MagicMock(returncode=0, stdout="{}", stderr="")
        comments = "--paginate" in args
        path = args[2] if comments else args[1]
        number = int(path.split("/")[4])
        key = ("comments" if comments else "target", number)
        self.reads.append(key)
        if self.fail.get(key, 0) > 0:
            self.fail[key] -= 1
            return MagicMock(returncode=1, stdout="", stderr="HTTP 502")
        if not comments:
            return MagicMock(returncode=0, stdout=json.dumps({"state": "open", "labels": []}), stderr="")
        if number in self.bad:
            body = '<!-- fleet-record {"conditions": [, } -->'
        elif number in self.waits:
            body = waiting.format_record([(REPO, n) for n in self.waits[number]], "why")
        else:
            return MagicMock(returncode=0, stdout="", stderr="")
        comment = {"id": number * 10, "body": body, "user": {"login": "biffo-fleet[bot]", "type": "Bot"}}
        return MagicMock(returncode=0, stdout=json.dumps(comment), stderr="")


class UnreadChainTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(patch.stopall)
        patch("consumer.waiting.load_enabled_repos", return_value=[REPO]).start()
        patch("consumer.waiting._ensure_waiting_label").start()
        self.sleep = patch("consumer.reads.sleep").start()
        self.transition = patch("consumer.waiting.transition", return_value=True).start()
        self.fail = patch("consumer.escalate.fail").start()

    def gh(self, *a, **kw) -> Gh:
        fake = Gh(*a, **kw)
        patch("consumer.waiting._gh", new=fake).start()
        return fake

    def assert_deferred(self, fake, **kw):
        self.assertFalse(waiting.wait_on(ITEM, [2], "new", **kw))
        self.assertEqual(fake.writes, [])
        self.transition.assert_not_called()
        self.fail.assert_not_called()

    def test_the_readable_chain_is_refused_as_a_cycle(self):
        self.gh({2: [1]})
        problems = []
        self.assertFalse(waiting.wait_on(ITEM, [2], "new", on_refusal=problems.append))
        self.assertIn("it would create a cycle: o/r#1 -> o/r#2 -> o/r#1", problems[0])

    def test_unread_comments_defer_the_wait(self):
        fake = self.gh({2: [1]}, fail={("comments", 2): 99})
        problems = []
        self.assert_deferred(fake, on_refusal=problems.append)
        self.assertEqual(problems, [])
        self.assertEqual(fake.reads.count(("comments", 2)), reads.TRIES)

    def test_an_unread_state_deeper_in_the_chain_defers_the_wait(self):
        self.assert_deferred(self.gh({2: [3], 3: [1]}, fail={("target", 3): 99}))

    def test_an_unparseable_record_in_the_chain_defers_the_wait(self):
        self.assert_deferred(self.gh({}, bad=[2]))

    def test_a_read_that_succeeds_on_retry_finds_the_cycle(self):
        self.gh({2: [1]}, fail={("comments", 2): reads.TRIES - 1})
        problems = []
        self.assertFalse(waiting.wait_on(ITEM, [2], "new", on_refusal=problems.append))
        self.assertIn("cycle", problems[0])
        self.assertTrue(self.sleep.called)

    def test_a_read_that_succeeds_on_retry_records_the_wait(self):
        fake = self.gh({}, fail={("comments", 2): 1})
        self.assertTrue(waiting.wait_on(ITEM, [2], "new"))
        self.assertEqual(len(fake.writes), 1)

    def test_a_cycle_on_a_readable_branch_is_still_found_past_an_unread_one(self):
        self.gh({2: [3, 4], 4: [1]}, fail={("comments", 3): 99})
        self.assertTrue(waiting.reaches((REPO, 2), (REPO, 1)))
        problems = []
        self.assertFalse(waiting.wait_on(ITEM, [2], "new", on_refusal=problems.append))
        self.assertIn("cycle", problems[0])

    def test_legacy_labels_stay_when_the_wait_is_deferred(self):
        fake = self.gh({2: [1]}, fail={("comments", 2): 99})
        retire = patch("consumer.waiting.retire_labels").start()
        self.addCleanup(pool.clear_deferred)
        with self.assertRaises(pool.AgentDeferred):
            waiting.migrate_issue(REPO, 1, ["depends-on:#2"])
        retire.assert_not_called()
        self.assertEqual(fake.writes, [])


class UnreadNodeStateTest(unittest.TestCase):
    """A#1 waits on A#2, which waits on B#3, which waits on A#1: B#3's state cannot be read."""

    A, B = "a/r", "b/r"
    WAITS: ClassVar = {("a/r", 2): ("b/r", 3), ("b/r", 3): ("a/r", 1)}

    def setUp(self):
        self.addCleanup(patch.stopall)
        patch("consumer.waiting.load_enabled_repos", return_value=[self.A, self.B]).start()
        patch("consumer.waiting._ensure_waiting_label").start()
        patch("consumer.reads.sleep").start()
        self.transition = patch("consumer.waiting.transition", return_value=True).start()
        self.fail = patch("consumer.escalate.fail").start()
        self.token = patch("consumer.gh_app.installation_token", return_value="t").start()
        patch("consumer.waiting._run", side_effect=self.run_gh).start()
        self.state_error = None  # stderr of a failing read of B#3's state
        self.writes: list[list[str]] = []

    def run_gh(self, args, env=None):
        if any(a.startswith("body=") for a in args):
            self.writes.append(args)
            return MagicMock(returncode=0, stdout="{}", stderr="")
        comments = "--paginate" in args
        parts = args[3 if comments else 2].split("/")
        node = (f"{parts[1]}/{parts[2]}", int(parts[4]))
        if not comments:
            if node == (self.B, 3) and self.state_error:
                return MagicMock(returncode=1, stdout="", stderr=self.state_error)
            return MagicMock(returncode=0, stdout=json.dumps({"state": "open", "labels": []}), stderr="")
        if node not in self.WAITS:
            return MagicMock(returncode=0, stdout="", stderr="")
        comment = {"id": node[1] * 10, "body": waiting.format_record([self.WAITS[node]], "why"),
                   "user": {"login": "biffo-fleet[bot]", "type": "Bot"}}
        return MagicMock(returncode=0, stdout=json.dumps(comment), stderr="")

    def wait(self):
        problems: list[str] = []
        ok = waiting.wait_on(Item(self.A, 1), [(self.A, 2)], "new", on_refusal=problems.append)
        return ok, problems

    def assert_deferred(self):
        ok, problems = self.wait()
        self.assertIs(ok, waiting.UNWRITTEN)
        self.assertEqual(problems, [])
        self.assertEqual(self.writes, [])
        self.transition.assert_not_called()
        self.fail.assert_not_called()

    def test_the_readable_chain_is_refused_as_a_cycle(self):
        ok, problems = self.wait()
        self.assertFalse(ok)
        self.assertIn("cycle", problems[0])

    def test_a_token_mint_failure_in_the_chain_defers_the_wait(self):
        def mint(owner):
            if owner == "b":
                raise gh_app.AppAuthError("POST /app/installations/2/access_tokens failed: timed out")
            return "t"

        self.token.side_effect = mint
        self.assert_deferred()
        self.assertEqual([c.args for c in self.token.call_args_list].count(("b",)), reads.TRIES)

    def test_a_transient_error_quoting_404_in_the_chain_defers_the_wait(self):
        self.state_error = 'Get "https://api.github.com/repos/b/r/issues/1404": dial tcp: i/o timeout'
        self.assert_deferred()

    def test_a_real_http_404_is_an_absent_node_with_no_edges(self):
        self.state_error = "gh: Not Found (HTTP 404)"
        self.assertEqual(self.wait(), (True, []))
        self.assertEqual(len(self.writes), 1)


if __name__ == "__main__":
    unittest.main()
