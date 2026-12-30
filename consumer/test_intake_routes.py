"""#1362: with `[intake] label` set, no route acts on an unlabelled issue, and adding the label triages it once.

The fake `gh` answers every read and records every command: anything but a read (a GitHub write, or an agent
started as a process) fails the row. The agent entry points are stubbed and recorded too."""

from __future__ import annotations

import contextlib
import json
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from consumer import (budget, intake, liveness, no_verdict, owner_only, poll, pool, precondition, retry, stall,
                      transition, triage, usage_limit, verify, waiting)
from consumer.transition import Item

REPO = "o/r"
LABEL = "Biffo-Fleet"
STATES = ("ready", "waiting", "needs-human", "epic")
NO_STATE = "enhancement"  # an issue with no fleet state: the only kind the stateless-blocker routes take
# A record that makes every sweep want to act on the issue, had it carried the label.
RECORD = {"targets": [(REPO, 3)], "reason": "", "events": [], "checks": [],
          "stall": {"escalated_at": 1, "timed_exhausted": True},
          "failure": {"cause": f"dependency chain through {REPO}#3 would exceed max_chain"}}


class Gh:
    def __init__(self, labels, permission="write"):
        self.labels, self.permission = list(labels), permission
        self.writes: list = []
        self.closed = False
        self.body = "depends on nothing"

    def issue(self):
        return {"number": 7, "title": "t", "body": self.body, "state": "open",
                "createdAt": "2026-01-01T00:00:00Z", "updatedAt": "2026-01-01T00:00:00Z",
                "user": {"login": "stranger", "type": "User"},
                "labels": [{"name": n} for n in self.labels], "comments": []}

    def __call__(self, args, *a, **kw):
        def ok(value):
            return subprocess.CompletedProcess(args, 0, value if isinstance(value, str) else json.dumps(value), "")

        cmd = " ".join(map(str, args))
        flags = {"-X", "--method", "-f", "-F", "--input"}
        if args[:3] == ["gh", "issue", "view"]:
            if "state,labels" in cmd:
                return ok({"state": "CLOSED" if self.closed else "OPEN", "labels": self.issue()["labels"]})
            return ok(self.labels if "--jq" in args else self.issue())
        if args[:3] == ["gh", "issue", "list"]:
            return ok([self.issue()])
        if args[:3] == ["gh", "repo", "view"]:
            return ok("main")
        if args[:3] == ["gh", "pr", "list"]:
            return ok([])
        if args[:2] == ["gh", "api"] and not flags & set(args):
            if "/permission" in cmd:
                return ok(self.permission)
            if "/comments" in cmd:
                return ok([])
            return ok(self.issue() if "/issues/" in cmd else {"default_branch": "main"})
        self.writes.append(cmd)
        return subprocess.CompletedProcess(args, 1, "", "not a read")


def delivery(action, labels, sender="writer", added=LABEL, login="stranger"):
    payload = {"action": action, "sender": {"login": sender, "type": "User"}, "changes": {"body": {}},
               "repository": {"full_name": REPO, "default_branch": "main"},
               "issue": {"number": 7, "title": "t", "body": "b", "labels": [{"name": n} for n in labels],
                         "user": {"login": login, "type": "User"}}}
    if action == "labeled":
        payload["label"] = {"name": added}
    attributes = {"x-github-event": {"StringValue": "issues"}}
    return poll.handle_issue_message("s", json.dumps(payload), attributes)


class Base(unittest.TestCase):
    label = LABEL

    def agent(self, name, answer=""):
        def run(*a, **kw):
            self.agents.append(name)
            return answer
        return run

    def setUp(self):
        self.agents: list = []
        self.gh = Gh([])

        agent = self.agent
        patches = [
            patch.object(intake, "label", lambda: self.label),
            patch("subprocess.run", lambda *a, **kw: self.gh(*a, **kw)),
            patch("consumer.credentials.gh_token_for", return_value="token"),
            patch.object(poll, "verify", return_value=True),
            patch.object(poll, "fleet_bot_login", return_value="fleet-bot"),
            patch.object(poll, "check_ready_for_triage", agent("triage")),
            patch.object(triage, "check_ready_for_triage", agent("triage")),
            patch.object(poll, "check_issue_closure", agent("closer", "NOT CLOSE")),
            patch.object(poll, "implement_issue", agent("implementer")),
            patch.object(poll, "verify_from_merged_pr", agent("verifier")),
            patch.object(owner_only, "hold", agent("owner-only")),
            patch.object(verify, "self_verify_now", agent("verifier")),
            patch.object(verify, "fetch_issue", return_value={"title": "t", "body": "b"}),
            patch.object(transition, "transition", agent("transition")),
            patch.object(waiting, "_next_step", agent("next step")),
            # where the sweeps would act next
            patch.object(waiting, "_revalidate", agent("revalidate")),
            patch.object(waiting, "find_record", lambda item: (1, dict(RECORD))),
            patch.object(waiting, "unacted_answer", lambda item: {"body": "go", "at": "2026-01-02T00:00:00Z"}),
            patch.object(waiting, "_write_record", agent("record write", True)),
            patch.object(waiting, "update_record", agent("record write", True)),
            patch.object(waiting, "_park", agent("park", True)),
            patch.object(precondition, "reroute_item", agent("reroute", "test")),
            patch.object(budget, "begin_release", agent("release", False)),
            patch.object(stall, "roots", lambda nodes, parked=frozenset(): {key: [] for key in nodes}),
            patch.object(stall, "last_progress", lambda node, evidence: (0.0, None)),
            patch.object(stall, "assess", lambda node: ("impossible", "test")),
            patch.object(poll, "submit_background", agent("submitted")),
            patch.object(pool, "submit_background", agent("submitted")),
            patch.object(pool, "get_dispatcher", return_value=object()),
        ]
        patches += [patch.object(m, "load_enabled_repos", return_value=[REPO])
                    for m in (poll, waiting, verify, liveness)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(pool.clear_deferred)


class UnlabelledIssueTest(Base):
    """A route that hands on to another guarded step, or that something else would stop first, has that stubbed: each
    row must fail when its own guard is removed."""

    def alone(self, route, *steps, patches=()):
        """`route` with the `steps` of poll it hands on to recorded instead of run, so their guards cannot stand in
        for its own."""
        def run():
            with contextlib.ExitStack() as stack:
                for p in [*(patch.object(poll, step, self.agent(step)) for step in steps), *patches]:
                    stack.enter_context(p)
                return route()
        return run

    def routes(self):
        item = Item(REPO, 7)
        states = lambda: list(self.gh.labels)  # noqa: E731
        comment = {"body": "go", "createdAt": "2026-01-02T00:00:00Z"}
        return {
            "opened": self.alone(lambda: delivery("opened", states(), login="writer"), "_intake_triage"),
            "labeled ready": lambda: delivery("labeled", states(), added="ready"),
            "edited": self.alone(lambda: delivery("edited", states()), "retriage_parked_issue", "_recheck_waiting",
                                 patches=[patch.object(no_verdict, "waits_on_a_gap", return_value=True)]),
            "closed": lambda: delivery("closed", states()),
            "claim_next_ready": self.alone(lambda: poll.claim_next_ready(REPO), "dispatch_issue"),
            "claim one": lambda: poll.claim_next_ready(REPO, only=7),
            "dispatch_issue": lambda: poll.dispatch_issue(REPO, 7, "t", "b", "main"),
            "dispatch_issue_triage": lambda: poll.dispatch_issue_triage(REPO, 7, "t", "b", "main", labels=states()),
            "retriage_parked_issue": self.alone(
                lambda: poll.retriage_parked_issue(REPO, 7, "t", "b", "main", "test"),
                patches=[patch.object(waiting, "open_waits", return_value=[])]),
            "owner_reply": lambda: poll.owner_reply(item, comment),
            "release answered": poll._release_answered_items,
            "needs-human re-route": lambda: precondition.reroute_needs_human([REPO]),
            "remembered planner": lambda: self.remembered_planner(answered=False),
            "remembered answered planner": lambda: self.remembered_planner(answered=True),
            "leaked claims": self.leaked,
            "pending author check": self.alone(lambda: self.pending_check(item, retry.OPENED), "_intake_triage"),
            "pending editor check": self.alone(lambda: self.pending_check(item, retry.EDITED, editors=["writer"]),
                                               "retriage_parked_issue"),
            "waiting re-check": lambda: waiting.recheck(item),
            "re-check of a closed waiter": lambda: self.closed_waiter(item),
            "startup re-check": waiting.recheck_all_waiting,
            "waiters of a target": lambda: waiting.recheck_waiters(REPO, 3),
            "stateless triage": self.alone(lambda: waiting._triage_stateless((REPO, 7)), "dispatch_issue_triage"),
            "enter stateless": lambda: waiting.enter_stateless([(REPO, 7)]),
            "spent timed waits": lambda: waiting.wake_spent_waits(REPO),
            "escalated": lambda: waiting._open_escalated(REPO),
            "depth refusals": waiting.retry_depth_refusals,
            "depends-on migration": lambda: waiting.migrate_issue(REPO, 7, [*states(), f"depends-on:{REPO}#3"]),
            "checklists": lambda: owner_only.post_missing_checklists([REPO]),
            "unjudged items": verify.reevaluate_unjudged_items,
            "stall sweep": lambda: stall.escalate_stalled([REPO]),
            "liveness sweep": lambda: liveness.stuck_waits_and_parks(REPO),
            "post-merge": lambda: poll.run_post_merge(REPO, {"number": 9, "body": "Refs #7",
                                                              "base": {"ref": "main"}}, "test"),
            "release issue": lambda: poll.release_issue(REPO, 7, "test", 9),
            "successful CI run": lambda: self.successful_run("CI"),
            "successful deploy run": lambda: self.successful_run("Deploy"),
        }

    def remembered_planner(self, answered):
        """An epic whose planner a usage limit cut off: it runs nothing, and stays remembered while it is still in the
        state it was cut off in."""
        def ran(name):
            return lambda *a, **kw: self.agents.append(name) or True

        self.gh.labels.append("epic")
        left = set(self.gh.labels) & ({"ready", "waiting", "needs-human"} - {"ready", "needs-human" if answered else ""})
        with patch.object(usage_limit, "holds", return_value=False), \
                patch.object(usage_limit, "remembered_epics", return_value=[(REPO, 7)]), \
                patch.object(usage_limit, "is_answered_epic", return_value=answered), \
                patch.object(usage_limit, "forget_epic") as forget, \
                patch.object(waiting, "clear_waits", ran("cleared waits")), \
                patch.object(budget, "finish_release", ran("finished release")), \
                patch("consumer.epic.dispatch_planner", ran("planner")):
            waiting.resume_unplanned_epics()
        self.assertEqual(forget.call_count, 1 if left else 0)

    def successful_run(self, workflow):
        self.gh.body = f"Workflow: {workflow}\nBranch: main"  # an open failure issue this success is evidence for
        payload = {"action": "completed", "repository": {"full_name": REPO, "default_branch": "main"},
                   "workflow_run": {"conclusion": "success", "name": workflow, "head_branch": "main",
                                    "html_url": "u", "id": 1}}
        with patch("consumer.closure.check_issue_closure", lambda *a, **kw: self.agents.append("closer")), \
                patch("consumer.deploy_watch._run", lambda *a, **kw: self.gh(*a, **kw)):
            return poll.handle_workflow_run_message("s", json.dumps(payload),
                                                    {"x-github-event": {"StringValue": "workflow_run"}})

    def closed_waiter(self, item):
        self.gh.closed = True  # its `waiting` label would be cleared
        return waiting.recheck(item)

    def pending_check(self, item, event, **who):
        entry = SimpleNamespace(intake={"event": event, **who}, spent=False)
        with patch.object(retry, "get", return_value=entry), patch.object(retry, "done"):
            return poll.run_pending_intake(item)

    def leaked(self):
        with patch.object(poll, "in_progress_issue_numbers", return_value=[7]), \
                patch.object(poll, "_holds_claim", return_value=True), \
                patch("consumer.implement.post_comment_on_issue", lambda *a: self.agents.append("comment")):
            poll.recover_leaked_claims()

    def posted(self, *a):
        self.agents.append("checklist")

    def test_no_route_runs_an_agent_or_writes(self):
        for state in (*STATES, NO_STATE):
            for name, route in self.routes().items():
                with self.subTest(route=name, state=state):
                    self.gh = Gh([state, "bug"])
                    self.agents.clear()
                    with patch.object(waiting, "record_from_comments", return_value=dict(RECORD)), \
                            patch.object(verify, "_held_by_no_heading", return_value=True), \
                            patch.object(verify.self_verify, "FLEET_REPO", REPO), \
                            patch.object(owner_only, "_post_missing", self.posted), \
                            patch.object(owner_only, "is_owner_only", return_value=True):
                        waiting.forget_entries()
                        result = route()
                    self.assertEqual(self.agents, [], result)
                    self.assertEqual(self.gh.writes, [], result)
                    if name in ("liveness sweep", "escalated"):
                        self.assertEqual(result, [])


class LabelTriggerTest(Base):
    def setUp(self):
        super().setUp()
        self.gh = Gh([LABEL.lower()])

        def triaged(*a, **kw):
            self.agents.append("triage")
            self.gh.labels.append("ready")
            return "READY"

        p = patch.object(poll, "check_ready_for_triage", triaged)
        p.start()
        self.addCleanup(p.stop)

    def triages(self):
        return self.agents.count("triage")

    def test_a_trusted_authors_labelled_issue_is_triaged(self):
        delivery("opened", [LABEL.lower()], login="writer")
        self.assertEqual(self.triages(), 1)

    def test_a_writer_labelling_a_strangers_issue_triages_it(self):
        delivery("labeled", [LABEL], added=LABEL.upper())
        self.assertEqual(self.triages(), 1)

    def test_a_label_from_someone_without_write_access_does_not(self):
        self.gh.permission = "read"
        delivery("labeled", [LABEL], sender="stranger")
        delivery("opened", [LABEL])
        self.assertEqual(self.triages(), 0)

    def test_opened_and_labeled_run_triage_once_in_either_order(self):
        for order in (("opened", "labeled"), ("labeled", "opened")):
            with self.subTest(order=order):
                self.gh.labels, self.agents[:] = [LABEL], []
                for action in order:
                    delivery(action, [LABEL], login="writer")
                self.assertEqual(self.triages(), 1)

    def test_an_event_while_triage_runs_does_nothing(self):
        from consumer import lease

        with lease.hold(f"intake-{lease.issue_lease(REPO, 7)}"):
            delivery("labeled", [LABEL])
        self.assertEqual(self.triages(), 0)

    def test_an_unread_write_access_is_checked_again_and_then_triages(self):
        permission, self.gh.permission = self.gh.permission, ""
        delivery("labeled", [LABEL])
        self.assertEqual(self.triages(), 0)
        self.gh.permission = permission
        poll.run_pending_intake(Item(REPO, 7))
        self.assertEqual(self.triages(), 1)

    def test_pending_opened_and_labeled_checks_keep_both_people(self):
        author, labeler = {"event": retry.OPENED}, {"event": retry.OPENED, "editors": ["writer"]}
        for old, new in ((author, labeler), (labeler, author)):
            self.assertEqual(retry._merged(old, new), {"event": retry.OPENED, "editors": ["writer"], "author": True})

    def test_unreadable_labels_defer(self):
        def failing(args, *a, **kw):
            if args[:3] == ["gh", "issue", "view"]:
                return subprocess.CompletedProcess(args, 1, "", "HTTP 502")
            return Gh.__call__(broken, args)

        broken = Gh([LABEL])
        self.gh = failing
        for action in ("opened", "labeled"):
            with self.subTest(action=action), self.assertRaises(pool.RecordUnread):
                delivery(action, [LABEL], login="writer")
            pool.clear_deferred()
        self.assertEqual(self.agents, [])
        self.assertEqual(broken.writes, [])


class NoLabelSetTest(Base):
    label = ""

    def test_nothing_is_filtered_and_no_label_is_read(self):
        self.gh = lambda *a, **kw: self.fail("read the labels with no intake label set")
        self.assertIs(intake.may_work_issue(REPO, 7), True)

    def test_opened_triages_an_unlabelled_issue_and_another_label_does_not(self):
        self.gh = Gh([])
        delivery("opened", [], login="writer")
        delivery("labeled", [LABEL])
        self.assertEqual(self.agents.count("triage"), 1)


if __name__ == "__main__":
    unittest.main()
