"""Lambda: forwards a GitHub webhook delivery into SQS, unmodified.

Deliberately does NOT verify the GitHub signature here -- verification happens on the
consumer side (the workstation, long-polling this queue), which is the one place that
actually needs to trust the payload before acting on it. This function's only job is
"accept it and queue it"; keeping verification out of it means a bug here can drop or
misroute a delivery, but can never let an unverified payload trigger real work.

Headers arrive already lowercased -- API Gateway HTTP APIs (v2 payload format) normalize
them, unlike REST APIs (v1), which is why this doesn't also check title-cased variants.
"""
import base64
import json
import os

import boto3

try:  # in the Lambda zip the modules sit side by side; in the repo they are a package
    from rules import should_forward
except ImportError:
    from webhook.rules import should_forward

QUEUE_URL = os.environ["QUEUE_URL"]
_sqs = boto3.client("sqs")


# The fleet's own App bot, always recognised even when FLEET_BOT_LOGINS is unset or stale.
DEFAULT_BOT_LOGINS = ("biffo-fleet[bot]",)


def _bot_logins() -> tuple:
    configured = tuple(l.strip() for l in os.environ.get("FLEET_BOT_LOGINS", "").split(",") if l.strip())
    return tuple(dict.fromkeys(DEFAULT_BOT_LOGINS + configured))


def _enabled_repos() -> frozenset:
    """owner/repo names (lowercased) the App-level webhook may deliver for. Empty = no edge
    filter; the consumer refuses non-enabled repos regardless."""
    raw = os.environ.get("ENABLED_REPOS", "")
    return frozenset(r.strip().lower() for r in raw.split(",") if r.strip())


def _repo_not_enabled(payload, enabled) -> str | None:
    """Reason to drop an App-level delivery whose repository is not enabled, else None.
    A payload with no repository (e.g. `ping`, installation events) is forwarded."""
    if not enabled or not isinstance(payload, dict):
        return None
    repo = payload.get("repository")
    name = repo.get("full_name") if isinstance(repo, dict) else None
    if isinstance(name, str) and name.lower() not in enabled:
        return f"repo-not-enabled/{name}"
    return None


FORWARDED_HEADERS = ("x-github-event", "x-hub-signature-256", "x-github-delivery")


def handler(event, context):
    body = event.get("body", "") or ""
    headers = event.get("headers", {}) or {}

    # Edge filter: drop only events the poller always ignores. Any parse problem -> forward.
    event_type = headers.get("x-github-event")
    try:
        raw = base64.b64decode(body).decode() if event.get("isBase64Encoded") else body
        payload = json.loads(raw)
    except Exception:
        payload = None
    reason = _repo_not_enabled(payload, _enabled_repos())
    if reason:
        print(f"edge: dropped {reason}", flush=True)
        return {"statusCode": 202, "body": "dropped"}
    if isinstance(payload, dict) and event_type:
        forward, reason = should_forward(event_type, payload, _bot_logins(),
                                         os.environ.get("INTAKE_LABEL", "").strip())
        if not forward:
            print(f"edge: dropped {reason}", flush=True)
            return {"statusCode": 202, "body": "dropped"}

    message_attributes = {
        name: {"DataType": "String", "StringValue": headers[name]}
        for name in FORWARDED_HEADERS
        if headers.get(name)
    }

    _sqs.send_message(
        QueueUrl=QUEUE_URL,
        MessageBody=body,
        MessageAttributes=message_attributes,
    )

    return {"statusCode": 202, "body": "queued"}
