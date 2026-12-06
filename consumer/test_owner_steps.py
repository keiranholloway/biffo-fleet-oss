"""An owner action waits on the items whose code it depends on, then tells the owner what to do, from what merged."""

import contextlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from consumer import config, epic, no_verdict, owner_only, owner_steps, poll, pool, precondition, waiting
from consumer.decision_options import parse_decision_options
from consumer.owner_comments import OwnerInput
from consumer.decision_reply import is_proposal
from consumer.transition import Item

ITEM = Item("o/r", 8)
OWNER = (
    "This is an owner action with no code to build, so do not dispatch an implementer. The owner runs "
    "`terraform apply`.\n\nLive done when:\n- The status object can be fetched."
)
BODY = f"Part of #4\n\nDepends-on: o/r#7\n\n{OWNER}"
ANSWER = """You need to: add one line to `config.toml` and restart the poller

### Steps
1. Add `dashboard_bucket = "<bucket>"` under `[aws]` in `config.toml`.
2. Restart the poller:
```
systemctl --user restart biffo-fleet
```

### Check
Fetch `fleet-status.json` from the bucket's website address: it returns `paused`.

### Unresolved
- the bucket name | the `example-owner/fleet-dashboard` README

### Not needed
- `terraform apply`: the poller already has the write permission.

VERDICT: OPTIONS
"""
DIFF = 'diff --git a/config.example.toml b/config.example.toml\n+# dashboard_bucket = "my-fleet-dashboard"\n'


def done(stdout="", code=0, stderr=""):
    return subprocess.CompletedProcess([], code, stdout, stderr)


class _GitHub(unittest.TestCase):
    """One fake repo: item #8 (the owner action), its dependency #7, delivered by merged PR #9."""

    def setUp(self):
        self.labels = {"ready"}
        self.state = {7: "open", 8: "open"}
        self.record = None  # item #8's fleet record
        self.comments, self.briefs = [], []
        self.others = []  # comments on #8 that hold() did not post
        self.post_fails = self.read_fails = False
        self.body = BODY
        self.answer = ANSWER
        self.diff_fails = False
        self.during_closer = lambda: None
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.output = Path(tmp.name) / "out" / "agent.json"
        self.output.parent.mkdir()
        self.addCleanup(patch.stopall)
        for target, name, fake in (
            (waiting, "_gh", self.gh),
            (waiting, "find_record", self.find),
            (waiting, "_write_record", self.write),
            (waiting, "transition", self.transition),
            (waiting, "load_enabled_repos", lambda: {"o/r"}),
            (waiting, "current_issue_view", lambda *a: (False, set(self.labels))),
            (waiting, "_ensure_waiting_label", lambda *a: None),
            (waiting, "_is_fleet_repo", lambda *a: False),
            (waiting.extensions, "wait_reason", lambda *a: None),
            (waiting.pool, "submit_background", lambda *a: None),
            (owner_only, "check_issue_closure", self.closer),
            (owner_only, "current_issue_labels", lambda *a: set(self.labels)),
            (owner_only, "post_issue_comment", self.post),
            (owner_only, "fetch_raw_comments", self.read_comments),
            (owner_only, "_default_branch", lambda *a: "main"),
            (owner_only, "apply_route", self.route),
            (owner_steps, "run_bounded", self.agent),
            (owner_steps, "agent_output_path", lambda *a: self.output),
            (owner_steps, "agent_env_for", lambda *a: {}),
            (owner_steps, "cleanup", lambda *a: None),
            (owner_steps, "checkout_pr", lambda *a: Path("/nonexistent/checkout")),
            (owner_steps, "write_dispatch_status", lambda *a: None),
            (owner_steps, "owner_input", lambda *a: OwnerInput([], "")),
        ):
            patch.object(target, name, side_effect=fake).start()

    def post(self, repo, number, body):
        if self.post_fails:
            return False
        self.comments.append(body)
        return True

    def read_comments(self, repo, number):
        if self.read_fails:
            return None
        bot = {"login": "biffo-fleet[bot]", "type": "Bot"}
        return self.others + [{"body": body, "author": bot} for body in self.comments]

    def gh(self, repo, args):
        if args[:2] == ["issue", "list"]:
            rows = [{"number": 8, "title": "Owner configures the bucket", "body": self.body}]
            return done(json.dumps(rows if args[args.index("--label") + 1] in self.labels else []))
        if args[:2] == ["pr", "list"]:
            return done(
                json.dumps(
                    [
                        {"number": 9, "title": "Publish status", "body": "Refs #7. Set the bucket."},
                        {"number": 10, "title": "Unrelated", "body": "mentions 7"},
                    ]
                )
            )
        if args[:2] == ["pr", "diff"]:
            return done(code=1, stderr="boom") if self.diff_fails else done(DIFF)
        if args[0] == "api" and args[1].startswith("repos/o/r/issues/"):
            number = int(args[1].rsplit("/", 1)[1])
            labels = [{"name": n} for n in self.labels] if number == 8 else []
            return done(json.dumps({"state": self.state[number], "labels": labels}))
        return done(json.dumps({}))

    def find(self, item):
        return (1, waiting.parse_record(self.record)) if item.number == 8 and self.record else (None, None)

    def write(self, item, comment_id, targets, reason, **extras):
        self.record = waiting.format_record(targets, reason, **extras)
        return True

    def transition(self, item, state):
        self.labels = {state} if state else set()
        return True

    def route(self, *a):
        self.labels = {"needs-human"}
        return True

    def closer(self, *a, **k):
        self.during_closer()
        return "NOT_CLOSE: left untouched"

    def agent(self, args, **kw):
        self.briefs.append(args[4])
        self.output.write_text(json.dumps({"result": self.answer}))
        return done()

    def hold(self, body=BODY):
        return owner_only.hold("o/r", 8, "Owner configures the bucket", body, "main")


class WaitingTest(_GitHub):
    def test_an_open_dependency_makes_the_item_wait_not_needs_human(self):
        outcome = self.hold()
        self.assertEqual(outcome, "OWNER_ONLY: waiting on o/r#7")
        self.assertEqual(self.labels, {"waiting"})
        record = waiting.parse_record(self.record)
        self.assertEqual(record["targets"], [("o/r", 7)])
        self.assertEqual(record["checks"], [("issue_closed", ("o/r#7",))])
        self.assertEqual((self.comments, self.briefs), ([], []))

    def test_a_wait_recorded_while_the_closer_ran_is_not_overwritten(self):
        def plan_records_its_wait():
            self.record = waiting.format_record([("o/r", 7)], "milestone 3 of #4")
            self.labels = {"waiting"}

        self.during_closer = plan_records_its_wait
        self.hold(f"Part of #4\n\n{OWNER}")
        self.assertEqual(self.labels, {"waiting"})
        self.assertEqual(self.comments, [])

    def test_an_unreadable_dependency_is_not_taken_as_closed(self):
        with patch.object(waiting, "read_target", return_value=waiting.COULD_NOT_READ):
            self.assertEqual(owner_only.open_dependencies([("o/r", 7)]), [("o/r", 7)])


class ChecklistTest(_GitHub):
    def release(self):
        """The dependency closes: the recorded wait releases the item, whose dispatch holds it for the owner."""
        self.hold()
        self.assertEqual(waiting.recheck(ITEM), "still waiting on o/r#7")
        self.state[7] = "closed"
        with patch("consumer.checks.issue_closed", return_value={"ok": True, "evidence": "closed"}):
            self.assertEqual(waiting.recheck(ITEM), "released to ready")
        with (
            patch.object(poll, "_claimed_work", side_effect=lambda *a: contextlib.nullcontext(True)),
            patch.object(poll, "current_issue_labels", side_effect=lambda *a: set(self.labels)),
        ):
            poll.dispatch_issue("o/r", 8, "Owner configures the bucket", BODY, "main")
        self.assertEqual(self.labels, {"needs-human"})
        self.assertEqual(len(self.comments), 1)
        return self.comments[0]

    def test_the_comment_says_what_to_do_with_numbered_steps_and_a_check_from_the_merged_pr(self):
        comment = self.release()
        self.assertEqual(
            comment.splitlines()[0], "**You need to:** add one line to `config.toml` and restart the poller"
        )
        self.assertIn(
            "### Steps\n1. **Look up** the bucket name in the `example-owner/fleet-dashboard` README.\n"
            "2. Add `dashboard_bucket",
            comment,
        )
        self.assertIn("3. Restart the poller:\n   ```\n   systemctl --user restart biffo-fleet\n   ```", comment)
        self.assertIn("### Check that it is done\nFetch `fleet-status.json`", comment)
        self.assertIn("`terraform apply`: the poller already has the write permission.", comment)
        self.assertIn("Worked out from what merged: o/r#9.", comment)
        self.assertNotIn("needs your decision", comment)
        brief = self.briefs[0]
        self.assertIn("merged PR o/r#9 (for o/r#7)", brief)
        self.assertIn('+# dashboard_bucket = "my-fleet-dashboard"', brief)
        self.assertNotIn("o/r#10", brief)
        self.assertEqual(len(parse_decision_options(comment).options), 2)
        bot = {"login": "biffo-fleet[bot]", "type": "Bot"}
        self.assertTrue(is_proposal({"body": comment, "author": bot, "user": bot}, "biffo-fleet[bot]"))

    def test_an_unreadable_change_is_a_look_up_step(self):
        self.diff_fails = True
        self.assertIn("**Look up** the changes in o/r#9 in https://github.com/o/r/pull/9/files.", self.release())

    def test_with_no_usable_answer_every_unknown_is_still_a_look_up_step(self):
        self.answer = "I could not tell.\n\nVERDICT: OPTIONS"
        comment = self.release()
        self.assertTrue(comment.startswith("**You need to:** carry out this item's action by hand"))
        self.assertIn("1. **Look up** the exact files, keys, values and commands this action needs in o/r#9", comment)
        self.assertIn("2. Carry out the action", comment)
        self.assertIn("### Check that it is done", comment)

    def test_a_decider_without_a_verdict_twice_leaves_the_item_waiting_and_asks_nothing(self):
        self.answer = "I could not tell."
        self.state[7] = "closed"
        with patch.object(
            no_verdict,
            "after_no_verdict",
            side_effect=[no_verdict.Routed(no_verdict.RETRY, ""), no_verdict.Routed(no_verdict.WAIT, "waiting")],
        ) as routed:
            outcome = self.hold()
        self.assertTrue(outcome.startswith(f"OWNER_ONLY: {no_verdict.WAITING_PREFIX}"), outcome)
        self.assertEqual([c.args[2] for c in routed.call_args_list], [no_verdict.NO_VERDICT_LINE] * 2)
        self.assertEqual((len(self.briefs), self.comments, self.labels), (2, [], {"ready"}))

    def test_a_no_verdict_gap_the_item_waited_on_is_not_read_as_merged_work(self):
        self.state[7] = "closed"
        gap = ("o/fleet", 99)
        with (
            patch.object(no_verdict, "gap_targets", return_value={gap}),
            patch.object(owner_steps, "merged_work", return_value=("", [], [])) as merged,
        ):
            owner_steps.work_out(ITEM, "t", BODY, "main", [("o/r", 7), gap])
        merged.assert_called_once_with([("o/r", 7)])

    def test_an_unresolved_value_without_a_place_is_not_left_out(self):
        listed = owner_steps.parse_checklist(ANSWER.replace(" | the `example-owner/fleet-dashboard` README", ""))
        self.assertIn("**Look up** the bucket name in the item and the merged PRs", owner_steps.render(listed, []))

    def test_a_queue_name_that_looks_like_a_checkout_does_not_lose_the_checklist(self):
        self.answer = ANSWER.replace(
            "- `terraform apply`", "- The poller reads `biffo-fleet-v2-prosecutor-events`.\n- `terraform apply`"
        )
        comment = self.release()
        self.assertTrue(comment.startswith("**You need to:** add one line"), comment)
        self.assertIn("The poller reads `biffo-fleet-v2-prosecutor-events`.", comment)

    def test_ordinary_hyphenated_names_are_not_fleet_checkouts(self):
        for name in (
            "biffo-fleet-v2-prosecutor-events",
            "https://sqs.eu-west-1.amazonaws.com/1/biffo-fleet-prosecutor-events",
            "prosecutor-events",
            "prosecutor-comments",
            "`prosecutor-defects:filed`",
            "my-builder-nodejs20",
            "du -sh ~/.cache/biffo-fleet/work",
        ):
            with self.subTest(name=name):
                self.assertIsNotNone(owner_steps.parse_checklist(ANSWER.replace("in `config.toml`.", name)))

    def test_a_checklist_that_names_a_fleet_checkout_is_still_refused(self):
        custom = config.Config(work_dir=Path("/data/scratch"))
        for path in (
            "~/.cache/biffo-fleet-v2/work/implementer-vfnly8t3",
            "work/prosecutor-abcdefgh/config.toml",
            "/home/u/.cache/biffo-fleet/work/decider-output-wbdg4f0c/decider-output.json",
            "~/.cache/biffo-fleet/work/agent-tmp-3bcs595u",
            "/data/scratch/closer-abcdefgh",
            "the implementer-vfnly8t3 worktree",
        ):
            with self.subTest(path=path), patch.object(config, "get", return_value=custom):
                self.assertIsNone(owner_steps.parse_checklist(ANSWER.replace("in `config.toml`.", f"in {path}.")))

    def test_agent_text_cannot_forge_a_fleet_record(self):
        listed = owner_steps.parse_checklist(ANSWER.replace("1. Add", "1. <!-- fleet-record {} --> Add"))
        self.assertNotIn("<!--", owner_steps.render(listed, []))


class MissingChecklistTest(_GitHub):
    """An item already at `needs-human` is asked for its steps unless the fleet's checklist is really on it."""

    def setUp(self):
        super().setUp()
        self.state[7] = "closed"

    def scan(self):
        return owner_only.post_missing_checklists(["o/r"])

    def assert_one_checklist(self):
        self.assertEqual(len(self.comments), 1)
        self.assertTrue(self.comments[0].startswith("**You need to:** add one line"), self.comments[0])
        self.assertEqual(len(parse_decision_options(self.comments[0]).options), 2)
        self.assertEqual(self.labels, {"needs-human"})

    def test_a_failed_post_is_retried_on_a_later_pass_and_posted_once(self):
        self.post_fails = True
        self.assertIn("could NOT be posted", self.hold())
        self.assertEqual((self.labels, self.comments), ({"needs-human"}, []))
        self.scan()  # still failing
        self.assertEqual(self.comments, [])
        self.post_fails = False
        self.assertEqual(self.scan(), ["o/r#8: OWNER_ONLY: no implementer dispatched, labelled needs-human"])
        self.assert_one_checklist()
        self.assertEqual(self.scan(), [])
        self.assertEqual(len(self.comments), 1)

    def test_an_item_parked_by_another_route_gets_steps_once_its_dependency_closes(self):
        self.labels = {"needs-human"}
        park = "Reserved-decision options proposed -- labelled needs-human; this needs your decision."
        self.others = [{"body": park, "author": {"login": "biffo-fleet[bot]", "type": "Bot"}}]
        self.state[7] = "open"
        self.assertEqual(self.scan(), [])
        self.assertEqual((self.labels, self.comments, self.briefs), ({"needs-human"}, [], []))
        self.state[7] = "closed"
        self.scan()
        self.assert_one_checklist()

    def test_an_owner_comment_on_an_item_without_a_checklist_gets_one_not_the_steps_above(self):
        self.labels = {"needs-human"}
        self.hold()
        self.assert_one_checklist()
        self.assertIn("stays needs-human", self.hold())
        self.assertTrue(self.comments[1].startswith("**You need to:** finish the steps above"))

    def reroute(self, comments):
        """The startup re-route over item #8 carrying `comments`: what reached reroute_item()."""
        rows = [{"number": 8, "comments": comments}]
        with (
            patch.object(precondition, "with_comments", side_effect=lambda repo, listed: rows if listed else []),
            patch.object(waiting, "_gh_json", side_effect=lambda r, a: rows if a[0] == "issue" else []),
            patch.object(precondition, "reroute_item", return_value="re-routed") as rerouted,
        ):
            precondition.reroute_needs_human(["o/r"])
        return rerouted.call_count

    def test_a_recheck_note_does_not_hide_the_standing_question_from_the_re_router(self):
        self.labels = {"needs-human"}
        self.hold()
        self.hold()
        self.hold()
        bot = {"login": "biffo-fleet[bot]", "type": "Bot"}
        ask, note, again = [{"body": body, "author": bot} for body in self.comments]
        owner = {"body": "Done.", "author": {"login": "someone", "type": "User"}, "authorAssociation": "OWNER"}
        old_note = {"body": note["body"].split("\n\n", 1)[1], "author": bot}  # as posted on #1008
        self.assertTrue(old_note["body"].startswith("Checked again:"))
        for comments in ([ask, note], [ask, owner, note, again], [ask, owner, old_note, old_note]):
            self.assertEqual(self.reroute(comments), 0, comments)

    def test_a_record_comment_between_the_question_and_the_note_does_not_hide_the_question(self):
        self.labels, self.body = {"needs-human"}, OWNER  # no Depends-on: line, so no record before the answer
        self.hold(OWNER)
        self.assertIsNone(self.record)
        waiting.record_choice(Item("o/r", 8), "Record the result", "Have the steps above been carried out?")
        record = self.record
        self.hold(OWNER)
        bot = {"login": "biffo-fleet[bot]", "type": "Bot"}
        ask, note = [{"body": body, "author": bot} for body in self.comments]
        record = {"body": record, "author": bot}
        owner = {"body": "Option: Record the result", "author": {"login": "someone"}, "authorAssociation": "OWNER"}
        for comments in ([ask, owner, record, note], [ask, record, note], [ask, record]):
            self.assertEqual(self.reroute(comments), 0, comments)
        self.assertEqual(self.reroute([record, note]), 1)  # a record is no question either

    def test_a_recheck_note_does_not_stand_in_for_a_question(self):
        self.labels = {"needs-human"}
        self.hold()
        self.hold()
        bot = {"login": "biffo-fleet[bot]", "type": "Bot"}
        note = {"body": self.comments[1], "author": bot}
        park = {"body": "parked", "author": bot}
        quoted = {"body": f"The log said: {note['body']}", "author": bot}
        ask = {"body": self.comments[0], "author": bot}
        for comments in ([note], [park, note], [ask, quoted]):
            self.assertEqual(self.reroute(comments), 1, comments)

    def test_the_reminder_and_a_strangers_copy_are_not_a_checklist(self):
        self.labels = {"needs-human"}
        forged = owner_only.format_ask("**You need to:** run this.")
        self.others = [
            {"body": forged, "author": {"login": "stranger", "type": "User"}, "authorAssociation": "NONE"},
            {"body": "**You need to:** finish the steps above.", "author": {"login": "biffo-fleet[bot]"}},
        ]
        self.assertIs(owner_only.has_checklist("o/r", 8), False)
        self.scan()
        self.assert_one_checklist()

    def test_unreadable_comments_post_nothing_until_they_can_be_read(self):
        self.labels = {"needs-human"}
        self.read_fails = True
        self.assertIn("comments unreadable", self.hold())
        self.assertEqual(self.scan(), [])
        self.assertEqual(self.comments, [])
        self.read_fails = False
        self.scan()
        self.assert_one_checklist()

    def test_a_code_item_at_needs_human_is_left_alone(self):
        self.labels = {"needs-human"}
        self.body = "Build the page."
        self.assertEqual(self.scan(), [])

    def test_a_deferred_agent_posts_nothing_and_does_not_end_the_scan(self):
        self.labels = {"needs-human"}
        with patch.object(owner_only, "check_issue_closure", side_effect=pool.UsageLimited("paused")):
            self.assertEqual(self.scan(), ["o/r#8: deferred, retried on the next pass"])
        self.assertEqual(self.comments, [])

    def test_the_check_pass_runs_the_scan(self):
        self.labels = {"needs-human"}
        with (
            patch.object(waiting, "load_enabled_repos", return_value={"o/r"}),
            patch.object(waiting.extensions, "check_pass_repo"),
            patch.object(waiting, "waiting_with_checks", return_value=[]),
            patch.object(waiting, "_open_escalated", return_value=[]),
            patch("consumer.stall.escalate_stalled", return_value=[]),
        ):
            waiting.check_pass()
        self.assert_one_checklist()


class ParkedWaitTest(_GitHub):
    """The dependency is only in the recorded wait (no `Depends-on:` line), and the wait is parked."""

    def setUp(self):
        super().setUp()
        self.body = f"Part of #4\n\n{OWNER}"

    def park(self, targets, ref="o/r#7"):
        self.labels = {"waiting"}
        self.record = waiting.format_record(
            targets, "milestone 3 of #4", checks=[("issue_closed", (ref,))], unknown={"since": 1, "error": "x"}
        )
        with (
            # open but counted as met (its PR merged, its post-merge step pending): only the check holds the wait
            patch.object(waiting, "is_met", return_value=True),
            patch("consumer.checks.issue_closed", return_value={"ok": False, "evidence": "error: unreadable"}),
            patch("consumer.escalate.transition", self.transition),
            patch("consumer.escalate._post", return_value=True),
        ):
            self.assertEqual(waiting.recheck(ITEM), "needs-human: a check could not be evaluated")
        self.assertEqual(self.labels, {"needs-human"})

    def scan(self):
        return owner_only.post_missing_checklists(["o/r"])

    def assert_asked_only_after_the_dependency_closes(self):
        self.assertEqual(self.scan(), [])
        self.assertEqual((self.comments, self.briefs), ([], []))
        self.state[7] = "closed"
        self.scan()
        self.assertEqual(len(self.comments), 1)
        self.assertIn("Worked out from what merged: o/r#9.", self.comments[0])
        self.assertIn("dashboard_bucket", self.briefs[0])

    def test_the_checklist_waits_for_the_dependency_and_is_built_from_what_merged(self):
        self.park([("o/r", 7)])
        record = waiting.parse_record(self.record)
        self.assertEqual((record["targets"], record.get("checks")), ([], None))
        self.assertEqual(owner_only.dependencies(ITEM, self.body), [("o/r", 7)])
        self.assert_asked_only_after_the_dependency_closes()

    def test_a_dependency_recorded_only_as_an_issue_closed_check_is_kept(self):
        self.park([])
        self.assertEqual(owner_only.dependencies(ITEM, self.body), [("o/r", 7)])
        self.assert_asked_only_after_the_dependency_closes()

    def test_an_owner_answer_to_the_park_does_not_lose_the_dependency(self):
        self.park([("o/r", 7)])
        self.assertTrue(waiting.clear_waits(ITEM))
        self.assertEqual(self.hold(self.body), "OWNER_ONLY: waiting on o/r#7")
        self.assertEqual((self.comments, self.briefs), ([], []))

    def test_an_owner_answer_to_a_standing_wait_does_not_lose_the_dependency(self):
        # an item still `waiting`, or at `needs-human` by a route that keeps the conditions
        for label in ("waiting", "needs-human"):
            for targets, ref in (([("o/r", 7)], "o/r#7"), ([("o/r", 7)], None), ([], "o/r#7")):
                with self.subTest(label=label, targets=targets, check=ref):
                    self.labels, self.state[7] = {label}, "open"
                    checks = [("issue_closed", (ref,))] if ref else []
                    self.record = waiting.format_record(targets, "milestone 3 of #4", checks=checks)
                    self.assertTrue(waiting.clear_waits(ITEM))
                    record = waiting.parse_record(self.record)
                    self.assertEqual((record["targets"], record.get("checks")), ([], None))
                    self.assertEqual(owner_only.dependencies(ITEM, self.body), [("o/r", 7)])
                    self.assertEqual(self.hold(self.body), "OWNER_ONLY: waiting on o/r#7")
                    self.assertEqual((self.comments, self.briefs), ([], []))


class OperatorSetupTest(unittest.TestCase):
    def test_key_names_are_given_and_values_never(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.toml"
            path.write_text('[aws]\ningress_url = "https://secret.invalid/hook"\n')
            with patch.object(owner_steps.config, "config_path", return_value=path):
                setup = owner_steps.operator_setup()
        self.assertIn("[aws] sets: ingress_url", setup)
        self.assertNotIn("secret.invalid", setup)


class MilestoneTest(unittest.TestCase):
    PLAN = (("Publish", "Build it."), ("Owner configures", OWNER), ("Show it", "Build the page."))

    def create(self, dependencies=None):
        numbers = iter((7, 8, 9))
        bodies = []

        def run(args, env=None, **kw):
            bodies.append(args[args.index("--body") + 1])
            return done(f"https://github.com/o/r/issues/{next(numbers)}\n")

        with (
            patch.object(epic, "_run", side_effect=run),
            patch.object(epic, "env_for", return_value={}),
            patch.object(owner_only, "wait_for_dependencies") as owner_wait,
            patch.object(waiting, "wait_on") as wait,
        ):
            epic.create_milestone_issues("o/r", 4, list(self.PLAN), dependencies)
        return bodies, owner_wait, wait

    def test_an_owner_milestone_is_filed_with_and_waits_on_the_code_before_it(self):
        bodies, owner_wait, wait = self.create()
        self.assertTrue(bodies[1].startswith("Part of #4\n\nDepends-on: o/r#7\n\n"), bodies[1])
        self.assertTrue(owner_only.is_owner_only(bodies[1]))
        owner_wait.assert_called_once_with(Item("o/r", 8), [("o/r", 7)])
        wait.assert_not_called()

    def test_declared_dependencies_of_code_milestones_are_unchanged(self):
        bodies, _, wait = self.create({3: [2]})
        self.assertEqual(bodies[2], "Part of #4\n\nBuild the page.")
        wait.assert_called_once_with(Item("o/r", 9), ["o/r#8"], "milestone 3 of #4")


if __name__ == "__main__":
    unittest.main()
