"""`biffo-fleet delivery-probe` against fakes shaped like GitHub's App delivery-log API (synthetic data)."""
import argparse
import email.message
import io
import json
import os
import subprocess
import tempfile
import unittest
import urllib.error
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from consumer import app_spec, cli, delivery_probe, gh_app
from consumer.delivery_probe import LIST_PATH, Response

NOW = datetime(2024, 10, 8, 12, 0, tzinfo=UTC)
PAYLOAD_SECRET = "PAYLOAD-CONTENT-do-not-print"
HEADER_SECRET = "sha256=SIGNATURE-do-not-print"
TOKEN_SECRET = "ghs_TOKEN-do-not-print"
ACTIONS = {"check_suite": "completed", "issue_comment": "created", "issues": "opened",
           "pull_request": "opened", "push": None, "workflow_run": "completed"}
REPO_ID = 1288191261


def entry(n, event, *, hours_ago=None, guid=None, redelivery=False, status_code=202):
    """A row of `GET /app/hook/deliveries`."""
    when = NOW - timedelta(hours=n if hours_ago is None else hours_ago)
    return {"id": 3846909411098378000 + n, "guid": guid or f"a51a62a9-0000-1111-209a-{n:012d}",
            "delivered_at": when.strftime("%Y-%m-%dT%H:%M:%S.564Z"), "redelivery": redelivery, "duration": 0.27,
            "status": "OK", "status_code": status_code, "event": event, "action": ACTIONS.get(event),
            "installation_id": 555, "repository_id": REPO_ID, "throttled_at": None}


def detail(row):
    """The body of `GET /app/hook/deliveries/{id}`."""
    payload = {"repository": {"id": REPO_ID, "full_name": "example-org/example-repo"},
               "issue": {"title": PAYLOAD_SECRET, "body": PAYLOAD_SECRET}}
    if row["action"]:
        payload["action"] = row["action"]
    return {**row, "url": f"https://hook.example/{PAYLOAD_SECRET}",
            "request": {"headers": {"Content-Type": "application/json", "X-GitHub-Event": row["event"],
                                    "X-GitHub-Delivery": row["guid"], "X-Hub-Signature-256": HEADER_SECRET,
                                    "Authorization": f"Bearer {TOKEN_SECRET}"},
                        "payload": payload},
            "response": {"headers": {"X-Secret": TOKEN_SECRET}, "payload": PAYLOAD_SECRET}}


def one_of_each():
    return [entry(n, event) for n, event in enumerate(app_spec.EVENTS, 1)]


class FakeLog:
    """Serves `pages` (lists of rows) with GitHub's cursor `Link` header and rate-limit headers."""

    def __init__(self, pages, fail=None, edit=None):
        self.pages, self.fail, self.edit = pages, fail or {}, edit
        self.rows = {r["id"]: r for page in pages for r in page}
        self.paths = []
        self.remaining = 5000

    def __call__(self, path):
        self.paths.append(path)
        self.remaining -= 1
        headers = {"x-ratelimit-limit": "5000", "x-ratelimit-remaining": str(self.remaining),
                   "x-ratelimit-reset": str(int(NOW.timestamp()) + 600)}
        url = urllib.parse.urlsplit(path)
        query = urllib.parse.parse_qs(url.query)
        if url.path == LIST_PATH:
            index = int(query.get("cursor", ["v1_0"])[0].removeprefix("v1_"))
            if ("page", index) in self.fail:
                return Response(self.fail[("page", index)], headers)
            if index + 1 < len(self.pages):
                headers["link"] = f'<{gh_app.API}{LIST_PATH}?per_page=100&cursor=v1_{index + 1}>; rel="next"'
            return Response(200, headers, self.pages[index])
        row = self.rows[int(url.path.removeprefix(LIST_PATH + "/"))]
        if ("one", row["id"]) in self.fail:
            return Response(self.fail[("one", row["id"])], headers)
        full = detail(row)
        if self.edit:
            self.edit(full)
        return Response(200, headers, full)


def run(fake, max_pages=100, samples=3):
    report = delivery_probe.probe(fake, max_pages=max_pages, samples_per_event=samples)
    return report, delivery_probe.render(report, NOW)


class ProbeTest(unittest.TestCase):
    def test_complete_log_could_replace_the_ingress(self):
        report, out = run(FakeLog([one_of_each()]))
        self.assertEqual(report.errors, [])
        self.assertIn("Could the delivery log replace the SQS ingress? YES", out)
        for event in app_spec.EVENTS:
            self.assertIn(f"{event}: 1", out)
        for label in ("full request payload", "X-GitHub-Event header", "X-GitHub-Delivery (GUID) header",
                      "X-Hub-Signature-256 header"):
            self.assertIn(f"{label}: 6/6", out)
        self.assertIn("goes back: 6.0 hours before now", out)
        self.assertIn("oldest: 2024-10-08T06:00:00Z", out)
        self.assertIn("remaining: 4993 of 5000", out)
        self.assertIn("resets: 2024-10-08T12:10:00Z", out)

    def test_paging_follows_the_cursor_to_the_end(self):
        pages = [[entry(1, "issues"), entry(2, "push")], [entry(3, "push"), entry(4, "issues")],
                 [entry(70, "check_suite")]]
        fake = FakeLog(pages)
        _report, out = run(fake)
        listed = [p for p in fake.paths if p.startswith(LIST_PATH + "?")]
        self.assertEqual(listed, [f"{LIST_PATH}?per_page=100", f"{LIST_PATH}?per_page=100&cursor=v1_1",
                                  f"{LIST_PATH}?per_page=100&cursor=v1_2"])
        self.assertIn("deliveries listed: 5", out)
        self.assertIn("pages read: 3", out)
        self.assertIn("smallest 1, largest 2", out)
        self.assertIn("reached the end of the log: yes", out)
        self.assertIn("newest first across pages: yes", out)
        self.assertIn("delivery ids repeated across pages: 0", out)
        self.assertIn("goes back: 70.0 hours", out)
        self.assertIn("workflow_run: NOT SEEN", out)
        self.assertIn("INCONCLUSIVE -- no delivery seen for issue_comment, pull_request, workflow_run", out)

    def test_page_cap_makes_the_age_a_lower_bound(self):
        fake = FakeLog([[entry(1, "issues")], [entry(9, "issues")]])
        _report, out = run(fake, max_pages=1)
        self.assertIn("reached the end of the log: no", out)
        self.assertIn("goes back at least (paging stopped before the end): 1.0 hours", out)

    def test_repeated_rows_are_counted_once(self):
        row = entry(1, "issues")
        report, out = run(FakeLog([[row], [row, entry(2, "push")]]))
        self.assertEqual(len(report.entries), 2)
        self.assertIn("delivery ids repeated across pages: 1", out)

    def test_redelivery(self):
        original = entry(5, "issues", status_code=504)
        again = entry(1, "issues", guid=original["guid"], redelivery=True)
        orphan = entry(2, "push", redelivery=True)
        _report, out = run(FakeLog([[again, orphan, original]]))
        self.assertIn("entries flagged redelivery=true: 2", out)
        self.assertIn("sharing their GUID with a listed original (under a different delivery id): 1", out)
        self.assertIn("no original in the listed window: 1", out)
        self.assertIn("GUID header matches the listed GUID: 2/2", out)
        self.assertIn("202 x2, 504 x1", out)

    def test_samples_are_bounded_but_include_redeliveries_and_the_oldest(self):
        rows = [entry(n, "push") for n in range(1, 20)] + [entry(20, "push", redelivery=True), entry(30, "push")]
        fake = FakeLog([rows])
        report, _out = run(fake, samples=2)
        fetched = [int(p.rsplit("/", 1)[1]) for p in fake.paths if "?" not in p]
        self.assertEqual(fetched, [rows[0]["id"], rows[1]["id"], rows[-2]["id"], rows[-1]["id"]])
        self.assertEqual(len(report.samples), 4)

    def test_empty_log(self):
        fake = FakeLog([[]])
        report, out = run(fake)
        self.assertEqual((report.entries, report.samples, report.errors), ([], [], []))
        self.assertEqual(len(fake.paths), 1)
        self.assertIn("no dated deliveries", out)
        self.assertIn("issues: NOT SEEN", out)
        self.assertIn("none in the listed window", out)
        self.assertIn("INCONCLUSIVE -- the log is empty", out)

    def test_missing_payload_and_headers_mean_no(self):
        def strip(full):
            full["request"]["payload"] = None
            del full["request"]["headers"]["X-GitHub-Delivery"]

        _report, out = run(FakeLog([one_of_each()], edit=strip))
        self.assertIn("full request payload: 0/6 (missing or not matching on:", out)
        self.assertIn("NO -- some fetched deliveries lack the full payload, the GUID header", out)

    def test_payload_for_another_repository_is_not_the_full_payload(self):
        def cut(full):
            full["request"]["payload"].pop("repository")

        _report, out = run(FakeLog([one_of_each()], edit=cut))
        self.assertIn("full request payload: 0/6", out)

    def test_missing_signature_is_reported_but_does_not_decide(self):
        def unsigned(full):
            del full["request"]["headers"]["X-Hub-Signature-256"]

        _report, out = run(FakeLog([one_of_each()], edit=unsigned))
        self.assertIn("X-Hub-Signature-256 header: 0/6", out)
        self.assertIn("ingress? YES", out)

    def test_api_error_on_the_first_page(self):
        report, out = run(FakeLog([one_of_each()], fail={("page", 0): 401}))
        self.assertEqual(report.errors, ["page 1: GET /app/hook/deliveries failed: HTTP 401"])
        self.assertIn("HTTP 401", out)
        self.assertIn("INCONCLUSIVE -- some requests failed", out)
        self.assertNotIn("NOT SEEN", out)
        self.assertIn("remaining: 4999 of 5000", out)

    def test_api_error_on_a_later_page_and_on_a_single_delivery(self):
        rows = one_of_each()
        fake = FakeLog([rows, [entry(40, "push")]], fail={("page", 1): 502, ("one", rows[0]["id"]): 404})
        report, out = run(fake)
        self.assertEqual(len(report.samples), 5)
        self.assertIn("page 2: GET /app/hook/deliveries failed: HTTP 502", out)
        self.assertIn("fetching one check_suite delivery:", out)
        self.assertIn("HTTP 404", out)
        self.assertIn("reached the end of the log: no", out)
        self.assertIn("INCONCLUSIVE -- some requests failed", out)

    def test_unexpected_list_body_is_an_error(self):
        report, _out = run(lambda path: Response(200, {}, {"message": PAYLOAD_SECRET}))
        self.assertEqual(len(report.errors), 1)
        self.assertNotIn(PAYLOAD_SECRET, delivery_probe.render(report, NOW))

    def test_next_link_cannot_redirect_the_token(self):
        paths = []

        def get(path):
            paths.append(path)
            link = '<https://evil.example/steal?cursor=abc>; rel="next"' if len(paths) == 1 else ""
            return Response(200, {"link": link}, [])

        delivery_probe.probe(get)
        self.assertEqual(paths, [f"{LIST_PATH}?per_page=100", f"{LIST_PATH}?per_page=100&cursor=abc"])


class RealTransportTest(unittest.TestCase):
    """The real HTTP path with a real key; only urllib's network call is faked."""

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.key = Path(tmp.name) / "app.pem"
        subprocess.run(["openssl", "genrsa", "-out", str(cls.key), "2048"], check=True, capture_output=True)
        os.chmod(cls.key, 0o600)

    def probe_cli(self, answer):
        requests, tokens = [], []

        def urlopen(req, timeout=None):
            requests.append(req)
            tokens.append(req.get_header("Authorization").removeprefix("Bearer "))
            return answer(req)

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(gh_app, "APP_ID", "42"), mock.patch.object(gh_app, "KEY_PATH", self.key), \
                mock.patch("urllib.request.urlopen", urlopen), redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(["delivery-probe"])
        return rc, out.getvalue() + err.getvalue(), requests, tokens

    def assert_nothing_secret(self, text, tokens):
        key_lines = [line for line in self.key.read_text().splitlines() if not line.startswith("-----")]
        self.assertTrue(tokens and key_lines)
        for secret in [PAYLOAD_SECRET, HEADER_SECRET, TOKEN_SECRET, "SIGNATURE", "PRIVATE KEY",
                       "example-org/example-repo", *key_lines, *tokens]:
            self.assertNotIn(secret, text)
        for token in tokens:
            for part in token.split("."):
                self.assertNotIn(part, text)
        for row in one_of_each():
            self.assertNotIn(row["guid"], text)

    def test_output_has_no_payload_key_or_token_and_only_gets_are_sent(self):
        rows = one_of_each() + [entry(9, "issues", redelivery=True)]
        fake = FakeLog([rows[:3], rows[3:]])

        def answer(req):
            got = fake(req.full_url.removeprefix(gh_app.API))
            resp = mock.MagicMock()
            resp.__enter__.return_value = resp
            resp.status = got.status
            resp.headers = {k.title(): v for k, v in got.headers.items()}
            resp.read.return_value = json.dumps(got.body).encode()
            return resp

        rc, text, requests, tokens = self.probe_cli(answer)
        self.assertEqual(rc, 0, text)
        self.assertIn("full request payload: 7/7", text)
        self.assertIn("pages read: 2", text)
        self.assert_nothing_secret(text, tokens)
        self.assertEqual({r.get_method() for r in requests}, {"GET"})
        for r in requests:
            self.assertTrue(r.full_url.startswith(f"{gh_app.API}{LIST_PATH}"), r.full_url)
            self.assertNotIn("attempts", r.full_url)

    def test_http_error_body_is_not_printed(self):
        def answer(req):
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", email.message.Message(),
                                         io.BytesIO(f"{PAYLOAD_SECRET} {TOKEN_SECRET}".encode()))

        rc, text, _requests, tokens = self.probe_cli(answer)
        self.assertEqual(rc, 1)
        self.assertIn("HTTP 403", text)
        self.assert_nothing_secret(text, tokens)

    def test_network_and_parse_failures_are_reported_by_type_only(self):
        def answer(req):
            raise urllib.error.URLError(TOKEN_SECRET)

        rc, text, _requests, tokens = self.probe_cli(answer)
        self.assertEqual(rc, 1)
        self.assertIn("failed: URLError", text)
        self.assert_nothing_secret(text, tokens)

    def test_missing_key_exits_1(self):
        err = io.StringIO()
        with mock.patch.object(gh_app, "KEY_PATH", self.key.parent / "nope.pem"), redirect_stderr(err):
            rc = delivery_probe.main(argparse.Namespace(max_pages=1, samples=1))
        self.assertEqual(rc, 1)
        self.assertIn("cannot sign the App JWT", err.getvalue())


if __name__ == "__main__":
    unittest.main()
