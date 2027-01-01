"""A met closer wait is closed by code only when nothing else has changed (consumer/close_by_code.py, ADR-0022)."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from consumer import close_by_code, no_verdict, self_verify, waiting
from consumer.live_done_when import ItemResult, VerificationRecord, format_record
from consumer.reads import COULD_NOT_READ
from consumer.test_verification_outcomes import CloserBase, R, no_decider
from consumer.transition import Item

ITEM = Item("o/r", 1)
SHA = "a" * 40
MERGE = "c" * 40
CHECK = "check(release_published, o/r, v1)"
FULL = (
    "### Verification basis\n- The code is fixed -- verified: consumer/x.py\n"
    "- A release exists -- unobserved: not cut yet\n\n### Pending\n- A release exists -- waits on: release v1\n\n"
    "VERDICT: UNVERIFIED"
)
VERDICT = "Closure check: **UNVERIFIED** -- the pending comment"


def _facts(**changes):
    facts = {
        "sha": SHA,
        "input": no_verdict.input_key("t", "b", "owner said"),
        "comment": close_by_code._digest(VERDICT),
        "verified": ["the code is fixed"],
        "pending": [["A release exists", CHECK]],
    }
    return {**facts, **changes}


def _bot(body):
    return {"body": body, "user": {"login": "fleet[bot]", "type": "Bot"}}


def _ran(stdout="", code=0):
    return SimpleNamespace(returncode=code, stdout=stdout, stderr="")


class AttemptTest(unittest.TestCase):
    def attempt(
        self,
        rec=None,
        *,
        comments=None,
        issue=None,
        head=SHA,
        owner="owner said",
        check=True,
        trusted=True,
        live=None,
        blocks=None,
        owed=(),
        closes=True,
        target=None,
        prs=((MERGE, "main"),),
    ):
        rec = rec if rec is not None else {"reason": waiting.CLOSER_PENDING_REASON, "closer_check": _facts()}
        comments = [_bot(VERDICT)] if comments is None else comments
        issue = {"title": "t", "body": "b", "state": "OPEN"} if issue is None else issue

        def run(args, **kw):
            path = args[2]
            if "/commits/" in path:
                return _ran(head or "", 0 if head else 1)
            if path == "repos/o/r/issues/1":
                return _ran(json.dumps({"user": {"login": "x"}}))
            return _ran(json.dumps(target or {"state": "closed", "state_reason": "completed"}))

        owned = lambda rows, **kw: list(rows) if trusted or "user" not in rows[0] else []
        with (
            patch("consumer.closure._run", side_effect=run),
            patch("consumer.close_by_code.env_for", return_value={}),
            patch("consumer.close_by_code.fetch_raw_comments", return_value=comments),
            patch(
                "consumer.close_by_code.trusted_comments",
                side_effect=lambda rows: [r for r in rows if r.get("user", {}).get("type") == "Bot"],
            ),
            patch("consumer.close_by_code.trusted_issues", side_effect=owned),
            patch("consumer.closure.fetch_issue", return_value=issue),
            patch("consumer.close_by_code.owner_input", return_value=SimpleNamespace(inputs=lambda: owner)),
            patch("consumer.escalate._default_branch", return_value="main"),
            patch("consumer.waiting.check_met", return_value=check),
            patch("consumer.waiting.is_met", return_value=True),
            patch("consumer.waiting._referencing_prs", return_value=None if prs is None else list(prs)),
            patch("consumer.closure.live_instance_gate", return_value=live),
            patch("consumer.closure.owner_blocks_close", return_value=blocks),
            patch(
                "consumer.closure.unanswered_owner_scope", return_value=owed if owed is COULD_NOT_READ else list(owed)
            ),
            patch("consumer.closure.post_issue_comment", return_value=True) as post,
            patch("consumer.close_by_code.apply_route", return_value=closes) as route,
            patch("consumer.close_by_code.apply_label", return_value=True),
        ):
            return close_by_code.attempt(ITEM, rec), post, route

    def test_closes_and_says_what_was_read(self):
        outcome, post, route = self.attempt()
        self.assertEqual(outcome, "CLOSE: closed by code")
        route.assert_called_once_with("closer", "CLOSE", "o/r", 1)
        for said in (SHA, "the code is fixed", CHECK):
            self.assertIn(said, post.call_args.args[2])

    def test_the_closer_runs_when_any_fact_does_not_hold(self):
        def rec(**changes):
            return {"reason": waiting.CLOSER_PENDING_REASON, "closer_check": _facts(**changes)}

        cases = {
            "changed branch or merged fix": {"head": "b" * 40},
            "unreadable branch": {"head": None},
            "edited issue": {"issue": {"title": "t", "body": "edited", "state": "OPEN"}},
            "new owner comment": {"owner": "owner said more"},
            "a later comment": {"comments": [_bot(VERDICT), {"body": "not done", "user": {"login": "k"}}]},
            "a later verdict": {"comments": [_bot(VERDICT), _bot("Closure check: **NOT_CLOSE**")]},
            "missing verdict": {"comments": []},
            "another verdict's facts": {"rec": rec(comment="0" * 16)},
            "unreadable record": {"rec": waiting.RECORD_UNKNOWN},
            "older record": {"rec": {"reason": waiting.CLOSER_PENDING_REASON}},
            "unreadable record facts": {"rec": rec(pending="?")},
            "another wait": {"rec": {"reason": waiting.DISPATCH_WAIT_REASON, "closer_check": _facts()}},
            "live observation": {"rec": rec(pending=[["The page renders on dev", CHECK]])},
            "failed check": {"check": waiting.FAILED},
            "unknown check": {"check": waiting.UNKNOWN},
            "closed as not planned": {
                "rec": rec(pending=[["#2 is merged", "item(o/r#2)"]]),
                "target": {"state": "closed", "state_reason": "not_planned"},
            },
            "untrusted author": {"trusted": False},
            "live instance gate": {"live": ["unmoved"]},
            "owner gate": {"blocks": "@k: not done"},
            "owner gate unread": {"blocks": COULD_NOT_READ},
            "owner scope gate": {"owed": ["a choice"]},
            "owner scope unread": {"owed": COULD_NOT_READ},
        }
        for name, kwargs in cases.items():
            with self.subTest(name):
                outcome, post, route = self.attempt(**kwargs)
                self.assertIsNone(outcome)
                post.assert_not_called()
                route.assert_not_called()

    def test_an_item_that_needs_observing_is_left_to_the_closer(self):
        delivered = f"check(delivered, o/r, {SHA})"
        ran = f"check(agent_ran, triage, {SHA})"
        passed = "check(time_reached, 2026-01-01T00:00:00Z)"
        green = f"check(workflow_succeeded, o/r, ci.yml, {SHA})"
        cases = [
            ("The next triage run files no duplicate issue", ran),
            ("`GET /api/units` returns `region_id` for a Regional HQ caller", delivered),
            ("The dashboard shows the new count", delivered),
            ("Observed in CloudWatch: no further `KeyError` lines", passed),
            ("The alarm stops firing", passed),
            ("CI is green", delivered),
            ("The alarm stops firing", green),
            ("The alarm stops firing", "item(o/r#2)"),
            ("The alarm stops firing", CHECK),
            ("A release exists and the dashboard shows it", CHECK),
            ("Release v2 is published", CHECK),
            ("#3 is merged", "item(o/r#2)"),
        ]
        for item, condition in cases:
            with self.subTest(item=item, condition=condition):
                rec = {"reason": waiting.CLOSER_PENDING_REASON, "closer_check": _facts(pending=[[item, condition]])}
                outcome, post, route = self.attempt(rec)
                self.assertIsNone(outcome)
                post.assert_not_called()
                route.assert_not_called()

    def test_closes_when_the_condition_is_the_item(self):
        for item, condition in (
            ("CI is green", f"check(workflow_succeeded, o/r, ci.yml, {SHA})"),
            ("Release `v1` is published.", "check(release_published, o/r, v1)"),
            ("The tag v1 exists", "check(tag_exists, o/r, v1)"),
            ("PR #2 is merged", "item(o/r#2)"),
            ("o/r#2 is closed as completed", "check(issue_closed, o/r#2)"),
        ):
            with self.subTest(item):
                rec = {"reason": waiting.CLOSER_PENDING_REASON, "closer_check": _facts(pending=[[item, condition]])}
                self.assertEqual(self.attempt(rec)[0], "CLOSE: closed by code")

    def settle(self, item, condition, **kwargs):
        rec = {"reason": waiting.CLOSER_PENDING_REASON, "closer_check": _facts(pending=[[item, condition]])}
        return self.attempt(rec, **kwargs)[0]

    def test_closes_on_the_standard_post_merge_line(self):
        line = (
            "CI on `main` is green for the merge commit. "
            "Observable as `workflow_succeeded(o/r, ci.yml, the merge commit)`."
        )
        for item in (
            line,
            f"Verified after merge (fleet-owned): {line}",
            "CI on `main` is green for the merge commit",
            "CI is green on the merge commit",
            "CI on main is green",
        ):
            with self.subTest(item):
                condition = f"check(workflow_succeeded, o/r, ci.yml, {MERGE})"
                self.assertEqual(self.settle(item, condition), "CLOSE: closed by code")

    def test_the_standard_line_word_for_word(self):
        line = (
            "CI on `main` is green for the merge commit. Observable as "
            "`workflow_succeeded(example-org/biffo-fleet, ci.yml, the merge commit)`."
        )
        condition = f"check(workflow_succeeded, example-org/biffo-fleet, ci.yml, {MERGE})"
        with (
            patch("consumer.escalate._default_branch", return_value="main"),
            patch("consumer.waiting._referencing_prs", return_value=[(MERGE, "main")]),
        ):
            self.assertTrue(close_by_code._answers(Item("example-org/biffo-fleet", 1), line, condition))

    def test_the_merge_commit_line_is_refused_unless_the_condition_is_what_it_says(self):
        line = "CI on `main` is green for the merge commit"
        green = f"check(workflow_succeeded, o/r, ci.yml, {MERGE})"
        observable = " Observable as `workflow_succeeded({}, {}, the merge commit)`."
        cases = {
            "another commit": (line, f"check(workflow_succeeded, o/r, ci.yml, {SHA})", {}),
            "another repo": (line, f"check(workflow_succeeded, o/x, ci.yml, {MERGE})", {}),
            "another workflow": (line, f"check(workflow_succeeded, o/r, deploy.yml, {MERGE})", {}),
            "another branch": ("CI on `dev` is green for the merge commit", green, {}),
            "observable names another repo": (f"{line}.{observable.format('o/x', 'ci.yml')}", green, {}),
            "observable names another workflow": (f"{line}.{observable.format('o/r', 'x.yml')}", green, {}),
            "a behaviour too": (f"{line} and the alarm stops", green, {}),
            "a behaviour after": (f"{line}. The alarm stops firing", green, {}),
            "no delivering PR": (line, green, {"prs": ()}),
            "PR into another branch": (line, green, {"prs": ((MERGE, "stack"),)}),
            "several delivering PRs": (line, green, {"prs": ((MERGE, "main"), (SHA, "main"))}),
            "unreadable PRs": (line, green, {"prs": None}),
        }
        for name, (item, condition, kwargs) in cases.items():
            with self.subTest(name):
                self.assertIsNone(self.settle(item, condition, **kwargs))

    def test_a_failed_close_leaves_it_to_the_closer(self):
        self.assertIsNone(self.attempt(closes=False)[0])


class RecordTest(unittest.TestCase):
    def record(self, full=FULL, waits_on="release v1", check=("release_published", ("o/r", "v1"))):
        with (
            patch("consumer.closure._run", return_value=_ran(SHA + "\n")),
            patch("consumer.closure.parse_pending_check", return_value=check),
            patch("consumer.waiting.update_record", return_value=True) as update,
        ):
            close_by_code.record(
                ITEM, "/w", "key", [("A release exists", waits_on)], [], [check] if check else [], full, VERDICT
            )
        return update

    def test_records_the_commit_and_the_basis(self):
        facts = self.record().call_args.kwargs["closer_check"]
        self.assertEqual(
            (facts["sha"], facts["verified"], facts["pending"]),
            (SHA, ["the code is fixed"], [["A release exists", CHECK]]),
        )
        body = waiting.format_record([], waiting.CLOSER_PENDING_REASON, closer_check=facts)
        self.assertEqual(waiting.parse_record(body)["closer_check"], facts)

    def test_records_nothing_without_a_verified_basis_or_a_readable_condition(self):
        for name, kwargs in {
            "no basis": {"full": "### Pending\n- A release exists -- waits on: release v1"},
            "an unverified item": {"full": FULL.replace("-- verified: consumer/x.py", "-- pr-claim: the PR")},
            "a gap": {"full": FULL + "\n\n### Gaps\n- something"},
            "free text": {"check": None},
        }.items():
            with self.subTest(name):
                self.record(**kwargs).assert_not_called()


@no_decider
class PendingVerdictTest(CloserBase):
    def test_the_closer_pipeline_records_its_pending_verdict(self):
        with (
            patch("consumer.waiting.wait_on", return_value=True),
            patch("consumer.waiting.is_met", return_value=False),
            patch("consumer.close_by_code.record") as record,
        ):
            self.close(FULL.replace("release v1", "#9"))
        self.assertEqual(record.call_args.args[3], [("A release exists", "#9")])
        self.assertEqual(record.call_args.args[-2], self.posted[-1])  # the digest is of the comment posted


@no_decider
class FleetRecordTest(CloserBase):
    """The fleet's own repo: the pending verdict is reached with a self-verification record attached."""

    LINE = (
        "CI on `main` is green for the merge commit. Observable as "
        f"`workflow_succeeded({R}, ci.yml, the merge commit)`."
    )
    ITEM_TEXT = "CI on `main` is green for the merge commit"

    def recorded(self, *results, item=None, attached=None):
        item = item or self.ITEM_TEXT
        text = (
            "### Verification basis\n- The code is fixed -- verified: consumer/x.py\n\n"
            f"### Pending\n- {item} -- waits on: workflow_succeeded({R}, ci.yml, {MERGE})\n\nVERDICT: UNVERIFIED"
        )
        evidence = "" if attached else format_record(VerificationRecord(tuple(ItemResult(*r) for r in results)))

        def run(args, **kw):
            return _ran(SHA + "\n")

        with (
            patch("consumer.waiting.wait_on", return_value=True),
            patch("consumer.closure.parse_pending_check", return_value=("workflow_succeeded", (R, "ci.yml", MERGE))),
            patch("consumer.closure.correct_workflow_repo", side_effect=lambda repo, check: check),
            patch("consumer.closure.correct_workflow_name", side_effect=lambda check, text: check),
            patch("consumer.closure._open_milestones", return_value=[]),
            patch("consumer.closure._run", side_effect=run),
            patch("consumer.escalate._default_branch", return_value="main"),
            patch("consumer.waiting._referencing_prs", return_value=[(MERGE, "main")]),
            patch("consumer.waiting.update_record", return_value=True) as update,
        ):
            self.close(text, evidence=evidence)
        return update.called

    def test_a_pending_item_the_record_cannot_judge_is_still_recorded(self):
        for status in ("unjudgeable", "unverifiable"):
            for line in (self.LINE, self.ITEM_TEXT, f"Verified after merge (fleet-owned): {self.LINE}"):
                with self.subTest(status=status, line=line):
                    self.assertTrue(self.recorded((line, status)))

    def test_the_record_the_fleet_attaches_itself(self):
        record = self_verify.build_record([self.LINE], [])
        self.assertEqual([r.status for r in record.results], ["unjudgeable"])
        with (
            patch("consumer.self_verify.FLEET_REPO", R),
            patch("consumer.self_verify.current_record", return_value=(1, format_record(record))) as current,
        ):
            self.assertTrue(self.recorded(attached=True))
        current.assert_called_once()

    def test_a_fail_or_another_unmet_item_still_blocks(self):
        pending = (self.LINE, "unjudgeable")
        for name, results in {
            "failed pending item": [(self.LINE, "fail")],
            "another failed item": [pending, ("The count is shown", "fail")],
            "another unjudgeable item": [pending, ("The count is shown", "unjudgeable")],
            "another unverifiable item": [pending, ("The count is shown", "unverifiable")],
            "the line asks more": [(f"{self.ITEM_TEXT} and the alarm stops", "unjudgeable")],
            "another workflow": [(self.LINE.replace("ci.yml", "x.yml"), "unjudgeable")],
        }.items():
            with self.subTest(name):
                self.assertFalse(self.recorded(*results))


class MetWaitTest(unittest.TestCase):
    def test_the_closer_runs_only_when_code_cannot_settle_the_wait(self):
        from consumer.test_waiting import FakeGitHub

        for settled, runs in (("CLOSE: closed by code", 0), (None, 1)):
            with (
                self.subTest(settled),
                FakeGitHub({("o/r", 1): {}, ("o/r", 2): {"state": "closed"}}),
                patch("consumer.pool.submit_background", side_effect=lambda fn, *a: fn(*a)),
                patch("consumer.close_by_code.attempt", return_value=settled) as attempt,
                patch("consumer.closure.recheck_closure", return_value="ran") as closer,
            ):
                self.assertTrue(waiting.wait_on(ITEM, [2], waiting.CLOSER_PENDING_REASON))
                attempt.assert_called_once()
                self.assertEqual(closer.call_count, runs)


if __name__ == "__main__":
    unittest.main()
