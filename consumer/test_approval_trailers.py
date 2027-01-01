import json
import unittest
from unittest.mock import MagicMock, patch

from consumer._testing import no_review_open_module
from consumer.approval_trailers import MAX_LINE, extract_trailers, format_trailers
from consumer.decide import decide, merge, squash_body_with_trailers
from consumer.owner_comments import filter_owner_comments

REPO = "owner/repo"


def comment(body, login="example-owner", assoc="OWNER"):
    return {"author": {"login": login}, "authorAssociation": assoc, "body": body}


COMMITS = json.dumps([{"messageHeadline": "feat: x", "messageBody": "details"}])


def fake_run_factory(captured):
    def fake_run(args, env=None):
        captured.append(args)
        out = COMMITS if "commits" in args else ""
        return MagicMock(returncode=0, stdout=out, stderr="")
    return fake_run


def setUpModule():
    no_review_open_module()


@patch("consumer.decide.env_for", return_value={})
class TrailerTest(unittest.TestCase):
    def test_extract_only_known_trailers(self, *_):
        got = extract_trailers([comment("hi\nInfra-Destroy: retire buckets\nNote: x")])
        self.assertEqual(got, [("Infra-Destroy", "retire buckets")])

    def test_bot_and_non_owner_ignored(self, *_):
        cs = [comment("Infra-Destroy: a", login="fleet-bot"), comment("Infra-Destroy: b", login="stranger", assoc="NONE")]
        self.assertEqual(extract_trailers(filter_owner_comments(cs, "fleet-bot")), [])

    def test_long_reason_wrapped_and_trailer_short(self, *_):
        reason = "retire the per-plugin frontend buckets " * 6
        out = format_trailers([("Infra-Destroy", reason.strip())])
        for line in out.splitlines():
            self.assertLessEqual(len(line), MAX_LINE)
        self.assertTrue(out.splitlines()[-1].startswith("Infra-Destroy: "))

    @patch("consumer.approval_trailers.fetch_raw_comments")
    def test_merge_body_contains_owner_trailer(self, fetch, _env):
        fetch.return_value = [comment("paste:\nInfra-Destroy: retire buckets")]
        captured = []
        with patch("consumer.decide._run", fake_run_factory(captured)):
            body = squash_body_with_trailers(REPO, 5, "Refs #3")
            merge(REPO, 5, "s", body=body)
        fetched = [c.args[1] for c in fetch.call_args_list]
        self.assertEqual(fetched, [5, 3])
        args = captured[-1]
        self.assertEqual(args[args.index("--match-head-commit") + 1], "s")
        self.assertEqual(args[args.index("--body") + 1], "* feat: x\n\ndetails\n\nInfra-Destroy: retire buckets")

    @patch("consumer.approval_trailers.fetch_raw_comments", return_value=[])
    def test_no_trailers_no_body(self, _f, _env):
        with patch("consumer.decide._run", fake_run_factory([])):
            self.assertIsNone(squash_body_with_trailers(REPO, 5, None))

    @patch("consumer.decide.pr_diff", return_value="")
    @patch("consumer.decide.open_high_severity_codeql_alerts", return_value=None)
    @patch("consumer.decide.current_head_sha", return_value="s")
    @patch("consumer.decide.merge", return_value=True)
    @patch("consumer.decide.squash_body_with_trailers", return_value="B")
    def test_decide_passes_body(self, _s, mock_merge, _h, _c, _d, _env):
        decide(REPO, 5, "SURVIVES", "s")
        mock_merge.assert_called_once_with(REPO, 5, "s", body="B")


if __name__ == "__main__":
    unittest.main()
