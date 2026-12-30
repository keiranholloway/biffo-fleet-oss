"""An item's comments and issue are read in full once per change, not once per step: every later read of the same
resource is sent with the ETag of the last answer, and GitHub answers 304 (no rate limit) while it is unchanged
(reads.conditional_get()). Measured 2026-12-06: one item was read 41 times in 2 minutes over 8 logged steps, and the
App ran out of its 5,000 core calls an hour.

The GitHub side is a fake `gh` with GitHub's ETag rules: an answer's ETag is a hash of its body, and a GET sent
with a matching If-None-Match is a 304 (gh exits 1, prints the headers, and says `gh: HTTP 304`)."""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import threading
import unittest
from unittest.mock import patch

from consumer import gh_app, owner_comments, precondition, reads, waiting
from consumer.transition import Item

REPO = "o/r"
ITEM = Item(REPO, 5)
BOT = {"login": gh_app.BOT_LOGIN, "type": "Bot", "id": 1}
OWNER = {"login": "someone", "type": "User", "id": 2}


class FakeGitHub:
    """Issues and their comments, behind the argv of `gh api`. Counts the answers GitHub would charge for."""

    def __init__(self):
        self.lock = threading.Lock()
        self.comments: dict[int, list[dict]] = {}
        self.labels: dict[int, list[str]] = {}
        self.charged: list[str] = []  # the path of each 200 (a 304 is free)
        self.free: list[str] = []
        self.sent_etag: list[bool] = []

    def add(self, number, body, user=BOT):
        with self.lock:
            rows = self.comments.setdefault(number, [])
            rows.append({"id": number * 1000 + len(rows) + 1, "body": body, "user": dict(user),
                         "author_association": "OWNER" if user is OWNER else "NONE",
                         "created_at": f"2026-12-06T00:00:{len(rows):02d}Z"})

    def _answer(self, args, path, data):
        body = json.dumps(data, separators=(",", ":"))
        etag = 'W/"' + hashlib.sha256(body.encode()).hexdigest() + '"'
        match = next((a.split(":", 1)[1].strip() for a in args if a.lower().startswith("if-none-match:")), None)
        self.sent_etag.append(match is not None)
        if "--jq" in args:  # a projection: one object a line, as `.[]` gives
            self.charged.append(path)
            return subprocess.CompletedProcess(args, 0, "\n".join(json.dumps(r) for r in data) + "\n", "")
        head = f"HTTP/2.0 {{}}\nContent-Type: application/json\nEtag: {etag}\nX-Ratelimit-Resource: core\n\n"
        if "--include" not in args:
            self.charged.append(path)
            return subprocess.CompletedProcess(args, 0, body, "")
        if match == etag:
            self.free.append(path)
            return subprocess.CompletedProcess(args, 1, head.format("304 Not Modified"), "gh: HTTP 304\n")
        self.charged.append(path)
        return subprocess.CompletedProcess(args, 0, head.format("200 OK") + body, "")

    def run(self, args, env=None):
        args = [str(a) for a in args]
        with self.lock:
            assert args[:2] == ["gh", "api"], args
            fields = [a for a in args if a.startswith("body=")]
            path = next(a for a in args[2:] if a.startswith("repos/"))
            m = re.match(r"repos/[^/]+/[^/]+/issues/(\d+)(/comments)?(?:\?.*)?$", path)
            if fields and "PATCH" in args:  # a record rewritten
                cid = int(path.rsplit("/", 1)[1])
                rows = self.comments[cid // 1000]
                next(c for c in rows if c["id"] == cid)["body"] = fields[0][5:]
                return subprocess.CompletedProcess(args, 0, "{}", "")
        if fields:  # a comment posted
            self.add(int(m.group(1)), fields[0][5:])
            return subprocess.CompletedProcess(args, 0, "{}", "")
        with self.lock:
            number = int(m.group(1))
            if m.group(2):
                return self._answer(args, path, [dict(c) for c in self.comments.get(number, [])])
            return self._answer(args, path, {"number": number, "state": "open",
                                             "labels": [{"name": n} for n in self.labels.get(number, [])]})


class Base(unittest.TestCase):
    def setUp(self):
        store = getattr(reads, "_etags", {})  # (absent before conditional reads: the counts below then fail)
        store.clear()
        self.addCleanup(store.clear)
        self.gh = FakeGitHub()
        for target, kw in (("consumer.owner_comments._run", {}), ("consumer.waiting._run", {}),
                           ("consumer.owner_comments.env_for", {"return_value": {}}),
                           ("consumer.waiting.env_for", {"return_value": {}})):
            p = patch(target, **(kw or {"side_effect": self.gh.run}))
            p.start()
            self.addCleanup(p.stop)

    def comment_reads(self, charged=True):
        return [p for p in (self.gh.charged if charged else self.gh.free) if p.endswith("/comments?per_page=100")
                or p.endswith("/comments")]

    def steps(self):
        """The reads of one decision about ITEM: triage's owner input, the record, the stall check, the failure
        rebuilt from the comments, the answers, and the issue itself."""
        return [
            owner_comments.fetch_raw_comments(REPO, 5),
            owner_comments.fetch_owner_comments(REPO, 5),
            waiting.find_record(ITEM),
            waiting._stall_is_current(ITEM),
            precondition._failure_from_comments(ITEM),
            owner_comments.item_answers(REPO, 5),
            waiting.find_record(ITEM),
            waiting.read_target((REPO, 5)),
            waiting.read_target((REPO, 5)),
        ]


class OneReadPerChangeTest(Base):
    def test_the_steps_of_one_decision_read_the_items_comments_once(self):
        self.gh.add(5, waiting.format_record([(REPO, 1)], "waiting on #1"))
        self.gh.add(5, "please do it this way", user=OWNER)
        first = self.steps()
        again = self.steps()
        self.assertEqual(len(self.comment_reads()), 1, self.gh.charged)
        self.assertEqual(self.gh.charged.count(f"repos/{REPO}/issues/5"), 1)
        self.assertEqual(len(self.gh.charged), 2)
        self.assertEqual(first, again)  # a 304 gives back the very answer the full read gave
        self.assertEqual(first[2][1]["reason"], "waiting on #1")
        self.assertEqual([c["body"] for c in first[1]], ["please do it this way"])

    def test_a_fleet_write_to_the_item_makes_the_next_read_fresh(self):
        self.gh.add(5, waiting.format_record([(REPO, 1)], "waiting on #1"))
        comment_id, rec = waiting.find_record(ITEM)
        self.assertEqual(rec["reason"], "waiting on #1")
        self.assertTrue(waiting._write_record(ITEM, comment_id, [(REPO, 2)], "waiting on #2"))  # read back next
        self.assertEqual(waiting.find_record(ITEM)[1]["reason"], "waiting on #2")
        self.assertTrue(waiting._write_record(ITEM, None, [(REPO, 3)], "a second record comment"))
        self.assertEqual(waiting.find_record(ITEM)[1]["reason"], "a second record comment")
        self.assertEqual(waiting.find_record(ITEM)[1]["reason"], "a second record comment")
        self.assertEqual(len(self.comment_reads()), 3)  # one per version of the comments, none for the last read
        self.assertEqual(len(self.comment_reads(charged=False)), 1)

    def test_a_change_someone_else_made_makes_the_next_read_fresh(self):
        """What a webhook delivery reports (an owner's comment, a label someone set) is what the next read sees."""
        self.assertEqual(owner_comments.fetch_owner_comments(REPO, 5), [])
        self.assertEqual(waiting.read_target((REPO, 5))["labels"], [])
        self.gh.add(5, "a correction", user=OWNER)
        self.gh.labels[5] = ["needs-human"]
        self.assertEqual([c["body"] for c in owner_comments.fetch_owner_comments(REPO, 5)], ["a correction"])
        self.assertEqual(waiting.read_target((REPO, 5))["labels"], ["needs-human"])
        self.assertEqual(len(owner_comments.fetch_owner_comments(REPO, 5)), 1)
        self.assertEqual(waiting.read_target((REPO, 5))["labels"], ["needs-human"])
        self.assertEqual(len(self.gh.charged), 4)  # two versions of each; the last two reads are 304s
        self.assertEqual(len(self.gh.free), 2)

    def test_a_full_page_is_never_answered_from_the_store(self):
        """An unchanged full first page says nothing of a second page: a comment added after it would be hidden."""
        for n in range(100):
            self.gh.add(5, f"comment {n}")
        self.assertEqual(len(owner_comments.fetch_raw_comments(REPO, 5)), 100)
        self.gh.add(5, "comment 100")  # GitHub would put this on page 2; the fake's single page holds it too
        self.assertEqual(len(owner_comments.fetch_raw_comments(REPO, 5)), 101)
        self.assertEqual(self.gh.sent_etag, [False, False])

    def test_writes_and_other_calls_are_run_as_they_are(self):
        calls = []

        def run(args, env=None):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, "{}", "")

        for args in (["gh", "api", "repos/o/r/issues/5/comments", "-f", "body=x"],
                     ["gh", "api", "-X", "PATCH", "repos/o/r/issues/comments/1", "-f", "body=x"],
                     ["gh", "api", "repos/o/r/issues/5", "--jq", ".labels"],
                     ["gh", "issue", "view", "5", "--json", "labels"]):
            reads.conditional_get(run, args)
            reads.conditional_get(run, args)
        self.assertEqual(calls, [a for a in calls if "--include" not in a and not any("None-Match" in x for x in a)])
        self.assertEqual(reads._etags, {})


class ThreadSafetyTest(Base):
    def test_concurrent_reads_and_writes_never_answer_a_stale_or_mixed_list(self):
        """Readers on many threads, while comments are added: every answer is the whole list as it was at some
        moment (1..k in order), the store stays within its bound, and once the writes stop every item is read in
        full at most once more and then answered 304."""
        items = range(1, 9)
        for n in items:
            self.gh.add(n, "0")
        errors: list[str] = []
        stop = threading.Event()

        def reader():
            while not stop.is_set():
                for n in items:
                    rows = owner_comments.fetch_raw_comments(REPO, n)
                    bodies = [c["body"] for c in rows or []]
                    if rows is None or bodies != [str(i) for i in range(len(bodies))]:
                        errors.append(f"#{n}: {bodies}")

        def writer():
            for i in range(1, 30):
                for n in items:
                    self.gh.add(n, str(i))

        with patch.object(reads, "ETAG_LIMIT", 5):
            threads = [threading.Thread(target=reader) for _ in range(8)]
            for t in threads:
                t.start()
            writer()
            stop.set()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            self.assertLessEqual(len(reads._etags), 5)
        for n in items:  # in full at most once more...
            self.assertEqual(len(owner_comments.fetch_raw_comments(REPO, n)), 30)
        free = len(self.gh.free)
        for n in items:  # ...then a 304
            self.assertEqual(len(owner_comments.fetch_raw_comments(REPO, n)), 30)
        self.assertEqual(len(self.gh.free) - free, len(items))

    def test_the_stored_answer_is_the_one_its_etag_names(self):
        """The ETag and the body stored together always come from one answer."""
        for n in range(1, 4):
            self.gh.add(n, f"only {n}")
        barrier = threading.Barrier(12)

        def read(n):
            barrier.wait()
            owner_comments.fetch_raw_comments(REPO, n)

        threads = [threading.Thread(target=read, args=(1 + i % 3,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        for key, (etag, body) in reads._etags.items():
            self.assertEqual(etag, 'W/"' + hashlib.sha256(body.encode()).hexdigest() + '"', key)


class JsonRowsTest(unittest.TestCase):
    def test_pages_and_lines(self):
        self.assertEqual(reads.json_rows('[{"a":1}]\n[{"a":2}]'), [{"a": 1}, {"a": 2}])
        self.assertEqual(reads.json_rows('{"a":1}\n{"a":2}\n'), [{"a": 1}, {"a": 2}])
        self.assertEqual(reads.json_rows(""), [])
        self.assertIs(reads.json_rows("[{"), reads.COULD_NOT_READ)


if __name__ == "__main__":
    unittest.main()
