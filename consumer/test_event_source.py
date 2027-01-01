"""The event sources (consumer/event_source.py): the same intake tests run against SQS and against the App's
webhook delivery log, then what only the delivery log does, and a start without boto3."""

import dataclasses
import hashlib
import hmac
import io
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import threading
import types
import unittest
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from consumer import (
    app_spec,
    config,
    delivery_probe,
    doctor,
    event_source,
    liveness,
    onboard,
    poll,
    pool,
    self_deploy,
)
from consumer.pool import Dispatcher, agent_slot

REPO_ROOT = Path(__file__).resolve().parent.parent
REPO = "example-owner/biffo-platform"
SECRET = "webhook-secret"
START = 1_800_000_000.0


def labeled(number=7, repo=REPO):
    return {
        "action": "labeled",
        "label": {"name": "ready"},
        "sender": {"login": "someone", "type": "User"},
        "repository": {"full_name": repo, "default_branch": "main"},
        "issue": {"number": number, "title": f"issue {number}", "body": "b"},
    }


def opened(login):
    return {
        "action": "opened",
        "repository": {"full_name": REPO, "default_branch": "main"},
        "issue": {"number": 8, "title": "t", "body": "b", "user": {"login": login, "type": "User"}},
    }


def synchronize(sha="a" * 40, head_repo=REPO):
    return {
        "action": "synchronize",
        "repository": {"full_name": REPO, "default_branch": "main"},
        "pull_request": {
            "number": 9,
            "title": "t",
            "body": "",
            "base": {"ref": "main", "repo": {"full_name": REPO}},
            "head": {"ref": "x", "sha": sha, "repo": {"full_name": head_repo}},
        },
    }


class Clock:
    def __init__(self):
        self.now = START

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeQueue:
    """An SQS client over a queue with visibility timeouts."""

    def __init__(self, clock):
        self.clock = clock
        self.messages = {}
        self.hidden = {}
        self.count = 0

    def send(self, body, attributes):
        self.count += 1
        receipt = f"r{self.count}"
        self.messages[receipt] = {
            "Body": body,
            "MessageAttributes": attributes,
            "MessageId": receipt,
            "ReceiptHandle": receipt,
        }

    def receive_message(self, **kw):
        out = []
        for receipt, message in self.messages.items():
            if self.hidden.get(receipt, 0) <= self.clock() and len(out) < kw["MaxNumberOfMessages"]:
                self.hidden[receipt] = self.clock() + event_source.VISIBILITY_TIMEOUT
                out.append(message)
        return {"Messages": out}

    def delete_message(self, QueueUrl, ReceiptHandle):
        self.messages.pop(ReceiptHandle, None)

    def change_message_visibility(self, QueueUrl, ReceiptHandle, VisibilityTimeout):
        self.hidden[ReceiptHandle] = self.clock() + VisibilityTimeout


class FakeLog:
    """GitHub's App delivery log: `GET /app/hook/deliveries` (newest first, cursor paging) and single deliveries."""

    def __init__(self, clock):
        self.clock = clock
        self.rows = []
        self.payloads = {}
        self.requests = []
        self.down = False
        self.broken_ids = set()
        self.next_id = 100

    def add(self, event, payload, guid, when=None, redelivery=False):
        self.next_id += 1
        when = self.clock() if when is None else when
        self.rows.append(
            {
                "id": self.next_id,
                "guid": guid,
                "event": event,
                "action": payload.get("action"),
                "redelivery": redelivery,
                "status_code": 502,
                "delivered_at": datetime.fromtimestamp(when, UTC).isoformat(),
            }
        )
        self.payloads[self.next_id] = {
            "headers": {"X-GitHub-Event": event, "X-GitHub-Delivery": guid},
            "payload": payload,
        }
        return self.next_id

    def get(self, path):
        self.requests.append(path)
        if self.down:
            raise delivery_probe.ProbeError("GET failed: URLError")
        url = urllib.parse.urlsplit(path)
        if url.path == delivery_probe.LIST_PATH:
            query = dict(urllib.parse.parse_qsl(url.query))
            rows = sorted(self.rows, key=lambda r: r["delivered_at"], reverse=True)
            start, size = int(query.get("cursor", 0)), int(query["per_page"])
            headers = {}
            if start + size < len(rows):
                headers["link"] = f'<https://api.github.com{url.path}?cursor={start + size}>; rel="next"'
            return delivery_probe.Response(200, headers, rows[start : start + size])
        ident = int(url.path.rsplit("/", 1)[1])
        if ident in self.broken_ids:
            return delivery_probe.Response(502, {})
        if ident not in self.payloads:
            return delivery_probe.Response(404, {})
        return delivery_probe.Response(200, {}, {"id": ident, "request": self.payloads[ident]})


class SqsWorld:
    def __init__(self, case):
        self.clock = Clock()
        self.queue = FakeQueue(self.clock)
        self.source = self.new_source()

    def new_source(self):
        return event_source.SqsSource(self.queue, "q", SECRET)

    def publish(self, event, payload, guid="g1"):
        body = json.dumps(payload)
        signature = "sha256=" + hmac.new(SECRET.encode(), body.encode(), hashlib.sha256).hexdigest()
        self.queue.send(
            body,
            {
                k: {"DataType": "String", "StringValue": v}
                for k, v in (("x-github-event", event), ("x-github-delivery", guid), ("x-hub-signature-256", signature))
            },
        )

    def receive(self):
        return self.source.receive()

    def restart(self):
        self.source = self.new_source()

    def failing_ack(self):
        return mock.patch.object(self.queue, "delete_message", side_effect=OSError("no ack"))


class LogWorld:
    def __init__(self, case):
        tmp = tempfile.TemporaryDirectory()
        case.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "delivery-log.json"
        self.clock = Clock()
        self.log = FakeLog(self.clock)
        self.source = self.new_source()
        with redirect_stdout(io.StringIO()):
            self.source.receive()  # the first start: the position begins here

    def new_source(self):
        return event_source.DeliveryLogSource(
            get=self.log.get, path=self.path, clock=self.clock, sleep=lambda seconds: None
        )

    def publish(self, event, payload, guid="g1"):
        self.log.add(event, payload, guid)

    def receive(self):
        self.clock.advance(event_source.POLL_SECONDS)
        return self.source.receive()

    def restart(self):
        self.source = self.new_source()

    def failing_ack(self):
        return mock.patch.object(self.source, "_commit", side_effect=OSError("disk full"))


class BothSources:
    """Run against each source by the two subclasses below."""

    world_class = None

    def setUp(self):
        self.out = io.StringIO()
        quiet = redirect_stdout(self.out)
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)
        self.world = self.world_class(self)
        self.dispatched = []
        for patcher in (
            mock.patch.object(
                poll, "dispatch_issue", side_effect=lambda repo, number, *a, **k: self.dispatched.append(number)
            ),
            mock.patch.object(
                poll, "dispatch_issue_triage", side_effect=lambda repo, number, *a, **k: self.dispatched.append(number)
            ),
            mock.patch.object(poll, "is_repo_maintainer", side_effect=lambda repo, login: login == "writer"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        pool.clear_deferred()

    def handle_all(self):
        messages = self.world.receive()
        for message in messages:
            poll._handle(self.world.source, message)
        return len(messages)

    def later(self):
        self.world.clock.advance(event_source.VISIBILITY_TIMEOUT + 1)

    def test_dispatch(self):
        self.world.publish("issues", labeled())
        self.assertEqual(self.handle_all(), 1)
        self.assertEqual(self.dispatched, [7])
        self.later()
        self.assertEqual(self.handle_all(), 0)

    def test_the_intake_label_event_is_received(self):
        payload = labeled()
        payload["label"] = {"name": "fleet"}
        payload["issue"]["labels"] = [{"name": "fleet"}]
        with mock.patch.object(poll.intake, "label", return_value="fleet"), \
                mock.patch.object(event_source.config, "get",
                                  return_value=dataclasses.replace(config.get(), intake_label="fleet")), \
                mock.patch.object(poll, "_intake_triage",
                                  side_effect=lambda repo, number, *a, **k: self.dispatched.append(number)):
            self.world.publish("issues", payload | {"sender": {"login": "writer", "type": "User"}})
            self.handle_all()
        self.assertEqual(self.dispatched, [7])

    def test_author_trust_applies(self):
        self.world.publish("issues", opened("stranger"), "g1")
        self.handle_all()
        self.assertEqual(self.dispatched, [])
        self.world.publish("issues", opened("writer"), "g2")
        self.handle_all()
        self.assertEqual(self.dispatched, [8])

    def test_a_fork_pr_is_ignored(self):
        with mock.patch.object(poll, "dispatch_pr") as dispatch:
            self.world.publish("pull_request", synchronize(head_repo="stranger/fork"))
            self.handle_all()
        dispatch.assert_not_called()

    def test_duplicate_is_not_dispatched_twice(self):
        running, release, runs = threading.Event(), threading.Event(), []

        def prosecute(*args):
            runs.append(args[2])
            running.set()
            release.wait(5)

        with (
            mock.patch.object(poll, "_dispatch_pr", side_effect=prosecute),
            mock.patch.object(poll, "_loop_tripped", return_value=False),
            mock.patch.object(poll, "_stateless_open", return_value=False),
            mock.patch.object(poll, "_no_dead_end"),
            mock.patch.object(poll.waiting, "take_met_pr_wait", return_value=False),
        ):
            self.world.publish("pull_request", synchronize(), "same-guid")
            first = self.world.receive()
            worker = threading.Thread(target=poll._handle, args=(self.world.source, first[0]))
            worker.start()
            self.assertTrue(running.wait(5))
            self.world.publish("pull_request", synchronize(), "same-guid")  # delivered again while it runs
            self.handle_all()
            release.set()
            worker.join(5)
            self.later()
            self.assertEqual(self.handle_all(), 0)
        self.assertEqual(runs, ["a" * 40])

    def test_a_handler_that_fails_consumes_the_event(self):
        self.world.publish("issues", labeled())
        with mock.patch.object(poll, "dispatch_issue", side_effect=RuntimeError("boom")) as dispatch:
            self.handle_all()
            self.later()
            self.assertEqual(self.handle_all(), 0)
        self.assertEqual(dispatch.call_count, 1)
        self.assertIn("unhandled error", self.out.getvalue())

    def test_an_event_that_could_not_be_acknowledged_is_retried(self):
        self.world.publish("issues", labeled())
        (message,) = self.world.receive()
        with self.world.failing_ack():
            poll._handle(self.world.source, message)
        self.assertIn("failed to delete", self.out.getvalue())
        self.assertEqual(self.handle_all(), 0)  # still hidden
        self.later()
        self.assertEqual(self.handle_all(), 1)
        self.assertEqual(self.dispatched, [7, 7])
        self.later()
        self.assertEqual(self.handle_all(), 0)

    def _defer_once(self):
        dispatcher = Dispatcher(1)
        pool.set_dispatcher(dispatcher)
        self.addCleanup(pool.set_dispatcher, None)
        self.addCleanup(dispatcher.drain)

        def needs_agent(*a, **k):
            with agent_slot():
                pass

        self.world.publish("issues", labeled())
        with (
            mock.patch.object(poll, "dispatch_issue", side_effect=needs_agent),
            mock.patch.object(self_deploy, "restart_requested", return_value=True),
        ):
            self.assertEqual(self.handle_all(), 1)
        self.assertEqual(len(dispatcher.deferred_messages), 1)
        return dispatcher

    def test_a_deferred_event_is_redelivered_after_the_visibility_timeout(self):
        self._defer_once()
        self.assertEqual(self.handle_all(), 0)
        self.later()
        self.assertEqual(self.handle_all(), 1)
        self.assertEqual(self.dispatched, [7])

    def test_a_released_deferred_event_is_redelivered_at_once(self):
        dispatcher = self._defer_once()
        source, message = dispatcher.deferred_messages[0]
        source.release(message)
        self.assertEqual(self.handle_all(), 1)
        self.assertEqual(self.dispatched, [7])

    def test_restart_does_not_repeat_a_handled_event(self):
        self.world.publish("issues", labeled())
        self.handle_all()
        self.world.restart()
        self.later()
        self.assertEqual(self.handle_all(), 0)
        self.assertEqual(self.dispatched, [7])

    def test_restart_redelivers_an_event_cut_off_before_it_was_handled(self):
        self.world.publish("issues", labeled())
        self.assertEqual(len(self.world.receive()), 1)  # the poller dies here
        self.world.restart()
        self.later()
        self.assertEqual(self.handle_all(), 1)
        self.assertEqual(self.dispatched, [7])

    def test_restart_delivers_what_arrived_while_down(self):
        self.world.publish("issues", labeled(1), "g1")
        self.handle_all()
        self.world.clock.advance(30 * 60)
        self.world.publish("issues", labeled(2), "g2")
        self.world.restart()
        self.handle_all()
        self.assertEqual(self.dispatched, [1, 2])

    def test_run_dispatches_and_a_drain_releases_deferred_work(self):
        """The real receive loop: one event handled and acknowledged, one deferred and released at exit."""
        seen = threading.Event()
        stop = []

        def dispatch(repo, number, *a, **k):
            if number == 1:
                self.dispatched.append(number)
                return
            try:
                pool.defer("draining")
            finally:
                seen.set()

        self.world.publish("issues", labeled(1), "g1")
        self.world.publish("issues", labeled(2), "g2")
        source = self.world.source
        receive = source.receive

        def loop_receive():
            if stop:
                seen.wait(5)
                raise KeyboardInterrupt  # leave the loop through its `finally`, as a drain does
            stop.append(1)
            self.world.clock.advance(event_source.POLL_SECONDS)
            return receive()

        with (
            mock.patch.object(source, "receive", loop_receive),
            mock.patch.object(event_source, "open_source", return_value=source),
            mock.patch.object(poll, "dispatch_issue", side_effect=dispatch),
            mock.patch.object(poll, "touch_heartbeat"),
            mock.patch.object(poll, "_startup_backstop_job"),
            mock.patch.object(poll, "_startup_waiting_job"),
            mock.patch.object(poll, "recover_leaked_claims"),
            mock.patch.object(poll, "_install_drain_signal_handlers"),
            mock.patch.object(poll.tmp_hygiene, "reap_stale"),
            mock.patch.object(poll.tmp_hygiene, "trim_caches_daily"),
            mock.patch.object(poll.tmp_hygiene, "reap_literal_tmp_hourly"),
            mock.patch("consumer.startup_migration.migrate_default_paths"),
            mock.patch("consumer.startup_migration.migrate_in_progress_label"),
            mock.patch("consumer.precondition.reroute_needs_human"),
            mock.patch("consumer.edge_deploy.reconcile") as reconcile,
            mock.patch("consumer.gh_app.check_installation_permissions"),
            self.assertRaises(KeyboardInterrupt),
        ):
            poll.run("q", SECRET)
        self.assertEqual(self.dispatched, [1])
        self.assertEqual(reconcile.called, source.uses_aws)
        again = self.world.receive()  # only the deferred one, with no wait for the visibility timeout
        self.assertEqual([json.loads(m["Body"])["issue"]["number"] for m in again], [2])


class SqsSourceTest(BothSources, unittest.TestCase):
    world_class = SqsWorld

    def test_a_bad_signature_is_still_discarded(self):
        self.world.publish("issues", labeled())
        message = next(iter(self.world.queue.messages.values()))
        message["Body"] = json.dumps(labeled(666))
        self.handle_all()
        self.assertEqual(self.dispatched, [])
        self.assertIn("signature verification FAILED", self.out.getvalue())


class DeliveryLogSourceTest(BothSources, unittest.TestCase):
    world_class = LogWorld

    def numbers(self, messages):
        return [json.loads(m["Body"])["issue"]["number"] for m in messages]

    def test_messages_verify_only_with_this_process_s_own_key(self):
        self.world.publish("issues", labeled())
        message = self.world.receive()[0]
        signature = message["MessageAttributes"]["x-hub-signature-256"]["StringValue"]
        body = message["Body"].encode()
        self.assertTrue(poll.verify(self.world.source.secret, body, signature))
        self.assertFalse(poll.verify(SECRET, body, signature))
        self.assertNotEqual(self.world.new_source().secret, self.world.source.secret)

    def test_only_get_requests_under_the_delivery_log_are_made(self):
        self.world.publish("issues", labeled())
        self.handle_all()
        self.assertTrue(
            all(p.startswith(delivery_probe.LIST_PATH) and "attempts" not in p for p in self.world.log.requests)
        )

    def test_a_redelivery_of_a_handled_guid_is_not_run_again_even_after_a_restart(self):
        self.world.publish("issues", labeled(), "same")
        self.handle_all()
        self.world.restart()
        self.world.clock.advance(3600)
        self.world.log.add("issues", labeled(), "same", redelivery=True)
        self.assertEqual(self.handle_all(), 0)
        self.assertEqual(self.dispatched, [7])

    def test_the_first_start_does_not_replay_the_log(self):
        self.world.path.unlink()
        self.world.log.add("issues", labeled(), "old")
        self.world.restart()
        self.assertEqual(self.world.receive(), [])
        self.assertIn("not replayed", self.out.getvalue())
        self.world.publish("issues", labeled(2), "new")
        self.assertEqual(self.numbers(self.world.receive()), [2])

    def test_a_backlog_longer_than_a_page_arrives_oldest_first_in_batches(self):
        for n in range(1, 251):
            self.world.log.add("issues", labeled(n), f"g{n}", when=START + n)
        self.world.clock.advance(600)
        got = []
        for _ in range(30):
            got += self.numbers(self.world.receive())
            for message in list(self.world.source._state["pending"]):
                if self.world.source._hidden.get(message, 0) > self.world.clock():
                    self.world.source.delete({"ReceiptHandle": message})
        self.assertEqual(got, list(range(1, 251)))

    def test_no_wait_while_more_deliveries_are_ready(self):
        for n in range(event_source.BATCH):
            self.world.log.add("issues", {**labeled(n), "label": {"name": "epic"}}, f"dull{n}", when=START + 1)
        self.world.log.add("issues", labeled(), "wanted", when=START + 2)
        waits = []
        self.world.source.sleep = waits.append
        self.assertEqual(self.world.receive(), [])  # a whole batch with nothing to do
        self.assertEqual(waits, [])
        self.assertEqual(self.numbers(self.world.source.receive()), [7])

    def test_an_entry_that_shows_up_late_is_still_delivered(self):
        self.world.publish("issues", labeled(1), "g1")
        self.handle_all()
        self.world.log.add("issues", labeled(2), "late", when=self.world.clock() - 60)
        self.handle_all()
        self.assertEqual(self.dispatched, [1, 2])

    def test_what_the_aws_edge_drops_is_dropped_here(self):
        dull = {**labeled(), "label": {"name": "epic"}}
        self.world.publish("issues", dull, "g1")
        self.world.publish("issues", {**labeled(), "action": "assigned"}, "g2")
        self.world.publish("ping", {"zen": "x"}, "g3")
        before = len(self.world.log.requests)
        self.assertEqual(self.world.receive(), [])
        singles = [p for p in self.world.log.requests[before:] if "?" not in p]
        self.assertEqual(len(singles), 1)  # only the label needs its payload to be judged
        self.assertEqual(self.world.source._state["pending"], {})

    def test_an_unreadable_log_is_retried_with_a_back_off(self):
        self.world.publish("issues", labeled())
        self.world.log.down = True
        self.assertEqual(self.world.receive(), [])
        self.assertEqual(self.world.receive(), [])
        before = len(self.world.log.requests)
        self.world.clock.advance(1)
        self.world.source.receive()  # not due yet: no request
        self.assertEqual(len(self.world.log.requests), before)
        self.assertIn("read failed", self.out.getvalue())
        self.world.log.down = False
        self.world.clock.advance(event_source.MAX_BACKOFF_SECONDS)
        self.handle_all()
        self.assertEqual(self.dispatched, [7])

    def test_a_delivery_that_cannot_be_fetched_is_retried(self):
        ident = self.world.log.add("issues", labeled(), "g1")
        self.world.log.broken_ids.add(ident)
        self.assertEqual(self.world.receive(), [])
        self.assertIn("could not be fetched", self.out.getvalue())
        self.world.restart()
        self.world.log.broken_ids.clear()
        self.handle_all()
        self.assertEqual(self.dispatched, [7])

    def test_a_delivery_gone_from_the_log_is_reported_lost(self):
        ident = self.world.log.add("issues", labeled(), "g1")
        del self.world.log.payloads[ident]
        self.assertEqual(self.world.receive(), [])
        self.assertIn("LOST", self.out.getvalue())
        self.assertEqual(self.world.source._state["pending"], {})

    def test_an_outage_longer_than_the_log_keeps_is_logged(self):
        self.world.publish("issues", labeled(1), "g1")
        self.handle_all()
        self.world.clock.advance(10 * 24 * 3600)
        self.world.log.rows.clear()  # GitHub no longer keeps anything from before the outage
        self.world.publish("issues", labeled(2), "g2")
        self.world.restart()
        self.handle_all()
        self.assertIn("OUTAGE LONGER THAN THE LOG CAN RECOVER", self.out.getvalue())
        self.assertIn("startup recovery", self.out.getvalue())
        self.assertEqual(self.dispatched, [1, 2])

    def test_an_outage_that_leaves_the_log_empty_is_logged(self):
        self.world.clock.advance(10 * 24 * 3600)
        self.world.restart()
        self.world.receive()
        self.assertIn("OUTAGE", self.out.getvalue())

    def test_no_outage_report_when_the_log_still_reaches_back_or_the_gap_is_short(self):
        self.world.publish("issues", labeled(1), "g1")
        self.handle_all()
        self.world.clock.advance(5 * 3600)
        self.world.restart()
        self.handle_all()  # the old delivery is still listed
        self.world.log.rows.clear()
        self.handle_all()  # a quiet log between two close reads
        self.assertNotIn("OUTAGE", self.out.getvalue())

    def test_an_unreadable_read_position_stops_the_start(self):
        self.world.path.write_text("{")
        with self.assertRaises(event_source.SourceError):
            self.world.new_source()

    def test_the_queue_age_is_not_read(self):
        cfg = config.from_dict({"events": {"source": "delivery-log"}})
        with (
            mock.patch.dict(os.environ, {"QUEUE_URL": "https://sqs.example/q"}),
            mock.patch.object(config, "get", return_value=cfg),
            mock.patch.dict(sys.modules, {"boto3": None}),
            mock.patch.object(liveness, "log") as log,
        ):
            self.assertIsNone(liveness.queue_oldest_age_seconds())
        log.assert_not_called()


class SelectionTest(unittest.TestCase):
    def test_sqs_is_the_default_and_a_queue_url_is_enough(self):
        self.assertEqual(config.from_dict({}).event_source, "sqs")
        client = object()
        fake = types.SimpleNamespace(client=lambda name: client)
        with (
            mock.patch.dict(sys.modules, {"boto3": fake}),
            mock.patch.object(config, "get", return_value=config.from_dict({})),
        ):
            source = event_source.open_source("https://sqs.example/q", SECRET)
        self.assertIsInstance(source, event_source.SqsSource)
        self.assertEqual((source.client, source.queue_url, source.secret), (client, "https://sqs.example/q", SECRET))

    def test_the_key_selects_the_delivery_log_and_a_typo_is_an_error(self):
        self.assertEqual(config.from_dict({"events": {"source": "delivery-log"}}).event_source, "delivery-log")
        with self.assertRaises(config.ConfigError):
            config.from_dict({"events": {"source": "deliverylog"}})

    def test_a_config_error_is_still_reported_by_preflight_and_recorded_at_startup(self):
        broken = mock.patch.object(config, "get", side_effect=config.ConfigError("config: broken"))
        err = io.StringIO()
        with broken, redirect_stderr(err):
            self.assertEqual(poll.main(["--preflight"]), 1)
        self.assertIn("preflight FAILED: config: broken", err.getvalue())
        with (
            broken,
            mock.patch.object(self_deploy, "record_startup_error") as record,
            self.assertRaises(config.ConfigError),
        ):
            poll.main([])
        record.assert_called_once()


class DoctorTest(unittest.TestCase):
    def run_checks(self, delivery_log):
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / "app.pem"
            key.write_text("k")
            key.chmod(0o600)
            path = Path(tmp) / "config.toml"
            path.write_text(
                f'[app]\nid = "1"\nkey_path = "{key}"\n[owners]\nlogins = ["acme"]\n'
                '[repos]\nenabled = ["acme/one"]\nfleet = "acme/fleet"\n[events]\nsource = "delivery-log"\n'
            )
            probes = doctor.Probes(
                which=lambda t: f"/usr/bin/{t}",
                version=lambda t: f"{t} 1.0",
                claude_logged_in=lambda: True,
                installation_permissions=lambda: {"acme": dict(app_spec.PERMISSIONS)},
                http_status=mock.Mock(side_effect=AssertionError("ingress probed")),
                sqs_attributes=mock.Mock(side_effect=AssertionError("SQS probed")),
                repo_labels=lambda repo: set(onboard.canonical_labels()),
                environ={},
                delivery_log=delivery_log,
                declared_runtimes=lambda repo: {},
            )
            with mock.patch.dict(sys.modules, {"boto3": None}):
                return {r.name: r for r in doctor.run_checks(probes, path)}

    def test_the_aws_checks_are_skipped(self):
        results = self.run_checks(lambda: None)
        self.assertNotIn("sqs", results)
        self.assertNotIn("ingress", results)
        self.assertEqual([r for r in results.values() if r.status != doctor.OK], [])

    def test_an_unreadable_delivery_log_fails_with_its_fix(self):
        results = self.run_checks(mock.Mock(side_effect=event_source.SourceError("HTTP 404")))
        self.assertEqual(results["delivery-log"].status, doctor.FAIL)
        self.assertIn("webhook URL", results["delivery-log"].fix)


# Run in a fresh interpreter: boto3 is blocked before any fleet module is imported.
WITHOUT_BOTO3 = textwrap.dedent("""
    import sys

    class NoBoto:
        def find_spec(self, name, path=None, target=None):
            if name.split(".")[0] in ("boto3", "botocore"):
                raise ImportError(f"{name} is blocked")

    sys.meta_path.insert(0, NoBoto())
    from unittest import mock
    from consumer import delivery_probe, gh_app, poll, self_deploy

    reads = []

    def get(path):
        reads.append(path)
        self_deploy.request_restart()  # one read, then drain and exit
        return delivery_probe.Response(200, {}, [])

    with mock.patch.object(delivery_probe, "http_get", get), \\
            mock.patch.object(gh_app, "check_installation_permissions"), \\
            mock.patch.object(gh_app, "mint_jwt", return_value="t"), \\
            mock.patch.object(gh_app, "installations", return_value={"acme": 1}), \\
            mock.patch.object(gh_app, "installation_token", return_value="t"), \\
            mock.patch("time.sleep", lambda s: None if s <= 20 else __import__("threading").Event().wait()):
        rc = poll.main(sys.argv[1:])
    try:
        import boto3
    except ImportError:
        print(f"rc={rc} reads={len(reads)} boto3 blocked")
""")


class NoBoto3Test(unittest.TestCase):
    def run_poller(self, *args):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = Path(tmp.name) / "config.toml"
        cfg.write_text(
            f'[app]\nid = "1"\n[repos]\nenabled = []\n[events]\nsource = "delivery-log"\n'
            f'[paths]\nstate_dir = "{tmp.name}/state"\n'
        )
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("AWS_") and k not in ("QUEUE_URL", "GITHUB_WEBHOOK_SECRET")
        }
        env.update(
            {
                config.ENV_VAR: str(cfg),
                "FLEET_STATE_DIR": f"{tmp.name}/state",
                "FLEET_HEARTBEAT_PATH": f"{tmp.name}/heartbeat",
            }
        )
        run = subprocess.run(
            [sys.executable, "-c", WITHOUT_BOTO3, *args],
            check=False,
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        return run, Path(tmp.name)

    def test_the_poller_starts_without_boto3_or_aws_settings(self):
        run, tmp = self.run_poller()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("poll: listening on the App's webhook delivery log", run.stdout)
        self.assertIn("rc=0 reads=1 boto3 blocked", run.stdout)
        self.assertNotIn("boto3 is blocked", run.stdout + run.stderr)  # nothing tried it and logged a failure
        self.assertTrue((tmp / "state" / event_source.POSITION_FILE).is_file())

    def test_preflight_passes_without_boto3_and_leaves_the_read_position_alone(self):
        run, tmp = self.run_poller("--preflight")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("preflight ok", run.stdout)
        self.assertIn("rc=0 reads=1 boto3 blocked", run.stdout)
        self.assertFalse((tmp / "state" / event_source.POSITION_FILE).exists())


if __name__ == "__main__":
    unittest.main()
