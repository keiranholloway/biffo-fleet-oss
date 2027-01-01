"""#1389: with no `[repos] fleet`, owner-facing reports go to the enabled repos, and no token is ever asked
for an empty repo name."""

from __future__ import annotations

import json
import subprocess
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from consumer import (
    capability_gap,
    checks,
    edge_deploy,
    liveness,
    no_verdict,
    poll,
    precondition,
    reports,
    retry,
    self_deploy,
    usage_limit,
    waiting,
)
from consumer.transition import Item

NOW = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
PRIVATE, PUBLIC = "acme/private", "acme/aaa-public"
BOT = {"login": "biffo-fleet[bot]", "type": "Bot", "id": 1}


def done(stdout: str = "", code: int = 0):
    return subprocess.CompletedProcess(["gh"], code, stdout, "")


class FakeGitHub:
    """The issues the fleet reads and writes, per repo."""

    def __init__(self):
        self.issues: dict[str, list[dict]] = {PRIVATE: [], PUBLIC: []}
        self.calls: list[list[str]] = []

    def open(self, repo):
        return [i for i in self.issues[repo] if i["state"] == "OPEN"]

    def run(self, args, *a, **k):
        self.calls.append(list(args))

        def opt(flag):
            return args[args.index(flag) + 1]

        if args[:3] == ["gh", "api", "--paginate"] and "/comments?" in args[3]:
            return done("")  # an item with no comments
        if args[:2] == ["gh", "api"]:
            path = args[2]
            repo = "/".join(path.split("?")[0].split("/")[1:3])
            if path == f"repos/{repo}":
                return done("true" if repo == PRIVATE else "false")
            if path.startswith(f"repos/{repo}/issues?"):
                return done(
                    "\n".join(json.dumps({**i, "author_association": "OWNER", "user": BOT}) for i in self.open(repo))
                )
            return done("", 1)
        if args[:2] != ["gh", "issue"]:
            return done("", 1)
        verb, repo = args[2], opt("--repo")
        if verb == "create":
            number = 100 + len(self.issues[repo])
            self.issues[repo].append(
                {
                    "number": number,
                    "title": opt("--title"),
                    "body": opt("--body"),
                    "state": "OPEN",
                    "labels": [opt("--label")] if "--label" in args else [],
                }
            )
            return done(f"https://github.com/{repo}/issues/{number}")
        issue = next((i for i in self.issues[repo] if str(i["number"]) in args), None)
        if issue is None:
            return done("[]")
        if verb == "edit" and "--body" in args:
            issue["body"] = opt("--body")
        if verb in ("close", "reopen"):
            issue["state"] = "CLOSED" if verb == "close" else "OPEN"
        return done(json.dumps({"state": issue["state"]}))


class NoFleetRepo(unittest.TestCase):
    label = ""

    def setUp(self):
        self.gh = FakeGitHub()
        for target in (
            "consumer.capability_gap.FLEET_REPO",
            "consumer.self_deploy.FLEET_REPO",
            "consumer.edge_deploy.FLEET_REPO",
        ):
            self.patched(target, "")
        self.patched("subprocess.run", side_effect=self.gh.run)
        self.patched("consumer.credentials.gh_token_for", side_effect=self.token)
        self.patched("consumer.credentials.set_node_auth_token")
        for target in (
            "consumer.repos.load_enabled_repos",
            "consumer.reports.load_enabled_repos",
            "consumer.intake.load_enabled_repos",
            "consumer.liveness.load_enabled_repos",
        ):
            self.patched(target, return_value=frozenset({PRIVATE, PUBLIC}))
        self.patched("consumer.intake.label", return_value=self.label)
        self.asked: list[str] = []

    def patched(self, target, *args, **kwargs):
        patcher = patch(target, *args, **kwargs)
        mock = patcher.start()
        self.addCleanup(patcher.stop)
        return mock

    def token(self, repo):
        self.assertTrue(repo, "a token was asked for an empty repo name")
        return "token"


class LivenessTest(NoFleetRepo):
    def setUp(self):
        super().setUp()
        self.stuck = {
            PRIVATE: [f"- {PRIVATE}#1 -- `waiting` on conditions that can never flip: {PUBLIC}#9 (dead)"],
            PUBLIC: [f"- {PUBLIC}#2 -- claim (lease) held for 4.0h"],
        }
        self.patched(
            "consumer.liveness.find_stuck", side_effect=lambda repos, now=None, unread=None: list(self.stuck[repos[0]])
        )

    def test_each_repo_gets_only_its_own_items_and_the_report_closes(self):
        liveness.scan()
        liveness.scan()  # edited in place, not filed again
        for repo, other, number in ((PRIVATE, PUBLIC, "#1"), (PUBLIC, PRIVATE, "#2")):
            [report] = self.gh.open(repo)
            self.assertEqual(report["title"], liveness.TITLE)
            self.assertIn(f"{repo}{number}", report["body"])
            self.assertNotIn(other, report["body"])
        self.stuck = {PRIVATE: [], PUBLIC: []}
        liveness.scan()
        self.assertEqual(self.gh.open(PRIVATE) + self.gh.open(PUBLIC), [])

    def test_a_report_that_cannot_be_written_has_its_lines_logged(self):
        self.patched("consumer.capability_gap.file_capability_gap", return_value=None)
        with patch("consumer.liveness.log") as log:
            liveness.scan()
        self.assertIn(f"{PUBLIC}#2", "\n".join(c.args[0] for c in log.call_args_list))


class LoginNoticeTest(NoFleetRepo):
    def setUp(self):
        super().setUp()
        self.patched("consumer.usage_limit.publish_status")
        usage_limit._save({})
        self.addCleanup(usage_limit._save, {})

    def test_one_notice_in_the_private_repo_closed_when_the_login_is_back(self):
        usage_limit.record_auth_failure("Not logged in", NOW)
        usage_limit.tell_owner(NOW)
        [notice] = self.gh.open(PRIVATE)
        self.assertEqual(notice["title"], usage_limit.AUTH_TITLE)
        self.assertNotIn(PUBLIC, notice["body"])
        self.assertEqual(self.gh.issues[PUBLIC], [])
        with patch("consumer.usage_limit.probe_login", return_value=(True, "")):
            self.assertTrue(usage_limit._login_returned(NOW + usage_limit.AUTH_PROBE_INTERVAL))
        self.assertEqual(notice["state"], "CLOSED")
        self.assertTrue(
            [
                c
                for c in self.gh.calls
                if c[:3] == ["gh", "issue", "comment"] and PRIVATE in c and "authenticates again" in " ".join(c)
            ]
        )

    def test_the_answered_decision_issue_is_closed_in_the_repo_it_was_filed_in(self):
        self.gh.issues[PRIVATE].append({"number": 100, "title": usage_limit.DECISION_TITLE, "state": "OPEN"})
        usage_limit._save({"decision": {"number": 100, "asked": True, "repo": PRIVATE}})
        self.assertTrue(usage_limit.close_answered(100, "Accept the pauses"))
        self.assertEqual(self.gh.issues[PRIVATE][0]["state"], "CLOSED")


class NeverWorkedTest(NoFleetRepo):
    def reports_are_never_worked(self):
        for title in (liveness.TITLE, usage_limit.AUTH_TITLE, usage_limit.DECISION_TITLE):
            payload = {
                "action": "opened",
                "repository": {"full_name": PUBLIC, "default_branch": "main"},
                "sender": BOT,
                "issue": {
                    "number": 5,
                    "title": title,
                    "body": "b",
                    "user": BOT,
                    "labels": [{"name": self.label}] if self.label else [],
                },
            }
            with (
                patch("consumer.poll.verify", return_value=True),
                patch("consumer.poll.load_enabled_repos", return_value=frozenset({PUBLIC})),
                patch("consumer.poll.check_ready_for_triage") as triage,
                patch("consumer.poll.check_issue_closure") as closer,
                patch("consumer.poll._is_waiting", return_value=False),
                patch("consumer.poll.current_issue_view", return_value=(False, set())),
                patch("consumer.intake.current_issue_labels", return_value=[self.label]),
                patch("consumer.poll.implement_issue") as build,
            ):
                outcome = poll.handle_issue_message(
                    "s", json.dumps(payload), {"x-github-event": {"StringValue": "issues"}}
                )
                triage.assert_not_called()
                closer.assert_not_called()
                built = poll.dispatch_issue(PUBLIC, 5, title, "b", "main", context="test")
                build.assert_not_called()
            self.assertTrue(str(built).startswith("SKIPPED"), f"{title}: {built}")
            self.assertTrue(str(outcome).startswith("SKIPPED"), f"{title}: {outcome}")
            self.assertTrue(
                liveness.is_liveness_issue(PUBLIC, title)
                or usage_limit.is_login_issue(PUBLIC, title)
                or usage_limit.is_decision_issue(PUBLIC, title)
            )

    def test_without_an_intake_label(self):
        self.reports_are_never_worked()


class NeverWorkedWithLabelTest(NeverWorkedTest):
    label = "fleet"

    def test_without_an_intake_label(self):
        pass

    def test_with_an_intake_label(self):
        self.reports_are_never_worked()
        capability_gap.file_capability_gap(liveness.TITLE, "b", repo=PUBLIC)
        self.assertEqual(self.gh.issues[PUBLIC][0]["labels"], ["fleet"])


class ParkedFault(NoFleetRepo):
    def setUp(self):
        super().setUp()
        self.post = self.patched("consumer.escalate._post", return_value=True)
        self.record = self.patched("consumer.waiting.update_record", return_value=True)
        self.label_write = self.patched("consumer.escalate.transition", return_value=True)
        self.item = Item(PUBLIC, 7)

    def parked(self, cause):
        self.assertIn(cause, self.post.call_args.args[1])
        self.label_write.assert_called_with(self.item, "needs-human")
        self.assertEqual(self.gh.issues, {PRIVATE: [], PUBLIC: []})


class FleetFaultTest(ParkedFault):
    def test_no_verdict_twice(self):
        self.assertEqual(no_verdict._wait_on_gap(self.item, "builder", "timed out", {"builder": {}}), reports.PARKED)
        self.parked("timed out")

    def test_retries_spent(self):
        self.addCleanup(retry.done, self.item)
        self.assertTrue(retry.fault(self.item, "its record could not be read"))
        self.parked("its record could not be read")

    def test_a_named_gap_and_a_repeated_failure(self):
        cond = precondition.Condition("gap", "no way to do x")
        self.assertEqual(precondition.wait_for_closer(self.item, cond), reports.PARKED)
        self.parked("no way to do x")
        self.patched("consumer.precondition.release_closed_blocker", return_value=None)
        self.assertEqual(
            precondition.resolve(self.item, "implementer", "FAILED", "push refused", "boom", repeated=True),
            reports.PARKED,
        )
        self.parked("twice on the same evidence")


class RecordedGapTest(ParkedFault):
    """A gap recorded while a fleet repo was set, which has since been removed: it cannot be read or waited on."""

    def setUp(self):
        super().setUp()
        self.read = self.patched("consumer.waiting.read_target")

    def test_no_verdict_gap_parks_the_item(self):
        rec = {
            "targets": [("acme/old-fleet", 5)],
            "no_verdict": {"builder": {"input": "abc", "runs": 2, "gap": 5}},
        }
        self.patched("consumer.waiting.find_record", return_value=(1, rec))
        self.addCleanup(no_verdict._SEEN.clear)
        outcome = no_verdict.held_without_a_run(self.item, "builder", "abc")
        self.assertIn(reports.PARKED, outcome)
        self.parked(no_verdict.NO_VERDICT_LINE)
        self.read.assert_not_called()

    def test_retry_gap_parks_the_item(self):
        self.addCleanup(retry.done, self.item)
        entry = retry.schedule(self.item, "its record could not be read")
        entry.spent, entry.gap = True, 5
        retry.revisit(self.item.repo)
        self.parked("its record could not be read")
        self.assertIsNone(retry.get(self.item))
        self.read.assert_not_called()


class UnparseableRecordTest(NoFleetRepo):
    """The item's newest fleet-record comment is not JSON: it is never written over, and the item is still parked."""

    RECORD = "<!-- fleet-record {not json} -->"

    def setUp(self):
        super().setUp()
        self.comments = [{"id": 1, "body": self.RECORD, "user": BOT, "author_association": "NONE"}]
        self.writes: list[list[str]] = []
        self.post_fails = False
        self.patched("subprocess.run", side_effect=self.run_gh)
        self.label_write = self.patched("consumer.escalate.transition", return_value=True)
        self.item = Item(PUBLIC, 7)
        self.assertIs(waiting.find_record(self.item)[1], waiting.RECORD_UNKNOWN)
        retry.reset()
        self.addCleanup(retry.reset)

    def run_gh(self, args, *a, **k):
        if args[:2] == ["gh", "api"] and "/issues/7/comments" in " ".join(args):
            if "-f" in args:
                self.writes.append(args)
                return done("", 1)
            return done("\n".join(json.dumps(c) for c in self.comments))
        if args[:3] == ["gh", "issue", "comment"]:
            if self.post_fails:
                return done("", 1)
            body = args[args.index("--body") + 1]
            self.comments.append({"id": len(self.comments) + 1, "body": body, "user": BOT})
            return done()
        return self.gh.run(args, *a, **k)

    def parked(self, cause):
        record, posted = self.comments
        self.assertEqual(record["body"], self.RECORD)
        self.assertEqual(self.writes, [])
        self.assertIn(cause, posted["body"])
        self.label_write.assert_called_with(self.item, "needs-human")

    def test_the_retry_path_parks_and_posts_once(self):
        self.assertTrue(retry.fault(self.item, "its fleet record could not be read"))
        self.assertTrue(retry.fault(self.item, "its fleet record could not be read"))
        self.parked("its fleet record could not be read")

    def test_a_kept_write_does_not_repost_on_each_check_pass(self):
        retry.keep(self.item, {"kind": "fields", "changes": {"rerouted": True}, "expect": {}}, "not written")
        self.assertTrue(retry.fault(self.item, "its fleet record could not be read"))
        retry.revisit(PUBLIC)
        retry.revisit(PUBLIC)
        self.parked("its fleet record could not be read")

    def test_the_no_verdict_path_parks(self):
        def times_out(_timeout, result):
            result["cause"] = no_verdict.TIMEOUT

        for delivery in range(3):
            settled = no_verdict.settle(self.item, "verifier", "a" * 40, times_out)
            self.assertIn(reports.PARKED, settled.waiting, f"delivery {delivery}")
        self.parked("without a verdict twice")

    def test_a_failure_to_park_logs_the_cause(self):
        self.post_fails = True
        with patch("consumer.reports.log") as log:
            self.assertFalse(retry.fault(self.item, "its fleet record could not be read"))
        self.assertIn("its fleet record could not be read", log.call_args.args[0])
        self.label_write.assert_not_called()


class NoEmptyRepoTokenTest(NoFleetRepo):
    def test_every_user_of_the_fleet_repo_asks_no_token_for_an_empty_name(self):
        self.assertIsNone(capability_gap.list_open_issues())
        self.assertIsNone(capability_gap.file_capability_gap("t", "b"))
        self.assertNotEqual(self_deploy._git("fetch", "origin").returncode, 0)
        self_deploy._file_issue("t", "b")
        edge_deploy._file_issue_once("boom")
        usage_limit._gh(["issue", "list"])
        usage_limit._github_reset()
        with patch("consumer.self_deploy._git", return_value=done("", 1)), patch("consumer.config.get") as config:
            config.return_value.fleet_repo = ""
            self.assertFalse(checks.agent_ran("builder", "a" * 40)["ok"])
        with patch("consumer.reports.load_enabled_repos", return_value=frozenset()):
            self.assertEqual(usage_limit._gh(["issue", "list"]).returncode, 1)
            self.assertIsNone(usage_limit._github_reset())
        # self.token() fails the test on an empty name; the calls made used an enabled repo only
        self.assertFalse([c for c in self.gh.calls if "" in c or "repos//" in " ".join(c)])


if __name__ == "__main__":
    unittest.main()
