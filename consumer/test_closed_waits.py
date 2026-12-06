"""A closed issue's fleet record keeps no wait condition: dropped as transition() closes it."""

import json
import unittest
from unittest.mock import patch

from consumer import gh_app, stall, waiting
from consumer.test_waiting import REPO, cp
from consumer.transition import CLOSED, Item, transition

STAND_IN = ("o/other", 228)
ATTEMPTS = [{"at": "2026-12-04T13:23:39+00:00", "agent": "implementer", "outcome": "PR_OPENED"}]


def stale_record() -> str:
    """The shape #1002's record was left in: closed, still naming what its closer waited on."""
    return waiting.format_record(
        [("o/r", 1038), STAND_IN],
        waiting.CLOSER_PENDING_REASON,
        attempts=ATTEMPTS,
        checks=[("issue_closed", ("o/other#228",))],
        human_end={"o/other#228": ["o/other#225"]},
    )


class Issues:
    """gh for closed issues of o/r: {number: {'comments': [body], 'labels', 'state'}}."""

    def __init__(self, issues):
        self.issues = {n: {"state": "closed", "labels": [], **i} for n, i in issues.items()}
        self.writes = []
        self.relabelled = []

    def find_record(self, item):
        bodies = self.issues[item.number]["comments"]
        return (item.number, waiting.parse_record(bodies[-1])) if bodies else (None, None)

    def gh(self, repo, args):
        if args[:2] == ["issue", "list"]:
            rows = (
                [{"number": n, "labels": [{"name": x} for x in i["labels"]]} for n, i in self.issues.items()]
                if repo == REPO
                else []
            )
            return cp(0, json.dumps(rows))
        if args[:3] == ["api", "-X", "PATCH"]:
            number = int(args[3].rsplit("/", 1)[1])
            self.issues[number]["comments"][-1] = args[-1].removeprefix("body=")
            self.writes.append(number)
            return cp()
        raise AssertionError(f"unexpected gh call: {args}")

    def fetch_raw_comments(self, repo, number):
        author = {"login": gh_app.BOT_LOGIN, "type": "Bot"}
        return [{"body": b, "author": author} for b in self.issues[number]["comments"]]

    def read_target(self, target):
        i = self.issues[target[1]]
        return {"state": i["state"], "labels": i["labels"], "is_pr": False}

    def __enter__(self):
        for p in (
            patch("consumer.waiting.load_enabled_repos", return_value=[REPO, "o/other"]),
            patch("consumer.waiting.find_record", side_effect=self.find_record),
            patch("consumer.waiting._gh", side_effect=self.gh),
            patch("consumer.owner_comments.fetch_raw_comments", side_effect=self.fetch_raw_comments),
            patch("consumer.waiting.read_target", side_effect=self.read_target),
            patch(
                "consumer.waiting.transition",
                side_effect=lambda item, state: self.relabelled.append((item.number, state)) or True,
            ),
        ):
            p.start()
        return self

    def __exit__(self, *exc):
        patch.stopall()


class CloseDropsTest(unittest.TestCase):
    def test_a_fleet_close_drops_the_wait(self):
        with (
            Issues({1002: {"comments": [stale_record()]}}) as gh,
            patch("consumer.transition._close_issue", return_value=True),
            patch("consumer.waiting.recheck_waiters"),
        ):
            self.assertTrue(transition(Item(REPO, 1002), CLOSED))
        self.assertEqual(gh.writes, [1002])
        self.assertNotIn("o/other", gh.issues[1002]["comments"][-1])

    def test_a_failed_close_keeps_it(self):
        with (
            Issues({1002: {"comments": [stale_record()]}}) as gh,
            patch("consumer.transition._close_issue", return_value=False),
        ):
            self.assertFalse(transition(Item(REPO, 1002), CLOSED))
        self.assertEqual(gh.writes, [])

    def test_closing_a_stalled_item_as_not_needed_drops_it(self):
        with (
            Issues({3: {"comments": [stale_record()]}}) as gh,
            patch("consumer.waiting.update_record"),
            patch("consumer.waiting._run", return_value=cp()),
            patch("consumer.credentials.env_for", return_value={}),
        ):
            self.assertTrue(stall.close_not_needed(Item(REPO, 3)))
        self.assertEqual(gh.writes, [3])


if __name__ == "__main__":
    unittest.main()
