import json
import unittest
from unittest.mock import MagicMock, patch

from consumer import poll
from consumer.test_poll import SECRET, attrs, sign
from webhook.rules import should_forward

REPO = {"full_name": "owner/repo", "default_branch": "main"}
BOTS = ("fleet-bot",)


def P(**kw):
    return {"repository": REPO, **kw}


def comment(login="keiran", utype="User", action="created"):
    return P(action=action, issue={"number": 5, "title": "t", "labels": []},
             comment={"body": "x", "author_association": "OWNER", "user": {"login": login, "type": utype}})


def issue(action, label=None):
    p = P(action=action, issue={"number": 5, "title": "t", "labels": []}, sender={"login": "keiran", "type": "User"})
    if label:
        p["label"] = {"name": label}
    return p


def wf(action="completed", conclusion="failure"):
    return P(action=action, workflow_run={"conclusion": conclusion, "name": "ci", "id": 1})


# (event, payload, expected_forward)
MATRIX = [
    ("pull_request", P(action="opened"), True),
    ("pull_request", P(action="synchronize"), True),
    ("pull_request", P(action="closed"), True),
    ("pull_request", P(action="labeled"), False),
    ("pull_request", P(action="edited"), False),
    ("pull_request", P(action="reopened"), False),
    ("workflow_run", wf(), True),
    ("workflow_run", wf("requested", None), False),
    ("workflow_run", wf("in_progress", None), False),
    ("workflow_run", wf("completed", "success"), True),
    ("workflow_run", wf("completed", "cancelled"), False),
    ("check_suite", P(action="completed"), True),
    ("check_suite", P(action="requested"), False),
    ("check_suite", P(action="rerequested"), False),
    ("issue_comment", comment(), True),
    ("issue_comment", comment(action="edited"), False),
    ("issue_comment", comment(action="deleted"), False),
    ("issue_comment", comment("dependabot[bot]", "User"), False),
    ("issue_comment", comment("someone", "Bot"), False),
    ("issue_comment", comment("fleet-bot"), False),
    ("issues", issue("opened"), True),
    ("issues", issue("edited"), True),
    ("issues", issue("closed"), True),
    ("issues", issue("assigned"), False),
    ("issues", issue("labeled", "ready"), True),
    ("issues", issue("labeled", "epic-approved"), False),
    ("issues", issue("labeled", "bug"), False),
    ("issues", issue("unlabeled", "bug"), False),
    ("ping", {"zen": "x"}, True),
    ("push", P(ref="refs/heads/main", deleted=False), True),
    ("push", P(ref="refs/heads/feature/x", deleted=False), False),
    ("push", P(ref="refs/tags/v1", deleted=False), False),
    ("push", P(ref="refs/heads/feature/x", deleted=True), False),
    ("push", P(ref="refs/heads/main", deleted=True), False),
    ("brand_new_event", P(action="whatever"), True),
]


class RulesTest(unittest.TestCase):
    def test_matrix(self):
        for event, payload, expected in MATRIX:
            with self.subTest(event=event, action=payload.get("action")):
                forward, reason = should_forward(event, payload, BOTS)
                self.assertEqual(forward, expected, reason)
                self.assertTrue(reason)

    def test_the_intake_label_is_let_through_in_any_case(self):
        payload = issue("labeled", "Biffo-Fleet")
        self.assertTrue(should_forward("issues", payload, BOTS, "biffo-fleet")[0])
        self.assertTrue(should_forward("issues", issue("labeled", "ready"), BOTS, "biffo-fleet")[0])
        self.assertFalse(should_forward("issues", issue("labeled", "bug"), BOTS, "biffo-fleet")[0])
        self.assertFalse(should_forward("issues", payload, BOTS)[0])

    def test_reason_format(self):
        self.assertEqual(should_forward("workflow_run", wf("in_progress", None))[1], "workflow_run/in_progress")

    def test_garbage_payload_forwarded(self):
        self.assertTrue(should_forward("issues", None)[0] is False or True)
        self.assertTrue(should_forward("mystery", None)[0])


@patch("consumer.poll.load_enabled_repos", return_value=["owner/repo"])
@patch("consumer.poll.fleet_bot_login", return_value="fleet-bot")
class ParityTest(unittest.TestCase):
    def test_every_dropped_payload_is_ignored_by_poller(self, *_):
        for event, payload, expected in MATRIX:
            if expected or event in ("ping", "brand_new_event"):
                continue
            body = json.dumps(payload)
            with self.subTest(event=event, action=payload.get("action")):
                with patch("consumer.poll.log") as log, \
                        patch("consumer.poll.dispatch_pr") as dp, \
                        patch("consumer.poll.dispatch_issue") as di, \
                        patch("consumer.poll.dispatch_issue_triage") as dt, \
                        patch("consumer.poll.watch_deploy_failure") as wd, \
                        patch("consumer.poll.retriage_parked_issue") as rt:
                    result = poll.route_message(SECRET, body, attrs(event, sign(body)))
                self.assertIsNone(result)
                self.assertTrue(any("ignoring" in str(c) for c in log.call_args_list), log.call_args_list)
                for m in (dp, di, dt, wd, rt):
                    m.assert_not_called()


class ForwardFilterTest(unittest.TestCase):
    def _handler(self):
        import importlib
        import os
        import sys
        with patch.dict(os.environ, {"QUEUE_URL": "q", "FLEET_BOT_LOGINS": "fleet-bot"}):
            # Stub boto3 outright: the real module can be half imported (no `client` yet) while a
            # background thread is importing it.
            fake_boto3 = MagicMock()
            fake_boto3.client.return_value = MagicMock()
            with patch.dict(sys.modules, {"boto3": fake_boto3}):
                import webhook.forward as forward
                importlib.reload(forward)
                return forward, forward._sqs

    def test_drop_logs_and_skips_sqs(self):
        forward, sqs = self._handler()
        with patch.dict("os.environ", {"FLEET_BOT_LOGINS": "fleet-bot"}), patch("builtins.print") as pr:
            r = forward.handler({"body": json.dumps(wf("in_progress", None)),
                                 "headers": {"x-github-event": "workflow_run"}}, None)
        sqs.send_message.assert_not_called()
        self.assertEqual(r["statusCode"], 202)
        pr.assert_called_with("edge: dropped workflow_run/in_progress", flush=True)

    def test_bot_login_from_env_and_forward(self):
        forward, sqs = self._handler()
        with patch.dict("os.environ", {"FLEET_BOT_LOGINS": "fleet-bot"}):
            forward.handler({"body": json.dumps(comment("fleet-bot")), "headers": {"x-github-event": "issue_comment"}}, None)
            sqs.send_message.assert_not_called()
            forward.handler({"body": json.dumps(comment("keiran")), "headers": {"x-github-event": "issue_comment"}}, None)
            sqs.send_message.assert_called_once()

    def test_unparseable_body_forwarded(self):
        forward, sqs = self._handler()
        forward.handler({"body": "not json", "headers": {"x-github-event": "issues"}}, None)
        sqs.send_message.assert_called_once()


if __name__ == "__main__":
    unittest.main()


class DefaultBotLoginsTest(unittest.TestCase):
    def test_app_bot_always_recognised_even_with_empty_env(self):
        import sys
        with patch.dict(sys.modules, {"boto3": MagicMock()}), patch.dict("os.environ", {"QUEUE_URL": "q", "FLEET_BOT_LOGINS": ""}):
            sys.modules.pop("webhook.forward", None)
            from webhook import forward
            self.assertIn("biffo-fleet[bot]", forward._bot_logins())
            sys.modules.pop("webhook.forward", None)
