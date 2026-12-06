"""A failed permission lookup is "could not read", never "no write access": the intake of an opened issue and the
re-triage after a body edit are checked again through the one retry path (consumer/retry.py), a restart included."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import unittest

from consumer import lease, poll, pool, reads, retry, waiting
from consumer.capability_gap import FLEET_REPO
from consumer.test_retry import GAP, ITEM, REPO, Base, ok

OWNER = "maintainer1"
UNREAD = (1, "", "gh: Bad Gateway (HTTP 502)")


def says(permission):
    return (0, permission + "\n", "")


class IntakeBase(Base):
    def setUp(self):
        super().setUp()
        fake = self.fake
        fake.records = {}
        fake.labels = {(REPO, 1): set()}
        gh = fake.gh

        def with_author(repo, args):
            result = gh(repo, args)
            if args[:1] == ["api"] and args[1].endswith("/issues/1"):
                data = json.loads(result.stdout)
                return ok({**data, "user": {"login": OWNER, "type": "User"}})
            return result

        self.patched("consumer.waiting._gh", new=with_author)
        self.lookups: list[str] = []
        self.answers: dict[str, list] = {}  # login -> results in turn; the last one repeats
        real_run = subprocess.run

        def run(args, *a, **kw):
            if args[:2] == ["gh", "api"] and "/collaborators/" in args[2]:
                login = args[2].split("/")[4]
                self.lookups.append(login)
                queue = self.answers[login]
                return subprocess.CompletedProcess(args, *(queue.pop(0) if len(queue) > 1 else queue[0]))
            return real_run(args, *a, **kw)

        self.patched("subprocess.run", new=run)
        self.patched("consumer.poll.env_for", return_value={})
        self.patched("consumer.poll.verify", return_value=True)
        self.patched("consumer.poll.load_enabled_repos", return_value=[REPO])
        self.triage = self.patched("consumer.poll.dispatch_issue_triage", return_value="READY")
        self.retriage = self.patched("consumer.poll.retriage_parked_issue", return_value="READY")

    def deliver(self, action, sender=OWNER, **extra):
        issue = {
            "number": 1,
            "title": "t",
            "body": "b",
            "user": {"login": OWNER, "type": "User"},
            "labels": [{"name": n} for n in self.fake.labels[(REPO, 1)]],
        }
        payload = {
            "action": action,
            "issue": issue,
            "repository": {"full_name": REPO, "default_branch": "main"},
            "sender": {"login": sender, "type": "User"},
            **extra,
        }
        attributes = {"x-github-event": {"StringValue": "issues"}}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            poll.handle_issue_message("s", json.dumps(payload), attributes)
        return out.getvalue()

    def edit(self, sender=OWNER):
        return self.deliver("edited", sender, changes={"body": {"from": "a"}})


class OpenedTest(IntakeBase):
    def test_a_lookup_that_fails_once_and_then_succeeds_is_triaged(self):
        self.answers[OWNER] = [UNREAD, says("admin")]
        self.deliver("opened")
        self.triage.assert_called_once()
        self.assertIsNone(retry.get(ITEM))

    def test_a_lookup_that_fails_three_times_leaves_the_issue_for_a_retry(self):
        self.answers[OWNER] = [UNREAD] * reads.TRIES + [says("write")]
        log = self.deliver("opened")
        self.assertEqual(len(self.lookups), reads.TRIES)
        self.assertNotIn("no write access", log)
        self.assertIn(f"reader=poll.is_repo_maintainer item={REPO} user={OWNER} gh_exit=1", log)
        self.triage.assert_not_called()
        self.assertEqual(retry.get(ITEM).failures, 1)
        waiting.check_pass()
        self.triage.assert_called_once()
        self.assertIsNone(retry.get(ITEM))
        self.assert_never_a_persons()

    def test_the_pending_check_survives_a_restart(self):
        self.answers[OWNER] = [UNREAD]
        self.deliver("opened")
        retry.restart()
        self.assertEqual(retry.get(ITEM).failures, 1)
        self.answers[OWNER] = [says("maintain")]
        waiting.check_pass()
        self.triage.assert_called_once()
        retry.restart()
        self.assertIsNone(retry.get(ITEM))  # answered: not saved any more

    def test_past_the_cap_it_waits_on_the_fleet_gap_and_is_triaged_once_that_closes(self):
        self.answers[OWNER] = [UNREAD]
        self.deliver("opened")
        for _ in range(retry.cap()):
            retry.restart()  # the count is kept too
            waiting.check_pass()
        self.assertEqual(len(self.fake.filed), 1)
        self.assertIsNone(retry.get(ITEM))
        rec = self.fake.record()
        self.assertEqual((rec["targets"], rec["reason"]), ([(FLEET_REPO, GAP)], waiting.OPENED_RETRY_REASON))
        self.assertEqual(self.fake.labels[(REPO, 1)], {"waiting"})
        self.triage.assert_not_called()
        self.assert_never_a_persons()
        # The gap closes while the lookup still fails: pending again, and saved.
        self.fake.states[(FLEET_REPO, GAP)] = "closed"
        waiting.recheck(ITEM)
        retry.restart()
        self.assertEqual(retry.get(ITEM).intake, {"event": retry.OPENED})
        self.assertEqual(self.fake.labels[(REPO, 1)], set())
        self.answers[OWNER] = [says("admin")]
        waiting.check_pass()
        self.triage.assert_called_once()
        self.assertIsNone(retry.get(ITEM))
        self.assert_never_a_persons()

    def test_a_restart_after_the_ended_gap_wait_was_dropped_does_not_refuse_it(self):
        self.fake.records[(REPO, 1)] = waiting.format_record([], waiting.OPENED_RETRY_REASON)
        self.fake.labels[(REPO, 1)] = {"waiting"}
        self.patched("consumer.transition._labels_of", return_value=["waiting"])
        self.patched("consumer.waiting._open_waiting", side_effect=lambda r: [(1, [])] if r == REPO else [])
        self.answers[OWNER] = [says("admin")]
        waiting.recheck_all_waiting()
        self.triage.assert_called_once()
        self.assert_never_a_persons()

    def test_no_write_access_is_still_refused(self):
        for answer in (says("read"), says("none"), (1, "", f"gh: {OWNER} is not a user (HTTP 404)")):
            with self.subTest(answer=answer):
                self.lookups.clear()
                self.answers[OWNER] = [answer]
                self.assertIn("no write access", self.deliver("opened"))
                self.assertEqual(len(self.lookups), 1)
                self.assertIsNone(retry.get(ITEM))
        self.triage.assert_not_called()

    def test_a_retried_check_that_answers_no_is_refused(self):
        self.answers[OWNER] = [UNREAD] * reads.TRIES + [says("read")]
        self.deliver("opened")
        waiting.check_pass()
        self.triage.assert_not_called()
        self.assertIsNone(retry.get(ITEM))

    def test_an_issue_that_got_a_state_meanwhile_is_not_triaged_again(self):
        self.answers[OWNER] = [UNREAD]
        self.deliver("opened")
        self.fake.labels[(REPO, 1)] = {"ready"}
        waiting.check_pass()
        self.triage.assert_not_called()
        self.assertIsNone(retry.get(ITEM))

    def test_a_deferred_triage_keeps_the_pending_check(self):
        self.answers[OWNER] = [UNREAD] * reads.TRIES + [says("admin")]
        self.deliver("opened")
        self.triage.side_effect = pool.UsageLimited("paused")
        waiting.check_pass()
        retry.restart()
        self.assertIsNotNone(retry.get(ITEM))
        self.triage.side_effect = None
        waiting.check_pass()
        self.assertIsNone(retry.get(ITEM))

    def test_a_stateless_blocker_whose_author_check_fails_is_saved_for_a_retry(self):
        self.answers[OWNER] = [UNREAD]
        self.assertIn("retried", waiting._triage_stateless((REPO, 1)))
        retry.restart()
        self.answers[OWNER] = [says("admin")]
        waiting.check_pass()
        self.triage.assert_called_once()
        self.assertIsNone(retry.get(ITEM))

    def test_no_token_for_the_owner_is_could_not_read(self):
        self.patched("consumer.poll.env_for", side_effect=RuntimeError("mint failed"))
        self.assertIs(poll.is_repo_maintainer(REPO, OWNER), reads.COULD_NOT_READ)

    def test_an_unreadable_saved_file_does_not_stop_the_retry_path(self):
        path = lease.state_dir() / retry.INTAKE_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json")
        retry.restart()
        self.assertIsNone(retry.get(ITEM))


class EditedTest(IntakeBase):
    def setUp(self):
        super().setUp()
        self.fake.labels[(REPO, 1)] = {"needs-human"}

    def test_a_maintainers_edit_with_a_failing_lookup_is_retried(self):
        self.answers[OWNER] = [UNREAD] * reads.TRIES + [says("admin")]
        self.assertNotIn("no write access", self.edit())
        self.retriage.assert_not_called()
        retry.restart()
        waiting.check_pass()
        self.retriage.assert_called_once()
        self.triage.assert_not_called()
        self.assertIsNone(retry.get(ITEM))
        self.assert_never_a_persons()

    def test_an_editor_without_write_access_is_still_not_triaged(self):
        for answers in ([says("read")], [UNREAD] * reads.TRIES + [says("read")]):
            with self.subTest(answers=len(answers)):
                self.answers[OWNER] = list(answers)
                self.edit()
                waiting.check_pass()
                self.retriage.assert_not_called()
                self.assertIsNone(retry.get(ITEM))
        self.assertEqual(self.fake.transitions, [])

    def test_a_second_unchecked_edit_does_not_lose_the_maintainers(self):
        self.answers = {OWNER: [UNREAD], "other": [UNREAD]}
        self.edit()
        self.edit("other")
        self.answers = {OWNER: [says("admin")], "other": [says("read")]}
        waiting.check_pass()
        self.retriage.assert_called_once()

    def test_a_later_edit_that_is_checked_ends_the_pending_one(self):
        self.answers[OWNER] = [UNREAD] * reads.TRIES + [says("admin")]
        self.edit()
        self.edit()
        waiting.check_pass()
        self.retriage.assert_called_once()

    def test_an_event_recheck_runs_the_pending_check_rather_than_forgetting_it(self):
        self.answers[OWNER] = [UNREAD]
        self.edit()
        waiting.recheck(ITEM)
        self.assertEqual(retry.get(ITEM).failures, 2)

    def test_past_the_cap_the_gap_names_it_and_it_is_checked_again_once_that_closes(self):
        self.answers[OWNER] = [UNREAD]
        self.edit()
        for _ in range(retry.cap() + 2):
            retry.restart()
            waiting.check_pass()
        self.assertTrue(retry.get(ITEM).spent)
        self.assertEqual([i for _, _, i in self.fake.filed], ["o/r#1"])
        self.assertEqual(len(self.lookups), reads.TRIES * (retry.cap() + 1))
        waiting.recheck(ITEM)  # an event meanwhile neither runs nor forgets it
        self.assertTrue(retry.get(ITEM).spent)
        self.assertEqual(([t for t in self.fake.transitions if t[:2] == (REPO, 1)], self.fake.writes), ([], []))
        self.assert_never_a_persons()
        self.answers[OWNER] = [says("admin")]
        self.fake.states[(FLEET_REPO, GAP)] = "closed"
        waiting.check_pass()
        self.retriage.assert_called_once()
        self.assertIsNone(retry.get(ITEM))


if __name__ == "__main__":
    unittest.main()
