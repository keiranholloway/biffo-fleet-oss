"""The real waiting.wait_until and the real transition together: a timed-wait record (only `recheck_at`) is a
condition that can resolve, so the item ends `waiting`."""
import json
import subprocess
import unittest
from unittest.mock import patch

from consumer import waiting
from consumer.transition import Item


class RealTimedWaitTest(unittest.TestCase):
    def test_wait_until_then_transition_ends_waiting_with_recheck_at(self):
        comments: dict[int, str] = {}
        written: list[tuple] = []

        def fake_run(args, env=None, **kw):
            out = ""
            if args[:2] == ["gh", "api"] and "-X" not in args and "-f" not in args:
                out = "".join(json.dumps({"id": i, "body": b, "user": {"login": "biffo-fleet[bot]"}}) + "\n" for i, b in comments.items())
            elif args[:2] == ["gh", "api"]:
                body = next(a for a in args if a.startswith("body="))[5:]
                cid = int(args[args.index("PATCH") + 1].rsplit("/", 1)[1]) if "PATCH" in args else len(comments) + 1
                comments[cid] = body
            return subprocess.CompletedProcess(args, 0, out, "")

        def fake_write(item, label):
            written.append((item.repo, item.number, label))
            return True

        item = Item("o/r", 676)
        with patch("consumer.waiting._run", side_effect=fake_run), patch("consumer.waiting.env_for", return_value={}), \
                patch("consumer.waiting._label_ready", {"o/r"}), patch("consumer.transition._write_issue", fake_write), \
                patch("consumer.transition._labels_of", return_value=set()):
            self.assertTrue(waiting.wait_until(item))
            rec = waiting.find_record(item)[1]
        self.assertEqual(written, [("o/r", 676, "waiting")])
        self.assertTrue(rec["recheck_at"])
        self.assertEqual(rec["timed_rechecks"], 1)


if __name__ == "__main__":
    unittest.main()
