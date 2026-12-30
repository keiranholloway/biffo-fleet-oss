"""#1364: with `[intake] label` set, no route acts on a pull request the fleet did not open and that lacks the label.

The fake `gh` answers every read and records every command that is not one. The agent entry points and the state
writers are stubbed and recorded too."""

from __future__ import annotations

import json
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from consumer import (budget, discard_pr, gh_app, intake, lease, liveness, merge_order, merged_check, poll, pool,
                      precondition, reads, retry, self_deploy, waiting)
from consumer.extensions.biffo import core_upgrade, core_wait
from consumer.issue_state import STATE_NEEDS_HUMAN, STATE_WAITING
from consumer.transition import Item

REPO = "o/r"
LABEL = "Biffo-Fleet"
SHA = "a" * 40
PERSON = {"login": "stranger", "type": "User"}
FLEET = {"login": gh_app.BOT_LOGIN, "type": "Bot"}


class Gh:
    def __init__(self):
        self.author, self.labels, self.writes, self.reads = PERSON, [], [], []
        self.commit_prs = None  # None: the one pull request
        self.merge_state = ("CONFLICTING", "DIRTY")
        self.head = "branch"

    def pr(self):
        labels = [{"name": n} for n in self.labels]
        return {"number": 7, "title": "t", "body": "Closes #3", "state": "OPEN", "headRefOid": SHA,
                "headRefName": self.head, "baseRefName": "main", "mergeable": self.merge_state[0],
                "mergeStateStatus": self.merge_state[1], "createdAt": "2026-01-01T00:00:00Z",
                "updatedAt": "2026-01-01T00:00:00Z", "labels": labels, "author": self.author, "user": self.author,
                "merged_at": "2026-01-02T00:00:00Z", "head": {"ref": "branch", "sha": SHA}, "base": {"ref": "main"}}

    def __call__(self, args, *a, **kw):
        def ok(value):
            return subprocess.CompletedProcess(args, 0, value if isinstance(value, str) else json.dumps(value), "")

        cmd = " ".join(map(str, args))
        self.reads.append(cmd)
        if args[:3] == ["gh", "pr", "view"]:
            return ok([*self.labels] if "[.labels[].name]" in cmd else SHA if "--jq" in args else self.pr())
        if args[:3] == ["gh", "pr", "list"]:
            return ok([7] if "--jq" in args else [self.pr()])
        if args[:3] == ["gh", "issue", "view"] and "[.labels[].name]" in cmd:
            return ok([LABEL, STATE_NEEDS_HUMAN])
        if args[:3] == ["gh", "issue", "list"]:
            return ok([])
        if args[:2] == ["gh", "api"] and not {"-X", "--method", "-f", "-F", "--input"} & set(args):
            if "/commits/" in cmd and cmd.endswith("/pulls"):
                return ok([self.pr()] if self.commit_prs is None else self.commit_prs)
            if "/comments" in cmd:
                return ok([])
            return ok(self.pr() if "/pulls/" in cmd or "/issues/" in cmd else {"default_branch": "main"})
        self.writes.append(cmd)
        return subprocess.CompletedProcess(args, 1, "", "not a read")


def send(handler, event, payload):
    payload = {"repository": {"full_name": REPO, "default_branch": "main"}, **payload}
    return handler("s", json.dumps(payload), {"x-github-event": {"StringValue": event}})


class Base(unittest.TestCase):
    label = LABEL

    def agent(self, name, answer=None):
        def run(*a, **kw):
            self.ran.append(name)
            return answer
        return run

    def setUp(self):
        self.ran: list = []
        self.gh = Gh()
        agent = self.agent
        verdict = {"token": "SURVIVES", "head": SHA}
        patches = [
            patch.object(intake, "label", lambda: self.label),
            patch("subprocess.run", lambda *a, **kw: self.gh(*a, **kw)),
            patch("consumer.credentials.gh_token_for", return_value="token"),
            patch.object(poll, "verify", return_value=True),
            patch.object(self_deploy, "is_fleet_merge", return_value=False),
            patch.object(poll, "_dispatch_pr", agent("prosecutor")),
            patch.object(poll, "_rebase_pr", agent("rebaser")),
            patch.object(poll, "verify_from_merged_pr", agent("verifier")),
            patch.object(poll, "check_closure_from_merged_pr", agent("closer", "closed")),
            patch.object(poll, "watch_ci_failure", agent("ci diagnosis")),
            patch.object(poll, "watch_deploy_failure", agent("deploy diagnosis")),
            patch.object(merged_check, "failed_check_details", agent("check rollup", [])),
            patch.object(poll, "stored_verdict", return_value=verdict),
            patch.object(waiting, "transition", agent("transition", True)),
            patch.object(waiting, "_revalidate", agent("revalidate")),
            patch.object(waiting, "_pr_wait", agent("re-check", ("test", ""))),
            patch.object(waiting, "find_record", lambda item: (1, {"events": [("check_suite", SHA)]})),
            patch.object(waiting, "record_from_comments",
                         lambda comments: {"events": [("check_suite", SHA)], "targets": [(REPO, 3)],
                                           "checks": []}),
            patch.object(waiting, "clear_waits", agent("record write", True)),
            patch.object(precondition, "reroute_item", agent("reroute", "test")),
            patch.object(budget, "begin_release", agent("release", False)),
            patch.object(poll._decide_module, "owner_approval", return_value="1"),
            patch.object(poll._decide_module, "pr_diff", return_value="diff"),
            patch.object(poll._decide_module, "bounds_touched", return_value=(["fleet-bounds.yml"], "")),
            patch.object(poll, "redispatch_pr", wraps=poll.redispatch_pr),
            patch.object(pool, "submit_background", agent("submitted")),
            patch.object(poll, "submit_background", agent("submitted")),
            patch.object(core_upgrade, "run_bounded", lambda *a, **kw: self.gh(*a, **kw)),
            patch.object(core_upgrade, "latest_core_release", return_value="9.0.0"),
        ]
        patches += [patch.object(m, "load_enabled_repos", return_value=[REPO])
                    for m in (poll, waiting, merge_order, liveness)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(pool.clear_deferred)

    def discard_from_issue(self):
        """The owner picks a discarding option on the labelled issue #3, which the pull request closes."""
        option = SimpleNamespace(name="Discard the PR", body="Discard the PR and start again.")
        issue = {"title": "t", "body": "", "default_branch": "main"}
        with patch.object(poll, "_stalled_choice", return_value=None), \
                patch.object(poll, "_issue_closed", return_value=False), \
                patch.object(poll, "_resolved_choice", return_value=(option, "d")), \
                patch.object(poll, "_supersede_waits"), patch.object(waiting, "record_choice"), \
                patch.object(poll, "retriage_parked_issue"):
            poll.owner_reply(Item(REPO, 3), {"body": "A"}, issue=issue)

    def stuck_upgrade(self):
        """The check pass's per-repo step, on an upgrade-named branch behind the newest release."""
        with patch.object(self.gh, "head", "biffo/core-upgrade-1.0.0-to-1.1.0"):
            core_wait.supersede_stuck_upgrade(REPO)

    def routes(self) -> dict:
        item = Item(REPO, 7, "pr")
        payload_pr = lambda: {**self.gh.pr(), "merged": True}
        event = lambda action: lambda: send(poll.handle_message, "pull_request",
                                            {"action": action, "pull_request": payload_pr()})
        run = lambda conclusion, name: lambda: send(poll.handle_workflow_run_message, "workflow_run", {
            "action": "completed", "workflow_run": {"conclusion": conclusion, "name": name, "head_branch": "main",
                                                    "head_sha": SHA, "html_url": "u", "id": 1}})
        return {
            "opened": event("opened"),
            "synchronize": event("synchronize"),
            "merged": event("closed"),
            "another action": event("reopened"),
            "review and fix": lambda: poll.dispatch_pr(REPO, 7, SHA, "branch", "t", "", "main"),
            "re-dispatch": lambda: poll.redispatch_pr(REPO, 7, "test"),
            "rebase": lambda: poll.rebase_if_conflicting(REPO, 7, None, None, None),
            "push": lambda: send(poll.handle_push_message, "push", {"ref": "refs/heads/main"}),
            "owner comment": lambda: poll.owner_reply(item, {"body": "go"}, issue={"labels": set()}),
            "owner discards from the issue": self.discard_from_issue,
            "waiting re-check": lambda: waiting.recheck_pr(item),
            "check suite": lambda: waiting.recheck_check_suite(REPO, SHA),
            "closed target": lambda: waiting.recheck_waiters(REPO, 3),
            "startup waiting": waiting.recheck_all_waiting_prs,
            "check pass": lambda: self.ran.extend("checked" for i in waiting.waiting_with_checks(REPO)
                                                  if i.kind == "pr"),
            "stuck upgrade": self.stuck_upgrade,
            "merge order": lambda: merge_order.advance(REPO),
            "merge order startup": merge_order.startup_pass,
            "bounds approval": poll.release_approved_bounds_prs,
            "needs-human re-route": lambda: precondition.reroute_needs_human([REPO]),
            "liveness sweep": lambda: self.ran.extend("swept" for r in liveness._list_items(REPO, STATE_WAITING)
                                                      if r["number"] == 7),
            "post-merge": lambda: poll.after_merge(REPO, payload_pr()),
            "red checks": lambda: merged_check.check_merged_pr(REPO, 7, SHA, "main"),
            "failed CI run": run("failure", "CI"),
            "failed deploy run": run("failure", "deploy"),
        }

    def outcome(self, route, author, labels, state=()):
        self.ran.clear()
        self.gh.writes.clear()
        self.gh.author, self.gh.labels = author, [*labels, *state]
        self.gh.merge_state = ("MERGEABLE", "CLEAN") if route.startswith("merge order") else ("CONFLICTING", "DIRTY")
        waiting._rechecking.clear()
        with patch.object(poll, "_loop_tripped", return_value=False), \
                patch.object(lease, "held_since", return_value=None):
            self.routes()[route]()
        pool.clear_deferred()
        return self.ran + self.gh.writes


# the state label a route looks for
ROUTE_STATE = {"bounds approval": (STATE_NEEDS_HUMAN,), "needs-human re-route": (STATE_NEEDS_HUMAN,),
               "stuck upgrade": (STATE_NEEDS_HUMAN,)}


class PersonsUnlabelledPrTest(Base):
    def test_no_route_runs_an_agent_or_writes(self):
        for route in self.routes():
            for state in ((STATE_WAITING,), (STATE_NEEDS_HUMAN,), ()):
                with self.subTest(route=route, state=state):
                    self.assertEqual(self.outcome(route, PERSON, [], state), [])


class HandledPrTest(Base):
    def test_the_fleets_own_and_a_labelled_one_are_worked(self):
        for route in self.routes():
            for who, author, labels in (("fleet", FLEET, []), ("labelled", PERSON, ["biffo-fleet"])):
                with self.subTest(route=route, who=who):
                    state = ROUTE_STATE.get(route, (STATE_WAITING,) if route != "owner comment" else ())
                    self.assertNotEqual(self.outcome(route, author, labels, state), [])


class NoLabelSetTest(Base):
    label = ""

    def test_the_same_routes_act_on_a_persons_pr_and_read_nothing_more(self):
        for route in self.routes():
            with self.subTest(route=route):
                state = ROUTE_STATE.get(route, (STATE_WAITING,) if route != "owner comment" else ())
                self.gh.reads.clear()
                self.assertNotEqual(self.outcome(route, PERSON, [], state), [])
                self.assertEqual([c for c in self.gh.reads if c.endswith("/pulls")], [])


class FailedRunOriginTest(Base):
    def test_a_run_is_filtered_by_the_pull_request_of_its_commit(self):
        person = {"user": PERSON, "labels": []}
        rows = (([], False), ([person], False), ([{"user": FLEET, "labels": []}], True),
                ([person, {"user": PERSON, "labels": [{"name": LABEL}]}], True))
        for prs, handled in rows:
            with self.subTest(prs=prs):
                self.gh.commit_prs = prs
                self.assertEqual(bool(self.outcome("failed CI run", PERSON, [])), handled)

    def test_an_unread_origin_defers(self):
        for prs in ({"message": "boom"}, [{"number": 7}]):
            with self.subTest(prs=prs):
                self.gh.commit_prs = prs
                with self.assertRaises(pool.AgentDeferred):
                    self.routes()["failed CI run"]()
                self.assertEqual(self.ran + self.gh.writes, [])
                pool.clear_deferred()


class DiscardListTest(Base):
    def listed(self, pr, **kw):
        with patch.object(discard_pr, "list_open_prs", return_value=[pr]):
            return discard_pr.discarded_pr_numbers(REPO, 3, "t", "", "Discard the PR", "Discard", "d", **kw)

    def test_triage_still_sees_a_persons_discarded_pr(self):
        self.assertEqual(self.listed(self.gh.pr()), [])
        self.assertEqual(self.listed(self.gh.pr(), any_author=True), [7])

    def test_an_unread_author_is_not_an_empty_list(self):
        pr = {**self.gh.pr(), "author": None}
        with patch.object(intake, "_get", return_value=None):
            self.assertIs(self.listed(pr), reads.COULD_NOT_READ)


class QueueTest(Base):
    def test_a_skipped_pull_request_does_not_block_the_queue(self):
        person = {**self.gh.pr(), "number": 1, "mergeStateStatus": "CLEAN", "mergeable": "MERGEABLE"}
        fleets = {**person, "number": 2, "author": {"login": "app/" + gh_app.BOT_LOGIN.removesuffix("[bot]")},
                  "createdAt": "2026-02-01T00:00:00Z"}
        self.assertEqual([p["number"] for p in merge_order.queue(REPO, [person, fleets])], [2])
        with patch.object(merge_order, "_open_prs", return_value=[person, fleets]):
            self.assertIsNone(merge_order.ahead_of(REPO, 2))
        self.label = ""
        self.assertEqual([p["number"] for p in merge_order.queue(REPO, [person, fleets])], [1, 2])


class PostMergeWaitTest(Base):
    def test_an_issue_waiting_on_a_persons_merged_pr_is_released_not_closed(self):
        answer = lambda repo, args: ({"pull_request": {}} if "/issues/" in args[1] else self.gh.pr())
        with patch.object(waiting, "_gh_json", answer), patch.object(waiting, "_clear", self.agent("cleared")), \
                patch.object(waiting, "_next_step", self.agent("next step", "stepped")):
            outcome = waiting._post_merge(Item(REPO, 3), {"targets": [(REPO, 7)]})
        self.assertIn("released to ready", outcome)
        self.assertEqual(self.ran, ["transition", "cleared"])


if __name__ == "__main__":
    unittest.main()
