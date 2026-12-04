"""A Claude usage limit is a fleet-wide pause, not a result (consumer/usage_limit.py, ADR-0020 Amendment 2 B7).

On 2026-12-03 the limit ended every agent run at once and the fleet read each as failed work: CAPABILITY issues,
`needs-human` parks and spent budgets that only the passing of time could clear."""
import json
import os
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from consumer import (
    budget,
    build,
    closure,
    decision,
    dispatch,
    epic,
    escalate,
    implement,
    loop_breaker,
    poll,
    pool,
    rebase,
    triage,
    usage_limit,
    verify,
    waiting,
)
from consumer.decide import ACTION_FIX
from consumer.decision_options import parse_decision_options
from consumer.routes import CLOSED
from consumer.test_budget import FakeComments
from consumer.transition import Item

R, N = "o/r", 7
MESSAGE = "You've hit your 5-hour limit · resets 8:50pm (Europe/London)"
SHA = "a" * 40


def utc(*parts):
    return datetime(*parts, tzinfo=UTC)


def result_json(result, is_error=True, **extra):
    return json.dumps({"type": "result", "subtype": "success", "is_error": is_error, "result": result, **extra})


class StateDir(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        env = patch.dict(os.environ, {"FLEET_STATE_DIR": str(self.dir / "state")})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(pool.clear_deferred)
        self.addCleanup(loop_breaker.reset)
        pool.clear_deferred()

    def patched(self, target, **kw):
        p = patch(target, **kw)
        mock = p.start()
        self.addCleanup(p.stop)
        return mock

    def pause(self, reset_in=timedelta(hours=1), now=None):
        now = now or datetime.now(UTC)
        with patch("consumer.usage_limit.ask_owner_if_due"):
            usage_limit.record_hit(usage_limit.Limit(MESSAGE, now + reset_in), now)


# ------------------------------------------------------------------ recognising it

class DetectTest(unittest.TestCase):
    NOW = utc(2026, 12, 3, 18, 30)

    def test_the_cli_limit_message_in_the_result_or_the_output(self):
        for output in (result_json(MESSAGE), result_json(MESSAGE, is_error=False), MESSAGE + "\n",
                       "a warning\n" + result_json(MESSAGE), "You've hit your weekly limit · resets Dec 8, 9am (UTC)"):
            with self.subTest(output=output):
                self.assertIsNotNone(usage_limit.detect(output, self.NOW))
        self.assertEqual(usage_limit.detect(result_json(MESSAGE), self.NOW).reset_at, utc(2026, 12, 3, 20, 50))

    def test_the_apis_rate_limit_and_overloaded_errors(self):
        for output in (
                result_json('API Error: 529 {"type":"error","error":{"type":"overloaded_error"}}'),
                result_json('API Error: 429 {"type":"error","error":{"type":"rate_limit_error"}}'),
                result_json("API Error: Overloaded", is_error=False),
                result_json("something went wrong", api_error_status=429),
                "API Error: 529 Overloaded"):
            with self.subTest(output=output):
                found = usage_limit.detect(output, self.NOW)
                self.assertIsNotNone(found)
                self.assertIsNone(found.reset_at)

    def test_an_agent_quoting_the_message_is_not_a_limit(self):
        quoted = f"I implemented the pause. The CLI says:\n\n{MESSAGE}\n\nand rate_limit_error.\n\nVERDICT: DONE"
        for output in (result_json(quoted, is_error=False), result_json(f"{MESSAGE}\nVERDICT: DONE", is_error=False),
                       result_json("API Error: 500 internal"), result_json("", subtype="error_max_turns"), "",
                       "Traceback: boom"):
            with self.subTest(output=output):
                self.assertIsNone(usage_limit.detect(output, self.NOW))


class ResetTimeTest(unittest.TestCase):
    def test_before_and_after_midnight(self):
        self.assertEqual(usage_limit.reset_time(MESSAGE, utc(2026, 12, 3, 18, 30)), utc(2026, 12, 3, 20, 50))
        # 23:00: tonight's 8:50pm has gone, so it is tomorrow's
        self.assertEqual(usage_limit.reset_time(MESSAGE, utc(2026, 12, 3, 23, 0)), utc(2026, 12, 4, 20, 50))
        self.assertEqual(usage_limit.reset_time("resets 1am (Europe/London)", utc(2026, 12, 3, 23, 0)),
                         utc(2026, 12, 4, 1, 0))
        # past midnight in London, still the day before in UTC
        self.assertEqual(usage_limit.reset_time(MESSAGE, utc(2026, 6, 3, 23, 30)), utc(2026, 6, 4, 19, 50))

    def test_across_a_clock_change(self):
        # 2026-10-25 02:00 BST goes back to 01:00 GMT: 8:50pm the next evening is GMT
        self.assertEqual(usage_limit.reset_time(MESSAGE, utc(2026, 10, 24, 22, 0)), utc(2026, 10, 25, 20, 50))
        # 2026-03-29 01:00 GMT goes forward to BST
        self.assertEqual(usage_limit.reset_time(MESSAGE, utc(2026, 3, 28, 22, 0)), utc(2026, 3, 29, 19, 50))
        # 1:30am happens twice on the night the clocks go back: after the first, the second is next
        self.assertEqual(usage_limit.reset_time("resets 1:30am (Europe/London)", utc(2026, 10, 25, 0, 50)),
                         utc(2026, 10, 25, 1, 30))

    def test_a_time_just_passed_is_not_tomorrows(self):
        now = utc(2026, 12, 3, 20, 50, 30)
        self.assertEqual(usage_limit.reset_time(MESSAGE, now), now)

    def test_a_dated_reset(self):
        self.assertEqual(usage_limit.reset_time("resets Dec 8 at 9am (Europe/London)", utc(2026, 12, 3, 18, 0)),
                         utc(2026, 12, 8, 9, 0))

    def test_thirty_minutes_when_no_time_is_given(self):
        for text in ("You've hit your usage limit", "resets soon", "resets 8:50pm (Mars/Olympus)"):
            self.assertIsNone(usage_limit.reset_time(text, utc(2026, 12, 3, 18, 0)))


class FallbackTest(StateDir):
    def test_no_time_pauses_for_thirty_minutes(self):
        now = utc(2026, 12, 3, 18, 30)
        usage_limit.record_hit(usage_limit.detect("You've hit your usage limit", now), now)
        self.assertEqual(usage_limit.resumes_at(), now + timedelta(minutes=32))


# ------------------------------------------------------------------ the pause

class PauseTest(StateDir):
    def setUp(self):
        super().setUp()
        self.patched("consumer.usage_limit.ask_owner_if_due")  # these run on the real clock: a long pause would ask
        self.patched("consumer.tmp_hygiene.guard_dispatch", return_value=True)
        self.dispatcher = pool.Dispatcher(2)
        self.addCleanup(self.dispatcher.drain)
        previous = pool.get_dispatcher()
        pool.set_dispatcher(self.dispatcher)
        self.addCleanup(pool.set_dispatcher, previous)

    def run_agent(self, output):
        started = []

        def fake(args, cwd, env, timeout):
            started.append(args[3])
            Path(args[5]).write_text(output)
            return subprocess.CompletedProcess(args, 0, "", "")

        args = ["python", "-m", "consumer.runner", "triage", "brief", str(self.dir / "out.json"), str(self.dir)]
        with patch("consumer.dispatch._run_bounded", side_effect=fake):
            try:
                dispatch.run_bounded(args, env={})
            except pool.AgentDeferred as e:
                return started, e
        return started, None

    def test_acquire_agent_defers_without_starting_one_and_starts_it_after_the_reset(self):
        self.pause(timedelta(hours=1))
        started, deferred = self.run_agent(result_json("fine", is_error=False))
        self.assertEqual(started, [])
        self.assertIsInstance(deferred, pool.UsageLimited)
        self.assertEqual(self.dispatcher.agents_running, 0)
        later = datetime.now(UTC) + timedelta(hours=1, minutes=3)
        with patch("consumer.usage_limit._now", return_value=later):
            started, deferred = self.run_agent(result_json("fine\nVERDICT: READY", is_error=False))
        self.assertEqual((started, deferred), (["triage"], None))

    def test_the_run_that_hits_it_sets_one_pause_and_the_next_does_not_start(self):
        started, deferred = self.run_agent(result_json(MESSAGE))
        self.assertEqual(started, ["triage"])
        self.assertIsInstance(deferred, pool.UsageLimited)
        self.assertTrue(usage_limit.holds())
        self.assertEqual(self.run_agent(result_json("fine", is_error=False))[0], [])
        self.assertEqual(usage_limit.summary()["hits_last_7_days"], 1)

    def test_a_poller_started_during_a_pause_honours_it(self):
        self.pause()
        restarted = pool.Dispatcher(2)  # knows nothing but the record in the state directory
        self.addCleanup(restarted.drain)
        with self.assertRaises(pool.UsageLimited):
            restarted.acquire_agent()
        self.assertEqual(restarted.agents_running, 0)
        self.assertFalse(poll.resume_after_usage_limit(restarted))

    def test_the_poller_resumes_two_minutes_after_the_reset_and_runs_what_was_deferred(self):
        now = utc(2026, 12, 3, 18, 30)
        self.pause(timedelta(hours=1), now)
        usage_limit.remember_pr(R, 9)
        source = MagicMock()
        self.dispatcher.keep_deferred(source, {"MessageId": "m", "ReceiptHandle": "1"})
        self.dispatcher.keep_deferred(source, {"MessageId": "m", "ReceiptHandle": "2"})  # its redelivery
        with patch("consumer.poll._usage_limit_resume_job") as job:
            with patch("consumer.usage_limit._now", return_value=now + timedelta(hours=1, minutes=1)):
                self.assertFalse(poll.resume_after_usage_limit(self.dispatcher))
            with patch("consumer.usage_limit._now", return_value=now + timedelta(hours=1, minutes=2)):
                self.assertTrue(poll.resume_after_usage_limit(self.dispatcher))
                self.assertFalse(poll.resume_after_usage_limit(self.dispatcher))
            self.dispatcher.drain()
        job.assert_called_once_with([(R, 9)])
        source.release.assert_called_once_with({"MessageId": "m", "ReceiptHandle": "2"})

    def test_the_resume_job_runs_the_startup_re_checks_and_the_prs_cut_short(self):
        pr = {"state": "OPEN", "labels": [], "headRefOid": SHA, "title": "t"}
        waiting_pr = {**pr, "labels": [{"name": "waiting"}]}
        with patch("consumer.poll.fetch_pr", side_effect=lambda r, n: pr if n == 9 else waiting_pr), \
                patch("consumer.poll.redispatch_pr") as again, patch("consumer.poll._startup_waiting_job") as w, \
                patch("consumer.poll._startup_backstop_job") as b, \
                patch("consumer.precondition.reroute_needs_human") as reroute:
            poll._usage_limit_resume_job([(R, 9), (R, 10)])
        again.assert_called_once_with(R, 9, "usage-limit resume")
        for step in (w, b, reroute):
            step.assert_called_once()

    def test_a_first_run_after_the_resume_that_hits_it_again_extends_the_pause(self):
        now = utc(2026, 12, 3, 18, 30)
        self.pause(timedelta(hours=1), now)
        usage_limit.take_resume(now + timedelta(hours=1, minutes=2))
        self.pause(timedelta(hours=1), now + timedelta(hours=1, minutes=3))
        record = usage_limit.load()
        self.assertEqual(record["since"], "2026-12-03T18:30:00+00:00")
        self.assertEqual(len(record["hits"]), 2)

    def test_concurrent_runs_are_one_hit(self):
        now = utc(2026, 12, 3, 18, 30)
        for seconds in range(3):
            self.pause(timedelta(hours=1), now + timedelta(seconds=seconds))
        self.assertEqual(len(usage_limit.load()["hits"]), 1)

    def test_a_run_that_ends_normally_after_the_resume_closes_the_pause(self):
        now = utc(2026, 12, 3, 18, 30)
        self.pause(timedelta(hours=1), now)
        usage_limit.take_resume(now + timedelta(hours=2))
        out = self.dir / "out.json"
        out.write_text(result_json("ok", is_error=False))
        usage_limit.end_of_run(out)
        self.assertNotIn("since", usage_limit.load())
        self.assertNotIn("resumed_at", usage_limit.load())


# ------------------------------------------------------------------ not an attempt, for every agent

class FakeGh:
    """Every `gh` and `git` call: labels are kept, every other write is noted."""

    def __init__(self, labels):
        self.labels = set(labels)
        self.writes = []
        self.label_adds = []

    def __call__(self, args, *a, **k):
        args = [str(x) for x in args]
        out = ""
        if args[:1] == ["gh"] and args[1] in ("issue", "pr"):
            verb = args[2]
            if verb == "view":
                names = [{"name": n} for n in sorted(self.labels)]
                jq = args[args.index("--jq") + 1] if "--jq" in args else ""
                data = {"labels": names, "state": "OPEN", "title": "A thing", "body": "Do it.", "comments": []}
                if jq.startswith("{"):
                    data["labels"] = sorted(self.labels)
                out = json.dumps(sorted(self.labels) if jq and not jq.startswith("{") else data)
            elif verb == "edit":
                added = [args[i + 1] for i, x in enumerate(args) if x == "--add-label"]
                removed = {args[i + 1] for i, x in enumerate(args) if x == "--remove-label"}
                self.labels = (self.labels - removed) | set(added)
                self.label_adds += added
            elif verb == "list":
                out = "[]"
            else:
                self.writes.append(args[1:])
        elif args[:3] == ["gh", "repo", "view"]:
            out = "main"
        return subprocess.CompletedProcess(args, 0, out, "")


class EveryAgentTest(StateDir):
    """A run ending with the usage-limit message charges no attempt, files no issue, sets no `needs-human` and
    leaves the item in the state it was claimed from."""

    def setUp(self):
        super().setUp()
        self.ran = []
        self.record = FakeComments()
        self.patched("consumer.waiting._gh", side_effect=self.record)
        self.patched("consumer.budget.latest_progress", return_value=None)
        self.patched("consumer.credentials.gh_token_for", return_value="t")
        self.patched("consumer.gh_app.readonly_installation_token", return_value="ro")
        for module in (triage, closure, verify, dispatch):
            self.patched(f"{module.__name__}.agent_env_for", return_value={})
        # the evening of the incident: the reset is two hours away
        self.patched("consumer.usage_limit._now", return_value=utc(2026, 12, 3, 18, 30))
        self.patched("consumer.dispatch._run_bounded", side_effect=self.bounded)
        self.patched("subprocess.run", side_effect=lambda *a, **k: self.gh(*a, **k))
        work = self.dir / "work"
        work.mkdir()
        for module in (triage, closure, verify, epic, decision, dispatch):
            self.patched(f"{module.__name__}.checkout_pr", return_value=work)
            self.patched(f"{module.__name__}.cleanup", create=True)
        self.patched("consumer.implement.checkout_new_branch", return_value=(work, "fleet/issue-7"))
        self.patched("consumer.build.checkout_pr_branch", return_value=work)
        self.patched("consumer.build.update_from_base")
        self.patched("consumer.rebase.checkout_and_start_merge", return_value=(work, True))
        self.patched("consumer.rebase.list_conflicted_files", return_value=["a.py"])
        for module in (implement, build, rebase):
            self.patched(f"{module.__name__}.cleanup")
        for module in (dispatch, implement, build, rebase, closure, verify, epic):
            self.patched(f"{module.__name__}.install_dependencies", create=True, return_value="")

    def bounded(self, args, cwd, env, timeout):
        if dispatch._is_agent_run(args):
            self.ran.append(args[3])
            Path(args[5]).write_text(result_json(MESSAGE))
            return subprocess.CompletedProcess(args, 0, "", "")
        return self.gh(args)

    def pr(self, **extra):
        return {"state": "OPEN", "labels": [], "headRefOid": SHA, "headRefName": "fleet/issue-7",
                "baseRefName": "main", "title": "t", "body": "Refs #7", **extra}

    def prosecutor(self):
        with patch("consumer.poll.fetch_pr", return_value=self.pr()), \
                patch("consumer.poll._live_head", return_value=SHA), \
                patch("consumer.poll.pr_diff_fingerprint", return_value="f"):
            poll.dispatch_pr(R, N, SHA, "fleet/issue-7", "t", "Refs #7", "main")

    def builder(self):
        verdict = {"token": "BROKEN", "head": SHA, "full_text": "broken"}
        with patch("consumer.poll.fetch_pr", return_value=self.pr()), \
                patch("consumer.poll._live_head", return_value=SHA), \
                patch("consumer.poll.pr_diff_fingerprint", return_value="f"), \
                patch("consumer.poll.cached_verdict", return_value=verdict), \
                patch("consumer.poll.decide", return_value=MagicMock(action=ACTION_FIX, text="x", reason="r")), \
                patch("consumer.decide.ci_failure_brief", return_value=""):
            poll.dispatch_pr(R, N, SHA, "fleet/issue-7", "t", "Refs #7", "main")

    def rebaser(self):
        with patch("consumer.poll.fetch_pr", return_value=self.pr(mergeable="CONFLICTING")):
            poll.rebase_if_conflicting(R, N, None, None, None)
        self.assertTrue(pool.deferred_on_this_thread())  # swallowed there: the message is still redelivered
        raise pool.UsageLimited("swallowed by the conflict re-check")

    def cases(self):
        item = Item(R, N)
        return {
            "triage": ([], "issue", lambda: triage.check_ready_for_triage(R, N, "A thing", "Do it.", "main")),
            "implementer": (["ready"], "issue", lambda: poll.dispatch_issue(
                R, N, "A thing", "### Done-when\n- [ ] Add the function and its unit test", "main")),
            "prosecutor": ([], "pr", self.prosecutor),
            "builder": (["needs-human"], "pr", self.builder),
            "closer": (["waiting"], "issue", lambda: closure.check_issue_closure(R, N, "A thing", "Do it.", "main")),
            "verifier": (["waiting"], "issue", lambda: verify.verify_live_issue(
                R, N, "A thing", "### Done-when\n- [ ] The live run passes on dev", "main")),
            "decider": (["ready"], "issue", lambda: escalate.fail(item, "implementer", "X", "it failed")),
            "planner": (["epic"], "epic", lambda: epic.dispatch_planner(R, N, "A thing", "Do it.", "main")),
            "rebaser": (["needs-human"], "pr", self.rebaser),
        }

    def test_every_dispatchable_agent_is_covered(self):
        from consumer.runner import AGENTS

        self.assertEqual(set(self.cases()), set(AGENTS))

    def test_a_usage_limit_end_records_nothing_about_the_work(self):
        for agent in self.cases():
            with self.subTest(agent=agent):
                self.record.comments.clear()
                self.ran.clear()
                loop_breaker.reset()
                pool.clear_deferred()
                usage_limit.record_path().unlink(missing_ok=True)
                labels, kind, run = self.cases()[agent]
                self.gh = FakeGh(labels)
                if agent not in ("implementer", "builder", "rebaser"):  # those charge their own attempt
                    self.assertTrue(budget.allow(R, N, agent, "pr" if kind == "pr" else "issue"))
                with self.assertRaises(pool.UsageLimited):
                    run()
                self.assertEqual(self.ran, [agent])
                self.assertTrue(usage_limit.holds())
                self.assertEqual(self.gh.labels, set(labels))
                self.assertNotIn("needs-human", set(self.gh.label_adds) - set(labels))
                self.assertEqual(self.gh.writes, [], "no issue filed, nothing posted, nothing closed")
                record = self.record.record() or {}
                self.assertTrue(all(a.get("fault") for a in record.get("attempts") or []), record)
                self.assertTrue(record.get("attempts"), "the started run was charged, then un-charged")
                self.assertNotIn("failure", record)
                self.assertNotIn("evidence", record)

    def test_a_decision_whose_decider_hits_it_is_not_posted(self):
        self.gh = FakeGh([])
        with self.assertRaises(pool.UsageLimited):
            escalate.decide(Item(R, N), context="c", reserved="r", fallback_comment="d")
        self.assertEqual((self.gh.writes, self.gh.label_adds), ([], []))


class RestoredStateTest(StateDir):
    def test_a_released_pr_wait_is_put_back(self):
        from consumer.test_waiting import FakeGitHub

        item = Item(R, 3, "pr")
        with FakeGitHub({(R, 3): {"labels": ["waiting"], "targets": [(R, 2)], "reason": "why"}}) as gh, \
                patch("consumer.poll.redispatch_pr", side_effect=pool.UsageLimited("paused")):
            self.assertIn("usage limit", waiting._release_pr(item, "wait re-check"))
        self.assertEqual(gh.issues[(R, 3)]["labels"], ["waiting"])
        self.assertEqual(gh.issues[(R, 3)]["targets"], [(R, 2)])

    def test_waits_an_owner_answer_superseded_stand_until_triage_runs(self):
        written = []
        before = {"targets": [(R, 2)], "reason": "why"}
        with patch("consumer.waiting.find_record", return_value=(1, {"choice": {"option": "a"}})), \
                patch("consumer.waiting._write_record",
                      side_effect=lambda i, c, t, r, **e: written.append((t, r, e)) or True):
            waiting.restore_waits(Item(R, 3), before)
        self.assertEqual(written, [([(R, 2)], "why", {"choice": {"option": "a"}})])

    def test_a_dispatch_during_the_pause_claims_nothing(self):
        self.pause()
        with patch("consumer.poll.claim_ready_issue") as claim, \
                patch("consumer.liveness.is_liveness_issue", return_value=False), \
                patch("consumer.closure_gaps.fetch_requeued_gaps", return_value=["gap"]), \
                patch("consumer.live_done_when.needs_live_retriage", return_value=False):
            with self.assertRaises(pool.UsageLimited):
                poll.dispatch_issue(R, N, "A thing", "Do it.", "main")
        claim.assert_not_called()


# ------------------------------------------------------------------ the owner's decision

class OwnerDecisionTest(StateDir):
    def setUp(self):
        super().setUp()
        self.calls = []
        self.state = {"state": "OPEN", "closedAt": None}
        self.filed = self.patched("consumer.capability_gap.file_capability_gap", return_value=42)
        self.moved = self.patched("consumer.escalate.transition", return_value=True)
        self.closed = self.patched("consumer.transition.transition", return_value=True)
        self.posted = self.patched("consumer.escalate.post_issue_comment", return_value=True)
        self.decider = self.patched("consumer.decision.post_decision_proposal")
        self.patched("consumer.usage_limit._gh", side_effect=self.gh)

    def gh(self, args):
        self.calls.append(args)
        return subprocess.CompletedProcess(args, 0, json.dumps(self.state), "")

    def hit(self, when, reset_in=timedelta(hours=1)):
        usage_limit.record_hit(usage_limit.Limit(MESSAGE, when + reset_in), when)

    def verbs(self):
        return [c[1] for c in self.calls]

    def test_hits_on_three_days_within_seven_open_one_decision_and_a_further_hit_reuses_it(self):
        self.hit(utc(2026, 12, 1, 10))
        self.hit(utc(2026, 12, 1, 15))  # the same day
        self.hit(utc(2026, 12, 3, 10))
        self.filed.assert_not_called()
        self.hit(utc(2026, 12, 5, 10))
        self.filed.assert_called_once()
        self.assertEqual(self.filed.call_args.args[0], usage_limit.DECISION_TITLE)
        asked = parse_decision_options(self.posted.call_args.args[2])
        self.decider.assert_not_called()
        self.assertEqual([o.name for o in asked.options],
                         ["Upgrade the plan", "Lower `FLEET_MAX_CONCURRENCY`", "Accept the pauses"])
        self.moved.assert_called_once_with(Item(usage_limit_fleet(), 42), "needs-human")
        self.calls.clear()
        self.hit(utc(2026, 12, 6, 10))
        self.filed.assert_called_once()
        self.assertEqual(self.verbs(), ["view", "edit"])
        self.moved.assert_called_once()

    def test_days_more_than_a_week_apart_do_not_count(self):
        for day in (1, 5, 12):
            self.hit(utc(2026, 12, day, 10))
        self.filed.assert_not_called()

    def test_one_pause_longer_than_six_hours_asks(self):
        self.hit(utc(2026, 12, 1, 10), timedelta(hours=5))
        self.filed.assert_not_called()
        self.hit(utc(2026, 12, 2, 10), timedelta(hours=7))
        self.filed.assert_called_once()

    def test_a_closed_decision_is_reopened_only_for_what_happened_since(self):
        for day in (1, 2, 3):
            self.hit(utc(2026, 12, day, 10))
        self.state = {"state": "CLOSED", "closedAt": "2026-12-03T12:00:00Z"}
        self.calls.clear()
        self.hit(utc(2026, 12, 4, 10))
        self.hit(utc(2026, 12, 5, 10))
        self.assertEqual(set(self.verbs()), {"view"})
        self.hit(utc(2026, 12, 6, 10))
        self.assertIn("reopen", self.verbs())
        self.filed.assert_called_once()

    def test_a_failed_filing_is_retried(self):
        self.filed.return_value = None
        for day in (1, 2, 3):
            self.hit(utc(2026, 12, day, 10))
        self.filed.return_value = 42
        usage_limit.retry_ask(utc(2026, 12, 3, 10, 5))
        self.assertEqual(self.filed.call_count, 1)
        usage_limit.retry_ask(utc(2026, 12, 3, 10, 20))
        self.assertEqual(usage_limit.load()["decision"], {"number": 42, "asked": True})

    def test_nothing_is_labelled_when_the_question_cannot_be_posted(self):
        self.posted.return_value = False
        for day in (1, 2, 3):
            self.hit(utc(2026, 12, day, 10))
        self.moved.assert_not_called()
        self.assertIn("ask_pending", usage_limit.load())

    def test_the_decision_issue_is_never_triaged(self):
        with patch("consumer.waiting.migrate_issue", return_value=False), \
                patch("consumer.poll._is_waiting", return_value=False), \
                patch("consumer.poll.check_ready_for_triage") as triaged:
            outcome = poll.dispatch_issue_triage(usage_limit_fleet(), 42, usage_limit.DECISION_TITLE, "b", "main")
        self.assertTrue(outcome.startswith("SKIPPED"))
        triaged.assert_not_called()

    def test_the_owners_answer_closes_the_decision_issue_without_an_agent(self):
        repo = usage_limit_fleet()
        chosen = parse_decision_options(usage_limit._decision_comment()).options[2]
        with patch("consumer.poll._resolved_choice", return_value=(chosen, "Accept the pauses")), \
                patch("consumer.poll.check_ready_for_triage") as triaged:
            outcome = poll.retriage_parked_issue(repo, 42, usage_limit.DECISION_TITLE, "b", "main", "t")
        self.assertIn("closed", outcome)
        self.assertEqual(self.verbs(), ["comment"])
        self.closed.assert_called_once_with(Item(repo, 42), CLOSED)
        triaged.assert_not_called()

    def test_a_reply_choosing_nothing_leaves_the_decision_with_the_owner(self):
        with patch("consumer.poll._resolved_choice", return_value=None), \
                patch("consumer.poll.check_ready_for_triage") as triaged:
            poll.retriage_parked_issue(usage_limit_fleet(), 42, usage_limit.DECISION_TITLE, "b", "main", "t")
        self.assertEqual(self.calls, [])
        self.closed.assert_not_called()
        triaged.assert_not_called()


def usage_limit_fleet():
    from consumer.capability_gap import FLEET_REPO

    return FLEET_REPO


if __name__ == "__main__":
    unittest.main()
