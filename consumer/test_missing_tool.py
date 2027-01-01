"""A package manager that is not installed is named on the item, and the message is kept (#1403)."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from consumer import (
    checks,
    closure,
    dispatch,
    escalate,
    missing_tool,
    poll,
    pool,
    run_item,
)


class MissingToolTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.empty = tmp.name  # a PATH with nothing in it: the real Popen raises for `npm`
        self.workdir = Path(tmp.name) / "repo"
        (self.workdir / ".git").mkdir(parents=True)
        (self.workdir / "package-lock.json").write_text("{}")
        self.comments: list[str] = []
        self.post = self.patched("consumer.dispatch.post_comment",
                                 side_effect=lambda repo, n, body: self.comments.append(body) or True)
        self.patched("consumer.owner_comments.fetch_raw_comments", return_value=[])
        self.patched("consumer.owner_comments.fleet_bodies", side_effect=lambda _c: list(self.comments))
        self.gap = self.patched("consumer.escalate.file_fault_gap", return_value=1)
        pool.clear_deferred()
        self.addCleanup(pool.clear_deferred)

    def patched(self, target, **kw):
        p = patch(target, **kw)
        self.addCleanup(p.stop)
        return p.start()

    def install(self, number=7):
        return dispatch.install_dependencies(self.workdir, {"PATH": self.empty}, repo_full_name="o/r", number=number)

    def test_the_tool_is_named_on_the_item_once_and_the_work_deferred(self):
        for _ in range(2):  # the redelivery does not comment again
            with self.assertRaises(missing_tool.ToolMissing):
                self.install()
        self.assertEqual(len(self.comments), 1)
        self.assertIn("Fleet fault: `npm` is not installed", self.comments[0])
        self.assertIn("`npm ci`", self.comments[0])
        self.assertEqual(self.post.call_args.args[:2], ("o/r", 7))

    def test_a_fault_is_filed_only_with_a_fleet_repo(self):
        for fleet_repo, filed in (("", 0), ("o/fleet", 1)):
            self.gap.reset_mock()
            with patch.object(escalate, "FLEET_REPO", fleet_repo), self.assertRaises(missing_tool.ToolMissing):
                self.install()
            self.assertEqual(self.gap.call_count, filed)

    def test_without_a_number_the_item_the_run_is_working_on_is_named(self):
        with run_item.working_on("o/r", 9), self.assertRaises(missing_tool.ToolMissing):
            self.install(number=None)
        self.assertEqual(self.post.call_args.args[:2], ("o/r", 9))

    def test_a_report_that_fails_still_defers(self):
        self.post.side_effect = RuntimeError("no token")
        with self.assertRaises(missing_tool.ToolMissing):
            self.install()

    def test_a_missing_working_directory_is_not_a_missing_tool(self):
        with patch.object(dispatch, "_run", side_effect=FileNotFoundError(2, "no", str(self.workdir))), \
                self.assertRaises(FileNotFoundError):
            self.install()
        self.assertEqual(self.comments, [])

    def test_the_closure_check_of_a_new_issue_keeps_its_message(self):
        # The reported path: intake's "is it already done?" check installs the repo's dependencies.
        self.patched("consumer.closure.checkout_pr", return_value=self.workdir)
        self.patched("consumer.closure.cleanup")
        self.patched("consumer.closure.current_issue_view", return_value=(False, set()))
        self.patched("consumer.closure.env_for", return_value={"PATH": self.empty})
        self.patched("consumer.dispatch.configure_private_registry", side_effect=lambda _w, _r, env: env)
        self.patched("consumer.poll.route_message",
                     side_effect=lambda *a: closure.check_issue_closure("o/r", 7, "t", "b", "main", quiet=True))
        dispatcher = MagicMock()
        self.patched("consumer.poll.get_dispatcher", return_value=dispatcher)
        source = MagicMock()
        message = {"MessageId": "m", "Body": "{}"}

        poll._handle(source, message)

        source.delete.assert_not_called()
        dispatcher.keep_deferred.assert_called_once_with(source, message)
        self.assertEqual(len(self.comments), 1)
        self.assertIn("`npm`", self.comments[0])

    def test_the_npm_published_check_names_the_tool(self):
        with patch.dict(os.environ, {"PATH": self.empty}):
            result = checks.npm_published("@biffo/cli", "1.0.0")
        self.assertIn("`npm` is not installed", str(result))


if __name__ == "__main__":
    unittest.main()
