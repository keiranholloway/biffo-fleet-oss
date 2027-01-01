"""A core-staleness issue is closed by code when the default branch has the release it names (ADR-0025)."""

import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from consumer import close_by_code, implement, poll, triage, waiting
from consumer.extensions.biffo import core_wait
from consumer.reads import COULD_NOT_READ
from consumer.transition import Item

REPO = "o/r"
TITLE = "core staleness: r is behind biffo-template"
BODY = "Your core is old.\n\nNewest tag: `core-v1.4.0`\n"
CLOSED = "CLOSE: closed by code"
OWNER = SimpleNamespace(inputs=lambda: "", section=lambda: "", text="", comments="")


class CloseIfMetTest(unittest.TestCase):
    def close_if_met(
        self,
        *,
        title=TITLE,
        body=BODY,
        version="1.4.0",
        login="fleet[bot]",
        association="NONE",
        state="open",
        live=None,
        blocks=None,
        owed=(),
        comments=(),
    ):
        issue = {
            "title": title,
            "body": body,
            "state": state,
            "user": {"login": login, "type": "Bot" if login.endswith("[bot]") else "User"},
            "author_association": association,
        }
        answer = SimpleNamespace(returncode=0, stdout=json.dumps(issue), stderr="")
        gates = {
            "live_instance_gate": live,
            "owner_blocks_close": blocks,
            "unanswered_owner_scope": owed if owed is COULD_NOT_READ else list(owed),
        }
        with (
            patch("consumer.closure._run", return_value=answer),
            patch("consumer.close_by_code.env_for", return_value={}),
            patch("consumer.close_by_code.trusted_issues", side_effect=lambda rows, **kw: self.trusted(rows)),
            patch.object(core_wait, "_core_version", return_value=version),
            patch.multiple("consumer.closure", **{k: unittest.mock.DEFAULT for k in gates}) as mocks,
            patch("consumer.closure.post_issue_comment", return_value=True) as post,
            patch("consumer.close_by_code.apply_route", return_value=True) as route,
            patch("consumer.close_by_code.apply_label", return_value=True),
        ):
            for name, value in gates.items():
                mocks[name].return_value = value
            return close_by_code.close_if_met(REPO, 1), post, route

    @staticmethod
    def trusted(rows):
        return [r for r in rows if r["user"]["type"] == "Bot" or r["author_association"] == "OWNER"]

    def assert_left(self, **kwargs):
        outcome, post, route = self.close_if_met(**kwargs)
        self.assertIsNone(outcome)
        post.assert_not_called()
        route.assert_not_called()

    def test_met_closes_and_says_what_was_read(self):
        outcome, post, route = self.close_if_met()
        self.assertEqual(outcome, CLOSED)
        route.assert_called_once_with("closer", "CLOSE", REPO, 1)
        for said in ("biffo.core.json", "`1.4.0`", "`core-v1.4.0`"):
            self.assertIn(said, post.call_args.args[2])

    def test_a_newer_version_than_named_still_closes(self):
        self.assertEqual(self.close_if_met(version="1.10.0")[0], CLOSED)

    def test_left_to_the_closer(self):
        cases = {
            "not met": {"version": "1.3.9"},
            "unreadable version": {"version": None},
            "no biffo.core.json": {"version": core_wait.NOT_FOUND},
            "unexpected version": {"version": "main"},
            "no release named": {"body": core_wait.STALENESS_BODY},
            "a newer release named elsewhere": {"body": BODY + "Also core-v1.5.0."},
            "another title": {"title": "something else"},
            "anyone else": {"login": "someone"},
            "closed": {"state": "closed"},
        }
        for name, kwargs in cases.items():
            with self.subTest(name):
                self.assert_left(**kwargs)

    def test_each_gate_blocks_also_when_unread(self):
        cases = {
            "live instance": {"live": ["unmoved"]},
            "owner not done": {"blocks": "@k: not done"},
            "owner comments unread": {"blocks": COULD_NOT_READ},
            "owner scope": {"owed": ["a choice"]},
            "owner scope unread": {"owed": COULD_NOT_READ},
        }
        for name, kwargs in cases.items():
            with self.subTest(name):
                self.assert_left(**kwargs)

    def test_an_owner_filed_issue_closes(self):
        self.assertEqual(self.close_if_met(login="someone", association="OWNER")[0], CLOSED)


class EntryPointTest(unittest.TestCase):
    """Each entry point closes through the step and starts no closer run."""

    def test_after_a_merge(self):
        pr = {"number": 7, "body": "Refs #1", "base": {"ref": "main"}, "head": {"ref": "b"}}
        with (
            patch("consumer.close_by_code.close_if_met", return_value=CLOSED) as step,
            patch("consumer.intake.require", return_value=True),
            patch("consumer.intake.require_pr", return_value=True),
            patch("consumer.self_deploy.restart_requested", return_value=False),
            patch("consumer.poll.check_closure_from_merged_pr") as closer,
            patch("consumer.poll.verify_from_merged_pr") as verifier,
        ):
            self.assertEqual(poll.run_post_merge(REPO, pr, context="t"), f"issue #1: {CLOSED}")
        step.assert_called_once_with(REPO, 1)
        closer.assert_not_called()
        verifier.assert_not_called()

    def test_a_cleared_wait(self):
        from consumer.test_waiting import FakeGitHub

        item = Item(REPO, 1)
        with (
            FakeGitHub({(REPO, 1): {}, (REPO, 2): {"state": "closed"}}),
            patch("consumer.pool.submit_background", side_effect=lambda fn, *a: fn(*a)),
            patch("consumer.close_by_code.close_if_met", return_value=CLOSED) as step,
            patch("consumer.closure.recheck_closure") as closer,
        ):
            self.assertTrue(waiting.wait_on(item, [2], waiting.CLOSER_PENDING_REASON))
        step.assert_called_once_with(REPO, 1)
        closer.assert_not_called()

    def test_triage_looks_done(self):
        with (
            patch("consumer.close_by_code.close_if_met", return_value=CLOSED),
            patch("consumer.discard_pr.resolved_discards", return_value=[]),
            patch("consumer.triage.route_to_open_pr", return_value=None),
            patch("consumer.triage._existing_labels", return_value=set()),
            patch("consumer.triage.epic_issue_labels", return_value=set()),
            patch("consumer.triage.env_for", return_value={}),
            patch("consumer.triage.owner_input", return_value=OWNER),
            patch("consumer.triage.checkout_pr", return_value=Path("fake-workdir")),
            patch("consumer.triage.cleanup"),
            patch("consumer.triage.run_triage_check", return_value=("LOOKS_DONE", "done")),
            patch("consumer.triage.check_issue_closure") as closer,
        ):
            outcome = triage.check_ready_for_triage(REPO, 1, TITLE, BODY, "main")
        self.assertEqual(outcome, f"LOOKS_DONE: {CLOSED}")
        closer.assert_not_called()

    def test_implementer_already_done(self):
        with (
            patch("consumer.close_by_code.close_if_met", return_value=CLOSED),
            patch("consumer.implement.env_for", return_value={}),
            patch("consumer.implement.route_to_open_pr", return_value=None),
            patch("consumer.implement.owner_input", return_value=OWNER),
            patch("consumer.closure_gaps.fetch_raw_comments", return_value=[]),
            patch("consumer.implement.collect_trailers", return_value=[]),
            patch("consumer.budget.allow", return_value=True),
            patch("consumer.extensions.wait_before_implement", return_value=None),
            patch("consumer.extensions.classify_issue", return_value=None),
            patch("consumer.transition._labels_of", return_value=set()),
            patch("consumer.implement.checkout_new_branch", return_value=(Path("fake-workdir"), "fleet/issue-1")),
            patch("consumer.implement.cleanup"),
            patch("consumer.implement.run_implement", return_value=("ALREADY_DONE", "HEAD has it")),
            patch("consumer.implement.check_issue_closure") as closer,
        ):
            outcome = implement.implement_issue(REPO, 1, "title", "body", "main")
        self.assertIn(CLOSED, outcome)
        closer.assert_not_called()


if __name__ == "__main__":
    unittest.main()
