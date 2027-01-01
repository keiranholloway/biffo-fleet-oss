"""An intake that raises an ordinary exception (a failed clone, say) is recorded and run again by the check pass. Its
message was deleted and the issue stayed with only the intake label, with nothing left to triage it."""

import json
import unittest
from unittest.mock import MagicMock, patch

from consumer import poll, pool, retry, waiting
from consumer import test_intake_routes as world
from consumer.transition import Item

R, N, LABEL = world.REPO, 7, world.LABEL
CLONE_FAILED = RuntimeError("checkout_pr: clone failed: no space")


def message(event, payload):
    return {
        "MessageId": "m1",
        "Body": json.dumps(payload),
        "MessageAttributes": {"x-github-event": {"StringValue": event}},
    }


def issues(action, labels):
    payload = {
        "action": action,
        "sender": {"login": "writer", "type": "User"},
        "changes": {"body": {}},
        "repository": {"full_name": R, "default_branch": "main"},
        "issue": {
            "number": N,
            "title": "t",
            "body": "b",
            "labels": [{"name": n} for n in labels],
            "user": {"login": "writer", "type": "User"},
        },
    }
    if action == "labeled":
        payload["label"] = {"name": LABEL}
    return message("issues", payload)


class FailedIntakeTest(world.Base):
    def setUp(self):
        super().setUp()
        retry.reset()
        self.addCleanup(retry.reset)
        self.gh = world.Gh([LABEL])
        self.failing = True

        def triage(*a, **kw):
            self.agents.append("triage")
            if self.failing:
                raise CLONE_FAILED
            self.gh.labels.append("ready")
            return "READY"

        self.logs: list = []
        for p in (patch.object(poll, "check_ready_for_triage", triage), patch.object(poll, "log", self.logs.append)):
            p.start()
            self.addCleanup(p.stop)

    def handle(self, msg):
        source = MagicMock(secret="s")
        poll._handle(source, msg)
        return source

    def check_pass(self):
        with (
            patch.object(waiting, "waiting_with_checks", return_value=[]),
            patch.object(waiting, "_open_escalated", return_value=[]),
        ):
            return waiting.check_pass()

    def test_a_failed_intake_is_triaged_by_the_check_pass_after_a_restart(self):
        for action in ("opened", "labeled"):
            with self.subTest(action=action):
                retry.reset()
                self.gh.labels, self.agents[:], self.failing = [LABEL], [], True
                source = self.handle(issues(action, [LABEL]))
                source.delete.assert_called_once()
                self.assertEqual(retry.get(Item(R, N)).intake["event"], retry.OPENED)
                retry.restart()
                self.failing = False
                self.check_pass()
                self.assertEqual(self.agents.count("triage"), 2)
                self.assertIn("ready", self.gh.labels)
                self.assertIsNone(retry.get(Item(R, N)))

    def test_a_failed_re_triage_of_an_edit_is_run_again(self):
        self.gh.labels = [LABEL, "needs-human"]
        with (
            patch.object(waiting, "open_waits", return_value=[]),
            patch.object(poll.usage_limit, "is_decision_issue", return_value=False),
        ):
            self.handle(issues("edited", self.gh.labels))
            self.assertEqual(retry.get(Item(R, N)).intake, {"event": retry.EDITED, "editors": ["writer"]})
            self.failing = False
            self.check_pass()
        self.assertEqual(self.agents.count("triage"), 2)
        self.assertIsNone(retry.get(Item(R, N)))

    def test_an_intake_that_keeps_failing_counts_against_the_retry_cap(self):
        self.handle(issues("labeled", [LABEL]))
        self.check_pass()
        self.assertEqual(retry.get(Item(R, N)).failures, 2)

    def test_a_deferred_intake_is_redelivered_not_recorded(self):
        with patch.object(poll, "check_ready_for_triage", lambda *a, **kw: pool.defer("disk headroom")):
            source = self.handle(issues("labeled", [LABEL]))
        source.delete.assert_not_called()
        self.assertIsNone(retry.get(Item(R, N)))

    def test_another_dropped_message_logs_how_to_recover(self):
        comment = message("issue_comment", {"repository": {"full_name": R}, "issue": {"number": N}})
        with patch.object(poll, "route_message", side_effect=CLONE_FAILED):
            source = self.handle(comment)
        source.delete.assert_called_once()
        self.assertIn(f"poll: message m1 is dropped; to recover: post the comment on {R}#{N} again", self.logs)


if __name__ == "__main__":
    unittest.main()
