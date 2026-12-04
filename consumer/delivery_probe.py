"""`biffo-fleet delivery-probe`: could the App's webhook delivery log replace the SQS ingress?

Read-only. It lists `GET /app/hook/deliveries` with the App JWT, fetches a sample of single
deliveries, and reports what it saw. It only ever sends GET requests, so it can never ask for a
redelivery.

Nothing GitHub returns is printed as it came: the report holds counts, numbers, yes/no answers,
re-formatted timestamps and event names. No payload content, header value, token or key is printed,
and a failed request is reported by its HTTP status only (never the response body).
"""
from __future__ import annotations

import http.client
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from itertools import pairwise

from consumer import app_spec, gh_app

LIST_PATH = "/app/hook/deliveries"
PER_PAGE = 100
DEFAULT_MAX_PAGES = 100
DEFAULT_SAMPLES = 3
# The headers the poller needs from a delivery, and whether the log can replace the ingress without it.
EVENT_HEADER, GUID_HEADER, SIGNATURE_HEADER = "x-github-event", "x-github-delivery", "x-hub-signature-256"
_EVENT_NAME = re.compile(r"^[a-z][a-z0-9_]{0,49}$")
_NEXT_LINK = re.compile(r'<([^>]*)>\s*;\s*rel="next"')


class ProbeError(RuntimeError):
    """A request failed. The message never contains a response body or a credential."""


@dataclass
class Response:
    status: int
    headers: dict  # lower-cased names
    body: object = None  # parsed JSON of a 200 answer


def http_get(path: str) -> Response:
    """One authenticated GET with a fresh App JWT. There is deliberately no way to pass a method."""
    token = gh_app.mint_jwt()
    req = urllib.request.Request(f"{gh_app.API}{path}", method="GET")
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    req.add_header("User-Agent", "biffo-fleet")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            headers = {k.lower(): v for k, v in resp.headers.items()}
            return Response(resp.status, headers, json.loads(resp.read().decode()))
    except urllib.error.HTTPError as e:
        return Response(e.code, {k.lower(): v for k, v in (e.headers or {}).items()})
    except (OSError, ValueError, http.client.HTTPException) as e:
        raise ProbeError(f"GET {path.split('?')[0]} failed: {type(e).__name__}") from None


@dataclass
class Sample:
    event: str
    redelivery: bool
    payload: bool
    event_header: bool
    guid_header: bool
    signature_header: bool


@dataclass
class Report:
    entries: list = field(default_factory=list)  # list rows, de-duplicated by delivery id
    page_sizes: list = field(default_factory=list)
    repeated_ids: int = 0
    reached_end: bool = False
    samples: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    rate: dict = field(default_factory=dict)
    requests: int = 0


def _event_of(row: dict) -> str:
    name = row.get("event")
    return name if isinstance(name, str) and _EVENT_NAME.match(name) else "(unrecognised)"


def _time_of(row: dict) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(row.get("delivered_at")))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _next_cursor(link: str) -> str | None:
    """The cursor of the `rel="next"` link. Only the cursor is used: the JWT is never sent to a URL
    taken from a response."""
    m = _NEXT_LINK.search(link or "")
    if not m:
        return None
    values = urllib.parse.parse_qs(urllib.parse.urlsplit(m.group(1)).query).get("cursor")
    return values[0] if values else None


def _get(report: Report, get: Callable[[str], Response], path: str) -> Response:
    """GET `path`, noting the rate-limit headers of any answer; anything but a 200 raises."""
    report.requests += 1
    resp = get(path)
    for key in ("limit", "remaining", "reset"):
        value = str(resp.headers.get(f"x-ratelimit-{key}", ""))
        if value.isdigit():
            report.rate[key] = int(value)
    if resp.status != 200:
        raise ProbeError(f"GET {path.split('?')[0]} failed: HTTP {resp.status}")
    return resp


def list_deliveries(report: Report, get: Callable[[str], Response], max_pages: int) -> None:
    seen: set = set()
    cursors: set = set()
    cursor = None
    while len(report.page_sizes) < max_pages:
        query = {"per_page": PER_PAGE}
        if cursor:
            query["cursor"] = cursor
        try:
            resp = _get(report, get, f"{LIST_PATH}?{urllib.parse.urlencode(query)}")
            rows = resp.body
            if not isinstance(rows, list) or not all(isinstance(r, dict) and isinstance(r.get("id"), int)
                                                     for r in rows):
                raise ProbeError(f"GET {LIST_PATH} returned something other than a list of deliveries")
        except ProbeError as e:
            report.errors.append(f"page {len(report.page_sizes) + 1}: {e}")
            return
        report.page_sizes.append(len(rows))
        for row in rows:
            if row["id"] in seen:
                report.repeated_ids += 1
                continue
            seen.add(row["id"])
            report.entries.append(row)
        cursor = _next_cursor(resp.headers.get("link", ""))
        if not cursor:
            report.reached_end = True
            return
        if cursor in cursors:
            report.errors.append("paging stopped: GitHub repeated a cursor")
            return
        cursors.add(cursor)


def choose_samples(entries: list, per_event: int) -> list:
    """The newest `per_event` deliveries of each event, as many redeliveries, and the oldest delivery
    (to see whether old entries still have their payload). Entries are newest first."""
    chosen: dict = {}
    taken: Counter = Counter()
    redeliveries = 0
    for row in entries:
        event = _event_of(row)
        if taken[event] < per_event:
            taken[event] += 1
            chosen[row["id"]] = row
        if row.get("redelivery") is True and redeliveries < per_event:
            redeliveries += 1
            chosen[row["id"]] = row
    if entries and per_event > 0:
        dated = [r for r in entries if _time_of(r)]
        oldest = min(dated, key=_time_of) if dated else entries[-1]
        chosen[oldest["id"]] = oldest
    return list(chosen.values())


def inspect_delivery(row: dict, full: object) -> Sample:
    """Reduce one fetched delivery to yes/no answers. The payload and header values go no further."""
    request = full.get("request") if isinstance(full, dict) else None
    request = request if isinstance(request, dict) else {}
    payload = request.get("payload")
    raw = request.get("headers")
    headers = {str(k).lower(): v for k, v in raw.items()} if isinstance(raw, dict) else {}
    complete = isinstance(payload, dict) and bool(payload)
    if complete and row.get("action") is not None:
        complete = payload.get("action") == row["action"]
    if complete and row.get("repository_id") is not None:
        repo = payload.get("repository")
        complete = isinstance(repo, dict) and repo.get("id") == row["repository_id"]
    return Sample(
        event=_event_of(row),
        redelivery=row.get("redelivery") is True,
        payload=complete,
        event_header=bool(headers.get(EVENT_HEADER)) and headers[EVENT_HEADER] == row.get("event"),
        guid_header=bool(headers.get(GUID_HEADER)) and headers[GUID_HEADER] == row.get("guid"),
        signature_header=bool(headers.get(SIGNATURE_HEADER)),
    )


def probe(get: Callable[[str], Response] = http_get, max_pages: int = DEFAULT_MAX_PAGES,
          samples_per_event: int = DEFAULT_SAMPLES) -> Report:
    report = Report()
    list_deliveries(report, get, max_pages)
    for row in choose_samples(report.entries, samples_per_event):
        try:
            full = _get(report, get, f"{LIST_PATH}/{row['id']}").body
        except ProbeError as e:
            report.errors.append(f"fetching one {_event_of(row)} delivery: {e}")
            continue
        report.samples.append(inspect_delivery(row, full))
    return report


def missing_events(report: Report) -> list[str]:
    seen = {_event_of(r) for r in report.entries}
    return [e for e in app_spec.EVENTS if e not in seen]


def verdict(report: Report) -> str:
    """The signature header is reported but not required: the log returns the payload as parsed JSON, so
    a delivery read from it is trusted because it was fetched with the App's own credentials."""
    lacking = [name for name, attr in (("the full payload", "payload"), ("the event header", "event_header"),
                                       ("the GUID header", "guid_header"))
               if not all(getattr(s, attr) for s in report.samples)]
    if lacking:
        return "NO -- some fetched deliveries lack " + ", ".join(lacking)
    if report.errors:
        return "INCONCLUSIVE -- some requests failed (see errors); run the probe again"
    if not report.entries:
        return "INCONCLUSIVE -- the log is empty; create test events and run the probe again"
    if not report.samples:
        return "INCONCLUSIVE -- no single delivery was fetched"
    missing = missing_events(report)
    if missing:
        return (f"INCONCLUSIVE -- no delivery seen for {', '.join(missing)}; "
                "create those events and run the probe again")
    return "YES -- every declared event appears, and every fetched delivery has the full payload, event and GUID"


def _stamp(when: datetime) -> str:
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _history_lines(report: Report, now: datetime) -> list[str]:
    times = [t for t in map(_time_of, report.entries) if t]
    if not times:
        return ["  no dated deliveries"]
    newest, oldest = max(times), min(times)
    age = (now - oldest).total_seconds() / 3600
    bound = "" if report.reached_end else " at least (paging stopped before the end)"
    codes = Counter(r["status_code"] if isinstance(r.get("status_code"), int) else "none" for r in report.entries)
    return [f"  deliveries listed: {len(report.entries)}",
            f"  newest: {_stamp(newest)}",
            f"  oldest: {_stamp(oldest)}",
            f"  goes back{bound}: {age:.1f} hours before now",
            "  response status codes from the webhook URL: "
            + ", ".join(f"{code} x{n}" for code, n in sorted(codes.items(), key=lambda kv: str(kv[0])))]


def _event_lines(report: Report) -> list[str]:
    counts = Counter(map(_event_of, report.entries))
    lines = [f"  {e}: {counts[e] if counts[e] else 'NOT SEEN'}" for e in app_spec.EVENTS]
    others = sorted(set(counts) - set(app_spec.EVENTS))
    if others:
        lines.append("  other events: " + ", ".join(f"{e}: {counts[e]}" for e in others))
    return lines


def _sample_lines(report: Report) -> list[str]:
    total = len(report.samples)
    if not total:
        return ["  none fetched"]
    lines = [f"  fetched: {total}"]
    for label, attr in (("full request payload", "payload"), ("X-GitHub-Event header", "event_header"),
                        ("X-GitHub-Delivery (GUID) header", "guid_header"),
                        ("X-Hub-Signature-256 header", "signature_header")):
        good = [s for s in report.samples if getattr(s, attr)]
        line = f"  {label}: {len(good)}/{total}"
        bad = sorted({s.event for s in report.samples if not getattr(s, attr)})
        if bad:
            line += f" (missing or not matching on: {', '.join(bad)})"
        lines.append(line)
    lines.append("  the payload is returned as parsed JSON, not as the signed bytes")
    return lines


def _redelivery_lines(report: Report) -> list[str]:
    again = [r for r in report.entries if r.get("redelivery") is True]
    if not again:
        return ["  none in the listed window, so their representation was not observed"]
    originals = {r.get("guid") for r in report.entries if r.get("redelivery") is not True}
    paired = sum(1 for r in again if r.get("guid") in originals)
    fetched = [s for s in report.samples if s.redelivery]
    return [f"  entries flagged redelivery=true: {len(again)}",
            f"  of those, sharing their GUID with a listed original (under a different delivery id): {paired}",
            f"  of those, with no original in the listed window: {len(again) - paired}",
            ("  fetched redeliveries whose GUID header matches the listed GUID: "
             f"{sum(s.guid_header for s in fetched)}/{len(fetched)}")]


def _paging_lines(report: Report) -> list[str]:
    times = [t for t in map(_time_of, report.entries) if t]
    ordered = all(a >= b for a, b in pairwise(times))
    sizes = report.page_sizes
    if not sizes:
        return ["  no page was read"]
    return [f"  pages read: {len(sizes)} (per_page={PER_PAGE}, cursor taken from the Link rel=\"next\" header)",
            f"  entries per page: smallest {min(sizes)}, largest {max(sizes)}",
            f"  reached the end of the log: {'yes' if report.reached_end else 'no'}",
            f"  newest first across pages: {'yes' if ordered else 'no'}",
            f"  delivery ids repeated across pages: {report.repeated_ids}"]


def _rate_lines(report: Report) -> list[str]:
    lines = [f"  requests made by this run: {report.requests}"]
    if "remaining" not in report.rate:
        return lines + ["  GitHub reported no rate-limit headers"]
    limit = report.rate.get("limit", "unknown")
    lines.append(f"  remaining: {report.rate['remaining']} of {limit}")
    if "reset" in report.rate:
        try:
            lines.append(f"  resets: {_stamp(datetime.fromtimestamp(report.rate['reset'], UTC))}")
        except (ValueError, OverflowError, OSError):
            pass
    return lines


def render(report: Report, now: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    sections = [("How far back the log goes", _history_lines(report, now)),
                ("Events declared in consumer/app_spec.py", _event_lines(report)),
                ("Single deliveries", _sample_lines(report)),
                ("Redeliveries", _redelivery_lines(report)),
                ("Paging", _paging_lines(report))]
    if not report.page_sizes:  # nothing was listed: say nothing about a log that was never read
        sections = []
    sections.append(("API rate limit", _rate_lines(report)))
    if report.errors:
        sections.append(("Errors", [f"  {e}" for e in report.errors]))
    out = ["GitHub App delivery-log probe (read-only; no redelivery is requested)"]
    for title, lines in sections:
        out += ["", f"{title}:", *lines]
    out += ["", f"Could the delivery log replace the SQS ingress? {verdict(report)}"]
    return "\n".join(out)


def main(args, get: Callable[[str], Response] = http_get) -> int:
    """Exit 0 when every request succeeded (whatever the answer), 1 otherwise."""
    try:
        report = probe(get, max_pages=args.max_pages, samples_per_event=args.samples)
    except gh_app.AppAuthError as e:
        print(f"delivery-probe: cannot sign the App JWT: {e}", file=sys.stderr)
        return 1
    print(render(report))
    return 1 if report.errors else 0
