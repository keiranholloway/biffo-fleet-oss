"""Event intake behind one interface, with two sources picked by `[events] source`:

* `sqs` (default): the queue the AWS ingress fills. Each message is the delivery as GitHub signed it,
  and the poller verifies that signature with the App's webhook secret.
* `delivery-log`: no AWS. The App's own webhook delivery log (`GET /app/hook/deliveries`) is read with
  the App JWT. The log returns the payload as parsed JSON, not as the signed bytes, so GitHub's signature
  cannot be checked: a delivery is trusted only because it was fetched from GitHub's API with the App's
  own credentials. Each fetched delivery is stamped with a random key that exists only in this process,
  so the handlers verify every message the same way whichever source it came from.

A source hands the poller messages in the SQS shape (`Body`, `MessageAttributes`, `MessageId`,
`ReceiptHandle`) and takes them back as SQS does: `delete` once handled, `extend` while a handler still
runs, `release` to have it redelivered at once, `delay` to have it redelivered no sooner than a given time. A message that is never deleted is delivered again.

boto3 is imported only when the SQS source is opened.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
import urllib.parse
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from consumer import app_spec, config, delivery_probe, gh_app, lease
from webhook.rules import forwarded_pairs, should_forward

SQS, DELIVERY_LOG = config.EVENT_SOURCES

# How long a message handed out stays hidden unless extended or released.
VISIBILITY_TIMEOUT = 1200
BATCH = 10

# SQS counts its 12-hour visibility ceiling from the receipt, not from the call that changes the timeout, and refuses
# (never shortens) a longer one. The margin covers the time the request takes.
SQS_MAX_IN_FLIGHT_SECONDS = 12 * 3600
SQS_IN_FLIGHT_MARGIN_SECONDS = 60
SQS_RECEIVED_AT = "ReceivedAt"  # added to a received message: time.monotonic() just before it was asked for

# The delivery log.
POLL_SECONDS = 20.0
MAX_BACKOFF_SECONDS = 300.0
# Each read goes this far back behind the newest delivery already seen, for entries that show up late.
OVERLAP_SECONDS = 10 * 60
# How long the GUID of a handled delivery is remembered, so that a redelivery of it is not run again.
KEEP_GUIDS_SECONDS = 7 * 24 * 3600
# After a gap between reads longer than this, the log must still reach back to the last read.
OUTAGE_CHECK_SECONDS = 60 * 60
POSITION_FILE = "delivery-log.json"


class SourceError(RuntimeError):
    """The source cannot be read. The message never holds a response body or a credential."""


def _log(msg: str) -> None:
    print(msg, flush=True)


def receive_count(message: dict) -> int:
    """How many times the source has handed this message out (SQS's ApproximateReceiveCount, a string); 1 when the
    message does not say or says something that is not a positive number."""
    try:
        return max(1, int(message["Attributes"]["ApproximateReceiveCount"]))
    except (KeyError, TypeError, ValueError):
        return 1


class SqsSource:
    """The ingress queue. Errors from the client propagate: the supervisor restarts the poller."""

    uses_aws = True

    def __init__(self, client, queue_url: str, secret: str):
        self.client = client
        self.queue_url = queue_url
        self.secret = secret

    @property
    def description(self) -> str:
        return self.queue_url

    def receive(self) -> list[dict]:
        asked = time.monotonic()
        response = self.client.receive_message(
            QueueUrl=self.queue_url,
            MaxNumberOfMessages=BATCH,
            WaitTimeSeconds=20,
            MessageAttributeNames=["All"],
            MessageSystemAttributeNames=["ApproximateReceiveCount"],
        )
        messages = response.get("Messages", [])
        for message in messages:
            message[SQS_RECEIVED_AT] = asked
        return messages

    def delete(self, message: dict) -> None:
        self.client.delete_message(QueueUrl=self.queue_url, ReceiptHandle=message["ReceiptHandle"])

    def extend(self, message: dict) -> None:
        self.client.change_message_visibility(
            QueueUrl=self.queue_url, ReceiptHandle=message["ReceiptHandle"], VisibilityTimeout=VISIBILITY_TIMEOUT
        )

    def release(self, message: dict) -> None:
        self.client.change_message_visibility(
            QueueUrl=self.queue_url, ReceiptHandle=message["ReceiptHandle"], VisibilityTimeout=0
        )

    def delay(self, message: dict, seconds: int) -> None:
        """Hides the message for `seconds`, or for as much of that as SQS still allows this receipt."""
        now = time.monotonic()
        elapsed = now - message.get(SQS_RECEIVED_AT, now)
        left = int(SQS_MAX_IN_FLIGHT_SECONDS - SQS_IN_FLIGHT_MARGIN_SECONDS - elapsed)
        seconds = max(0, min(seconds, left))
        self.client.change_message_visibility(
            QueueUrl=self.queue_url, ReceiptHandle=message["ReceiptHandle"], VisibilityTimeout=seconds
        )


def _stamp(when: float) -> str:
    return datetime.fromtimestamp(when, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _get_ok(get: Callable, path: str):
    resp = get(path)
    if resp.status != 200:
        hint = " (does the App have a webhook URL, with Active ticked?)" if resp.status == 404 else ""
        raise SourceError(f"GET {path.split('?')[0]} failed: HTTP {resp.status}{hint}")
    return resp


def _list_page(get: Callable, per_page: int, cursor: str | None = None) -> tuple[list[dict], str | None]:
    """One page of the log, newest first, and the cursor of the next one."""
    query = {"per_page": per_page, **({"cursor": cursor} if cursor else {})}
    resp = _get_ok(get, f"{delivery_probe.LIST_PATH}?{urllib.parse.urlencode(query)}")
    rows = resp.body
    if not isinstance(rows, list) or not all(
        isinstance(r, dict) and isinstance(r.get("id"), int) and isinstance(r.get("guid"), str) and r["guid"]
        for r in rows
    ):
        raise SourceError(f"GET {delivery_probe.LIST_PATH} returned something other than a list of deliveries")
    return rows, delivery_probe._next_cursor(resp.headers.get("link", ""))


def check_delivery_log(get: Callable | None = None) -> None:
    """Raises unless the App's delivery log can be listed. Reads only; the read position is not touched."""
    _list_page(get or delivery_probe.http_get, 1)


def _time_of(row: dict) -> float | None:
    when = delivery_probe._time_of(row)
    return when.timestamp() if when else None


def _wanted(row: dict) -> bool:
    """False for a listed delivery the poller never acts on, so it is not even fetched."""
    event = row.get("event")
    if event not in app_spec.EVENTS:
        return False
    return event == "push" or f"{event}/{row.get('action')}" in forwarded_pairs()


class DeliveryLogSource:
    """The App's webhook delivery log, read by polling.

    The read position is a state file: the newest delivery time seen, the deliveries still to be handled
    (`pending`) and the GUIDs already handled (`done`). A delivery is recorded as pending before it is
    handed out and leaves only on delete(), so one cut off by a restart is delivered again, and a GUID
    that is pending or done is never added twice. The first start records what the log already holds as
    done: nothing older than the first start is replayed.
    """

    uses_aws = False
    description = "the App's webhook delivery log"

    def __init__(
        self,
        get: Callable | None = None,
        path: Path | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.get = get or delivery_probe.http_get
        self.path = Path(path) if path else lease.state_dir() / POSITION_FILE
        self.clock = clock
        self.sleep = sleep
        self.secret = secrets.token_hex(32)  # never leaves this process; see the module docstring
        self._lock = threading.Lock()
        self._state = self._load()
        self._hidden: dict[str, float] = {}  # guid -> not to be handed out before (in memory: a restart retries)
        self._failures: dict[str, int] = {}  # guid -> failed fetches, for the back-off
        self._deliveries: dict[str, int] = {}  # guid -> times handed out (in memory: a restart counts again from 1)
        self._next_read = 0.0
        self._read_failures = 0

    # -- state

    def _load(self) -> dict:
        try:
            text = self.path.read_text()
        except FileNotFoundError:
            return {"position": None, "polled_at": None, "pending": {}, "done": {}}
        try:
            state = json.loads(text)
            if not isinstance(state["pending"], dict) or not isinstance(state["done"], dict):
                raise TypeError("pending and done must be objects")
            return {k: state[k] for k in ("position", "polled_at", "pending", "done")}
        except (ValueError, KeyError, TypeError) as e:
            raise SourceError(
                f"the read position {self.path} is unreadable ({e!r}); move it aside to start "
                "again from now (deliveries not yet handled are then skipped)"
            ) from e

    def _copy(self) -> dict:
        return {**self._state, "pending": dict(self._state["pending"]), "done": dict(self._state["done"])}

    def _commit(self, state: dict) -> None:
        """Writes `state` atomically, then adopts it. A failed write changes nothing."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        with open(tmp, "w") as fh:
            json.dump(state, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)
        self._state = state

    # -- the interface

    def receive(self) -> list[dict]:
        """Reads the log when a read is due and returns the deliveries ready to be handled. With none, it
        waits (never longer than POLL_SECONDS) and returns. A failed read is logged and retried with a
        back-off; it never raises for the API being unreachable."""
        now = self.clock()
        if now >= self._next_read:
            try:
                self._read(now)
                self._read_failures = 0
                self._next_read = now + POLL_SECONDS
            except (SourceError, delivery_probe.ProbeError, gh_app.AppAuthError, OSError) as e:
                self._read_failures += 1
                delay = min(POLL_SECONDS * 2 ** min(self._read_failures - 1, 10), MAX_BACKOFF_SECONDS)
                self._next_read = now + delay
                _log(f"poll: delivery log -- read failed, retrying in {delay:.0f}s: {e}")
        messages = [] if self._read_failures else self._due()
        if not messages and not (self._read_failures == 0 and self._has_due()):
            self.sleep(max(0.0, min(self._next_read - self.clock(), POLL_SECONDS)))
        return messages

    def delete(self, message: dict) -> None:
        self._finish(message["ReceiptHandle"])

    def extend(self, message: dict) -> None:
        with self._lock:
            if message["ReceiptHandle"] in self._state["pending"]:
                self._hidden[message["ReceiptHandle"]] = self.clock() + VISIBILITY_TIMEOUT

    def release(self, message: dict) -> None:
        with self._lock:
            self._hidden.pop(message["ReceiptHandle"], None)

    def delay(self, message: dict, seconds: int) -> None:
        with self._lock:
            if message["ReceiptHandle"] in self._state["pending"]:
                self._hidden[message["ReceiptHandle"]] = self.clock() + seconds

    # -- reading

    def _read(self, now: float) -> None:
        """Pages back to just behind the read position and records every delivery not yet known."""
        with self._lock:
            position, polled_at = self._state["position"], self._state["polled_at"]
        first = polled_at is None
        floor = None if position is None else position - OVERLAP_SECONDS
        rows: list[dict] = []
        cursors: set[str] = set()
        cursor = None
        reached_end = False
        while True:
            page, cursor = _list_page(self.get, delivery_probe.PER_PAGE, cursor)
            rows += page
            times = [t for t in map(_time_of, page) if t is not None]
            if first and floor is None and times:
                floor = max(times) - OVERLAP_SECONDS
            if floor is not None and times and min(times) < floor:
                break
            if not cursor:
                reached_end = True
                break
            if cursor in cursors:
                raise SourceError("paging the delivery log stopped: GitHub repeated a cursor")
            cursors.add(cursor)
        listed = [t for t in map(_time_of, rows) if t is not None]
        if (
            not first
            and now - polled_at > OUTAGE_CHECK_SECONDS
            and reached_end
            and not any(t <= polled_at for t in listed)
        ):
            oldest = f"its oldest delivery is from {_stamp(min(listed))}" if listed else "it is empty"
            _log(
                f"poll: delivery log -- OUTAGE LONGER THAN THE LOG CAN RECOVER: the log was last read at "
                f"{_stamp(polled_at)} and no longer reaches back that far ({oldest}). Deliveries made in "
                "between may be lost. The startup recovery of every poller start re-checks claimed, ready and "
                "waiting items (restart the poller if it has been running throughout); repeat any other lost "
                "event, such as a new issue or a comment, by hand."
            )
        with self._lock:
            state = self._copy()
            pending, done = state["pending"], state["done"]
            for row in sorted(rows, key=lambda r: _time_of(r) or now):
                guid, when = row["guid"], _time_of(row)
                when = now if when is None else when
                if floor is not None and when < floor:
                    continue
                if guid in done:
                    done[guid] = max(done[guid], when)
                elif guid in pending:
                    if when >= pending[guid]["at"]:  # a redelivery: fetch the newer entry, still one delivery
                        pending[guid] = {**pending[guid], "id": row["id"], "at": when}
                elif first or not _wanted(row):
                    done[guid] = when
                else:
                    pending[guid] = {"id": row["id"], "event": row["event"], "at": when}
            if listed:
                state["position"] = max(listed) if position is None else max(position, *listed)
            if state["position"] is not None:
                keep_from = state["position"] - KEEP_GUIDS_SECONDS
                state["done"] = {g: t for g, t in done.items() if t >= keep_from}
            state["polled_at"] = now
            self._commit(state)
        if first:
            _log(
                f"poll: delivery log -- first read: starting from now, {len(rows)} delivery(ies) already "
                "in the log are not replayed"
            )

    def _has_due(self) -> bool:
        now = self.clock()
        with self._lock:
            return any(self._hidden.get(g, 0) <= now for g in self._state["pending"])

    def _due(self) -> list[dict]:
        """Fetches up to BATCH pending deliveries that are not hidden, oldest first."""
        now = self.clock()
        with self._lock:
            due = sorted((e["at"], g, e) for g, e in self._state["pending"].items() if self._hidden.get(g, 0) <= now)
        messages = []
        for _, guid, entry in due[:BATCH]:
            try:
                message = self._fetch(guid, entry)
            except (SourceError, delivery_probe.ProbeError, gh_app.AppAuthError, OSError) as e:
                n = self._failures[guid] = self._failures.get(guid, 0) + 1
                delay = min(POLL_SECONDS * 2 ** min(n - 1, 10), MAX_BACKOFF_SECONDS)
                with self._lock:
                    self._hidden[guid] = now + delay
                _log(f"poll: delivery {guid} -- could not be fetched, retrying in {delay:.0f}s: {e}")
                continue
            if message is not None:
                with self._lock:
                    self._hidden[guid] = now + VISIBILITY_TIMEOUT
                    n = self._deliveries[guid] = self._deliveries.get(guid, 0) + 1
                message["Attributes"] = {"ApproximateReceiveCount": str(n)}
                messages.append(message)
        return messages

    def _fetch(self, guid: str, entry: dict) -> dict | None:
        """The pending delivery as a message; None when it is finished with without being handled."""
        path = f"{delivery_probe.LIST_PATH}/{entry['id']}"
        resp = self.get(path)
        if resp.status == 404:
            _log(
                f"poll: delivery {guid} -- LOST: this {entry['event']} delivery is no longer in the log, so it "
                "cannot be retried; repeat the event by hand if it mattered"
            )
            self._finish(guid)
            return None
        if resp.status != 200:
            raise SourceError(f"GET {path} failed: HTTP {resp.status}")
        request = resp.body.get("request") if isinstance(resp.body, dict) else None
        payload = request.get("payload") if isinstance(request, dict) else None
        if not isinstance(payload, dict):
            _log(f"poll: delivery {guid} -- the log holds no payload for this {entry['event']} delivery, discarding")
            self._finish(guid)
            return None
        forward, reason = should_forward(entry["event"], payload,  # the same filter as the AWS edge
                                         intake_label=config.get().intake_label)
        if not forward:
            _log(f"poll: delivery {guid} -- nothing to do for {reason}")
            self._finish(guid)
            return None
        body = json.dumps(payload)
        signature = "sha256=" + hmac.new(self.secret.encode(), body.encode(), hashlib.sha256).hexdigest()
        attributes = {
            name: {"DataType": "String", "StringValue": value}
            for name, value in (
                ("x-github-event", entry["event"]),
                ("x-github-delivery", guid),
                ("x-hub-signature-256", signature),
            )
        }
        return {"Body": body, "MessageAttributes": attributes, "MessageId": guid, "ReceiptHandle": guid}

    def _finish(self, guid: str) -> None:
        with self._lock:
            state = self._copy()
            entry = state["pending"].pop(guid, None)
            if entry is None:
                return
            state["done"][guid] = entry["at"]
            self._commit(state)
            self._hidden.pop(guid, None)
            self._failures.pop(guid, None)
            self._deliveries.pop(guid, None)


def open_source(queue_url: str | None, secret: str | None):
    """The configured source. `queue_url` and `secret` are only used by SQS."""
    if config.get().event_source == DELIVERY_LOG:
        return DeliveryLogSource()
    import boto3

    return SqsSource(boto3.client("sqs"), queue_url, secret)
