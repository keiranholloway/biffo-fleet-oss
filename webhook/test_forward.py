import importlib
import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch


class ForwardTest(unittest.TestCase):
    def setUp(self):
        # QUEUE_URL is read at import time, so patch the env before (re)importing.
        self.env_patcher = patch.dict(os.environ, {"QUEUE_URL": "https://sqs.example/test-queue"})
        self.env_patcher.start()
        self.sqs_client = MagicMock()
        # Always stub boto3 rather than patching the real module's `client`: the real module can be half
        # imported when a background thread (fleet-metrics) is importing it, and has no `client` yet.
        fake_boto3 = MagicMock()
        fake_boto3.client.return_value = self.sqs_client
        self.modules_patcher = patch.dict(sys.modules, {"boto3": fake_boto3})
        self.modules_patcher.start()

        global forward
        import webhook.forward as forward  # noqa: PLC0415

        importlib.reload(forward)
        self.forward = forward

    def tearDown(self):
        self.modules_patcher.stop()
        self.env_patcher.stop()

    def test_forwards_body_and_relevant_headers(self):
        event = {
            "body": '{"action": "opened"}',
            "headers": {
                "x-github-event": "pull_request",
                "x-hub-signature-256": "sha256=abc123",
                "x-github-delivery": "some-uuid",
                "content-type": "application/json",  # not forwarded -- not in FORWARDED_HEADERS
            },
        }
        response = self.forward.handler(event, None)

        self.assertEqual(response, {"statusCode": 202, "body": "queued"})
        self.sqs_client.send_message.assert_called_once_with(
            QueueUrl="https://sqs.example/test-queue",
            MessageBody='{"action": "opened"}',
            MessageAttributes={
                "x-github-event": {"DataType": "String", "StringValue": "pull_request"},
                "x-hub-signature-256": {"DataType": "String", "StringValue": "sha256=abc123"},
                "x-github-delivery": {"DataType": "String", "StringValue": "some-uuid"},
            },
        )

    def test_the_intake_label_comes_from_the_environment(self):
        event = {"body": '{"action": "labeled", "label": {"name": "Fleet"}}',
                 "headers": {"x-github-event": "issues"}}
        self.forward.handler(event, None)
        self.sqs_client.send_message.assert_not_called()
        with patch.dict(os.environ, {"INTAKE_LABEL": "fleet"}):
            self.forward.handler(event, None)
        self.sqs_client.send_message.assert_called_once()

    def test_missing_headers_are_simply_omitted_not_an_error(self):
        event = {"body": "{}", "headers": {}}
        self.forward.handler(event, None)

        self.sqs_client.send_message.assert_called_once_with(
            QueueUrl="https://sqs.example/test-queue",
            MessageBody="{}",
            MessageAttributes={},
        )

    def test_missing_body_forwards_empty_string_not_none(self):
        event = {"headers": {}}
        self.forward.handler(event, None)

        _, kwargs = self.sqs_client.send_message.call_args
        self.assertEqual(kwargs["MessageBody"], "")

    def test_missing_headers_key_entirely_does_not_crash(self):
        event = {"body": "{}"}
        response = self.forward.handler(event, None)
        self.assertEqual(response["statusCode"], 202)

    def _app_delivery(self, full_name):
        payload = {"action": "opened", "repository": {"full_name": full_name}, "installation": {"id": 1}}
        return {
            "body": json.dumps(payload),
            "headers": {"x-github-event": "pull_request", "x-github-delivery": "d-1"},
        }

    def test_app_level_delivery_for_enabled_repo_is_forwarded(self):
        with patch.dict(os.environ, {"ENABLED_REPOS": "acme/one, Acme/Two"}):
            response = self.forward.handler(self._app_delivery("acme/two"), None)
        self.assertEqual(response, {"statusCode": 202, "body": "queued"})
        self.sqs_client.send_message.assert_called_once()

    def test_app_level_delivery_for_non_enabled_repo_is_dropped(self):
        with patch.dict(os.environ, {"ENABLED_REPOS": "acme/one"}):
            response = self.forward.handler(self._app_delivery("acme/other"), None)
        self.assertEqual(response, {"statusCode": 202, "body": "dropped"})
        self.sqs_client.send_message.assert_not_called()

    def test_no_enabled_repos_configured_means_no_edge_repo_filter(self):
        with patch.dict(os.environ, {"ENABLED_REPOS": ""}):
            self.forward.handler(self._app_delivery("acme/other"), None)
        self.sqs_client.send_message.assert_called_once()

    def test_payload_without_repository_is_forwarded(self):
        event = {"body": '{"zen": "x"}', "headers": {"x-github-event": "ping"}}
        with patch.dict(os.environ, {"ENABLED_REPOS": "acme/one"}):
            self.forward.handler(event, None)
        self.sqs_client.send_message.assert_called_once()


if __name__ == "__main__":
    unittest.main()
