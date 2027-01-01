"""Finished fleet work stayed open because its live item could never be verified: self-verification judged only an
item naming a `### Heading`, recorded "The poller runs the merged commit" `unverifiable`, and the closer was told
that leaves the item UNVERIFIED for ever."""

import contextlib
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from consumer import (
    closure,
    deploy_gate,
    poll,
    self_deploy,
    self_verify,
    verify,
    waiting,
)
from consumer.live_done_when import (
    FAIL,
    PASS,
    RECORD_MARKER,
    UNJUDGEABLE,
    UNVERIFIABLE,
    ItemResult,
    VerificationRecord,
    format_record,
    parse_record,
    record_in,
)
from consumer.transition import Item

FLEET = self_verify.FLEET_REPO
RUNS = "The poller runs the merged commit."
COMPOUND = "The running poller restarts on the merged commit and still handles SQS deliveries."
VAGUE = "Deliveries are handled live."
HEADING = "the next UNVERIFIED verdict shows a `### Confidence` block (live)"
SHA = "a" * 40
BODY = f"Done when (pre-merge):\n- a unit test passes\n\nVerified after merge (fleet-owned):\n- {RUNS}\n"
PR = {"number": 9, "merge_commit_sha": SHA, "base": {"ref": "main"}, "body": "Refs #5", "head": {"ref": "x"}}


def record(*results):
    return format_record(VerificationRecord(tuple(ItemResult(*r) for r in results)))


def closer_following_the_record(workdir, brief, repo, **_):
    """A closer that does what its instructions say: CLOSE only when the record passes the item."""
    return (
        ("CLOSE", "all met\nVERDICT: CLOSE") if f"- [pass] {RUNS}" in brief else ("UNVERIFIED", "VERDICT: UNVERIFIED")
    )


@contextlib.contextmanager
def closure_world(run_closer):
    """check_issue_closure() with every GitHub read and write stubbed; yields the routes applied."""
    routes = []
    with (
        patch("consumer.closure.checkout_pr", return_value=Path("/nonexistent")),
        patch("consumer.closure.cleanup"),
        patch("consumer.closure.write_dispatch_status"),
        patch("consumer.closure.install_dependencies", return_value=""),
        patch("consumer.closure.env_for", return_value={}),
        patch("consumer.closure.owner_input") as owner,
        patch("consumer.closure.default_branch_ci_evidence", return_value=""),
        patch("consumer.closure._open_milestones", return_value=[]),
        patch("consumer.closure._is_epic", return_value=False),
        patch("consumer.closure._is_epic_or_defer", return_value=False),
        patch("consumer.closure.run_closure_check", side_effect=run_closer),
        patch("consumer.closure.owner_blocks_close", return_value=None),
        patch("consumer.closure.unanswered_owner_scope", return_value=[]),
        patch("consumer.closure.apply_label", return_value=True),
        patch("consumer.closure.post_issue_comment", return_value=True),
        patch("consumer.closure.apply_route", side_effect=lambda *a, **k: routes.append(a[:2]) or True),
        patch("consumer.closure._cannot_verify", return_value="UNVERIFIED: left open") as cannot,
    ):
        owner.return_value.section.return_value = ""
        yield routes, cannot


class RunningCommitItemTest(unittest.TestCase):
    """The issue's own repro: its only live item is "The poller runs the merged commit"."""

    def run_recheck(self, running):
        prs = [{"number": 9, "mergedAt": "2031-01-01T00:00:00Z", "sha": SHA}]
        with (
            closure_world(closer_following_the_record) as (routes, _),
            patch("consumer.self_verify.fetch_closing_prs", return_value=prs, create=True),
            patch("consumer.self_verify.fetch_comments_since", return_value=[]),
            patch("consumer.self_verify.fetch_merged_at", return_value="2031-01-01T00:00:00Z"),
            patch("consumer.self_verify.fetch_merge_sha", return_value=SHA, create=True),
            patch("consumer.self_verify.running_includes", side_effect=lambda s: running and s == SHA, create=True),
            patch("consumer.verify.fetch_issue", return_value={"title": "T", "body": BODY}),
            patch("consumer.verify.fetch_raw_comments", return_value=[]),
            patch("consumer.verify.load_enabled_repos", return_value=frozenset({FLEET})),
            patch("consumer.verify.post_issue_comment", return_value=True) as post,
        ):
            out = verify.verify_from_merged_pr(FLEET, 9, "Refs #5", "main")
        return out, routes, post.call_args[0][2]

    def test_it_stays_open_before_the_running_commit_contains_the_merge(self):
        _, routes, posted = self.run_recheck(running=False)
        self.assertNotIn(("closer", "CLOSE"), routes)
        self.assertEqual(record_in(posted).results[0].status, UNVERIFIABLE)
        self.assertIn(self_verify.NOT_YET_OBSERVED, posted)

    def test_it_closes_once_the_running_commit_contains_the_merge(self):
        out, routes, posted = self.run_recheck(running=True)
        self.assertEqual(record_in(posted).results[0].status, PASS)
        self.assertIn(("closer", "CLOSE"), routes)
        self.assertIn("CLOSE: closed", out)

    def test_a_later_closure_check_with_no_record_gets_the_fleets_own(self):
        prs = [{"number": 9, "mergedAt": "2031-01-01T00:00:00Z", "sha": SHA}]
        for running, closes in ((False, False), (True, True)):
            with (
                self.subTest(running=running),
                closure_world(closer_following_the_record) as (routes, _),
                patch("consumer.self_verify.fetch_closing_prs", return_value=prs),
                patch("consumer.self_verify.running_includes", return_value=running),
                patch("consumer.repos.load_enabled_repos", return_value=frozenset({FLEET})),
            ):
                closure.check_issue_closure(FLEET, 5, "T", BODY, "main")
                self.assertEqual(("closer", "CLOSE") in routes, closes)

    def test_a_verifier_dispatch_for_it_uses_the_fleets_code_not_an_agent(self):
        with (
            patch("consumer.self_verify.current_record", return_value=(9, record((RUNS, PASS)))),
            patch("consumer.verify.post_issue_comment", return_value=True),
            patch("consumer.verify.check_issue_closure", return_value="CLOSE") as closer,
            patch("consumer.verify.run_verifier") as agent,
        ):
            out = verify.verify_live_issue(FLEET, 5, "T", BODY, "main")
        agent.assert_not_called()
        self.assertIn(f"[pass] {RUNS}", closer.call_args.kwargs["extra_evidence"])
        self.assertTrue(out.startswith("VERIFY:"), out)

    def test_the_merge_event_waits_until_the_running_poller_contains_the_merge(self):
        for running in (False, True):
            with (
                self.subTest(running=running),
                patch.object(self_deploy, "running_includes", return_value=running),
                patch("consumer.deploy_gate.fetch_issue", return_value={"body": BODY}),
                patch("consumer.verify.already_verified", return_value=False),
                patch.object(waiting, "wait_on", return_value=True) as wait,
            ):
                out = deploy_gate.wait_for_deploy(FLEET, PR)
            if running:
                self.assertIsNone(out)
                wait.assert_not_called()
            else:
                self.assertIn("waiting on delivered", out)
                self.assertEqual(wait.call_args.kwargs["checks"], [("delivered", (FLEET, SHA))])

    def test_other_fleet_items_do_not_wait_for_a_deploy(self):
        with (
            patch.object(self_deploy, "running_includes", return_value=False),
            patch("consumer.deploy_gate.fetch_issue", return_value={"body": f"## Done when\n- {HEADING}\n"}),
            patch.object(waiting, "wait_on") as wait,
        ):
            self.assertIsNone(deploy_gate.wait_for_deploy(FLEET, PR))
        wait.assert_not_called()


class RecordTest(unittest.TestCase):
    def build(self, item, running=True, shas=(SHA,)):
        with patch("consumer.self_verify.running_includes", return_value=running):
            return self_verify.build_record([item], [], shas).results[0]

    def test_cannot_judge_is_apart_from_not_yet_observed(self):
        self.assertEqual(self.build(VAGUE).status, UNJUDGEABLE)
        self.assertEqual(self.build(HEADING).status, UNVERIFIABLE)
        self.assertEqual(self.build(RUNS, running=False).status, UNVERIFIABLE)
        self.assertEqual(self.build(RUNS, shas=()).status, UNVERIFIABLE)

    def test_an_item_asking_for_more_than_the_commit(self):
        before, after = self.build(COMPOUND, running=False), self.build(COMPOUND)
        self.assertEqual(before.status, UNVERIFIABLE)
        self.assertEqual(after.status, UNJUDGEABLE)
        self.assertIn("does contain merge commit", after.evidence)

    def test_a_parenthesised_extra_requirement_is_not_passed_by_the_commit_check(self):
        for item in (
            "The poller runs the merged commit (and the next dispatch logs no errors).",
            "The poller runs the merged commit (the log shows no errors).",
            "The poller runs the merged commit (#9) (and logs no errors).",
            "The poller runs the merged commit (and `drain()` (the new one) logs no errors).",
        ):
            with self.subTest(item):
                self.assertEqual(self_verify.running_commit_item(item), "part")
                result = self.build(item)
                self.assertEqual(result.status, UNJUDGEABLE)
                self.assertIn("does contain merge commit", result.evidence)

    def test_a_parenthesised_reference_adds_no_requirement(self):
        for ref in ("#953", "PR #953", "issue some-owner/some-repo#961", "commit e2f0639", "`e2f06395`"):
            with self.subTest(ref):
                self.assertEqual(self.build(f"The poller runs the merged commit ({ref}).").status, PASS)

    def test_the_new_status_round_trips_and_is_read_out_of_longer_evidence(self):
        text = record((VAGUE, UNJUDGEABLE, "why"))
        self.assertEqual(parse_record(text).results[0].status, UNJUDGEABLE)
        self.assertEqual(
            record_in(f"triage said\n\n{text}\n\nThe verifier's missing capability:\nx"), parse_record(text)
        )
        self.assertIsNone(record_in("no record"))


class RecordGateTest(unittest.TestCase):
    def check(self, evidence, closer_text, token="CLOSE"):
        with closure_world(lambda *a, **k: (token, closer_text)) as (routes, cannot), \
                patch("consumer.fail_predates_deploy.predates_deploy", return_value=None):  # its read: not predated
            out = closure.check_issue_closure("owner/repo", 5, "T", "body", "main", extra_evidence=evidence)
        return out, routes, cannot

    def test_an_unjudgeable_item_is_met_by_the_closers_quoted_evidence(self):
        text = f'### Own evidence\n- {VAGUE} -- evidence: `journalctl` printed "delivery 42 handled"\n\nVERDICT: CLOSE'
        out, routes, _ = self.check(record((VAGUE, UNJUDGEABLE, "no way")), text)
        self.assertIn(("closer", "CLOSE"), routes)
        self.assertTrue(out.startswith("CLOSE: closed"), out)

    def test_evidence_in_a_fenced_block_counts(self):
        text = f"### Own evidence\n- {VAGUE} -- evidence:\n```\n# log\ndelivery 42 handled\n```\nVERDICT: CLOSE"
        _, routes, _ = self.check(record((VAGUE, UNJUDGEABLE, "no way")), text)
        self.assertIn(("closer", "CLOSE"), routes)

    def test_it_is_not_met_without_quoted_evidence(self):
        for text in (
            "I saw it work.\nVERDICT: CLOSE",
            f"### Own evidence\n- {VAGUE} -- evidence: I saw it work\nVERDICT: CLOSE",
            "### Own evidence\n- another item -- evidence: `ok`\nVERDICT: CLOSE",
            f"### Own evidence\n- {VAGUE}\nVERDICT: CLOSE",
        ):
            with self.subTest(text):
                out, routes, cannot = self.check(record((VAGUE, UNJUDGEABLE, "no way")), text)
                self.assertEqual(routes, [])
                self.assertTrue(out.startswith("UNVERIFIED"), out)
                cannot.assert_called_once()

    def test_a_tried_but_not_observed_item_stays_unverified_whatever_the_closer_quotes(self):
        text = f"### Own evidence\n- {HEADING} -- evidence: `looks fine`\nVERDICT: CLOSE"
        out, routes, cannot = self.check(record((HEADING, UNVERIFIABLE, "not yet observed")), text)
        self.assertEqual(routes, [])
        self.assertTrue(out.startswith("UNVERIFIED"), out)
        self.assertIn(f"[unverifiable] {HEADING}", cannot.call_args[0][6])

    def test_a_fail_is_still_a_gap(self):
        out, routes, _ = self.check(record(("the export button saves", FAIL, "500 from the API")), "VERDICT: CLOSE")
        self.assertNotIn(("closer", "CLOSE"), routes)
        self.assertIn(("closer", "GAPS"), routes)
        self.assertTrue(out.startswith("NOT_CLOSE: 1 gap(s), re-queued"), out)

    def test_an_all_pass_record_closes(self):
        _, routes, _ = self.check(record((RUNS, PASS, "yes")), "VERDICT: CLOSE")
        self.assertIn(("closer", "CLOSE"), routes)

    def test_the_closer_is_told_the_difference(self):
        brief = closure.build_closure_brief("t", "b", Path("/w"), extra_evidence=record((VAGUE, UNJUDGEABLE)))
        agent = (Path(__file__).resolve().parents[1] / ".claude" / "agents" / "closer.md").read_text()
        for text in (brief, agent):
            self.assertIn("[unjudgeable]", text)
            self.assertIn("### Own evidence", text)


class VerifierStillOwedTest(unittest.TestCase):
    """A self-verification record with `[unjudgeable]` entries is not a verifier-agent run: with_fleet_record()
    attaches one to every closure check in the fleet's repo, so the agent was never dispatched."""

    BROWSER = "The dashboard page shows the new column when loaded in a browser."
    ONLY_BROWSER = f"Verified after merge (fleet-owned):\n- {BROWSER}\n"
    MIXED = f"Verified after merge (fleet-owned):\n- {RUNS}\n- {BROWSER}\n"
    NO_BROWSER = "### Missing capability\nbrowser: load the dashboard and read the column\n\nVERDICT: UNVERIFIED"

    @contextlib.contextmanager
    def world(self, closer=None):
        prs = [{"number": 9, "mergedAt": "2031-01-01T00:00:00Z", "sha": SHA}]
        with (
            closure_world(closer or (lambda *a, **k: ("UNVERIFIED", self.NO_BROWSER))) as (routes, cannot),
            patch("consumer.self_verify.fetch_closing_prs", return_value=prs),
            patch("consumer.self_verify.fetch_comments_since", return_value=[]),
            patch("consumer.self_verify.running_includes", return_value=True),
            patch("consumer.repos.load_enabled_repos", return_value=frozenset({FLEET})),
        ):
            yield routes, cannot

    @contextlib.contextmanager
    def agent_world(self, status):
        """The real verify_live_issue(), with the agent's run itself scripted."""

        def agent(argv, **kwargs):
            Path(argv[5]).write_text(record((self.BROWSER, status, "seen")))
            return subprocess.CompletedProcess(argv, 0)

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("consumer.verify.agent_output_path", side_effect=lambda *a: Path(tempfile.mkdtemp(dir=tmp)) / "o"),
            patch("consumer.verify.read_result_text", side_effect=lambda p: Path(p).read_text()),
            patch("consumer.verify.run_bounded", side_effect=agent) as run,
            patch("consumer.verify.agent_env_for", return_value={}),
            patch("consumer.verify.with_browser", side_effect=lambda env: env),
            patch("consumer.verify.agent_timeout_for", return_value=1),
            patch("consumer.verify.checkout_pr", return_value=Path("/nonexistent")),
            patch("consumer.verify.cleanup"),
            patch("consumer.verify.write_dispatch_status"),
            patch("consumer.verify.install_dependencies", return_value=""),
            patch("consumer.verify.env_for", return_value={}),
            patch("consumer.verify.owner_input") as owner,
            patch("consumer.verify.fleet_evidence_for", return_value=""),
            patch("consumer.verify.delivery_gate", return_value=None),
            patch("consumer.verify.core_state_note", return_value=""),
            patch("consumer.verify.post_issue_comment", return_value=True) as post,
        ):
            owner.return_value.section.return_value = ""
            yield run, post

    def test_the_closers_unverified_reaches_the_verifier_agent(self):
        with self.world(), patch("consumer.verify.verify_live_issue", return_value="VERIFY: ran") as verifier:
            out = closure.check_issue_closure(FLEET, 5, "T", self.ONLY_BROWSER, "main")
        verifier.assert_called_once()
        self.assertIn("dispatched verifier", out)

    def test_cannot_verify_does_not_count_the_self_record_as_tried(self):
        text = record((self.BROWSER, UNJUDGEABLE, self_verify.NO_HEADING))
        with patch("consumer.verify.verify_live_issue", return_value="VERIFY: ran") as verifier:
            closure._cannot_verify(FLEET, 5, "T", self.ONLY_BROWSER, "main", "UNVERIFIED", self.NO_BROWSER, text, "c")
        verifier.assert_called_once()

    def test_a_record_without_unjudgeable_entries_still_counts_as_a_run(self):
        self.assertTrue(closure.verifier_ran(FLEET, record((HEADING, UNVERIFIABLE))))
        self.assertTrue(closure.verifier_ran("owner/repo", record((VAGUE, UNJUDGEABLE))))
        self.assertFalse(closure.verifier_ran(FLEET, record((VAGUE, UNJUDGEABLE))))
        self.assertFalse(closure.verifier_ran(FLEET, "chatter"))

    def test_the_agent_runs_once_and_its_record_is_not_dispatched_again(self):
        for status in (UNVERIFIABLE, UNJUDGEABLE):
            with self.subTest(status), self.world() as (_, cannot), self.agent_world(status) as (run, post):
                closure.check_issue_closure(FLEET, 5, "T", self.ONLY_BROWSER, "main")
                run.assert_called_once()
                cannot.assert_called_once()
                self.assertEqual(record_in(post.call_args[0][2]).results[0].status, UNVERIFIABLE)

    def test_beside_a_running_commit_item_the_agent_gets_only_what_the_fleet_cannot_judge(self):
        def closer(workdir, brief, repo, **_):
            passed = f"- [pass] {RUNS}" in brief and f"- [pass] {self.BROWSER}" in brief
            return ("CLOSE", "all met\nVERDICT: CLOSE") if passed else ("UNVERIFIED", self.NO_BROWSER)

        with self.world(closer) as (routes, _), self.agent_world(PASS) as (run, post):
            closure.check_issue_closure(FLEET, 5, "T", self.MIXED, "main")
        run.assert_called_once()
        brief = run.call_args[0][0][4]
        asked = brief.split("Live items to verify")[1]
        self.assertIn(f"- {self.BROWSER}", asked)
        self.assertNotIn(f"- {RUNS}", asked)
        self.assertEqual([r.status for r in record_in(post.call_args[0][2]).results], [PASS, PASS])
        self.assertIn(("closer", "CLOSE"), routes)


class ObservableFormBeforeMergeTest(unittest.TestCase):
    def test_triage_and_the_planner_ask_for_an_observable_form(self):
        agents = Path(__file__).resolve().parents[1] / ".claude" / "agents"
        for name in ("triage.md", "planner.md"):
            with self.subTest(name):
                self.assertIn("observable form", (agents / name).read_text())


class StartupReevaluationTest(unittest.TestCase):
    OLD = (
        f"{verify.marker_for(FLEET, 9)}\n{RECORD_MARKER}\n### Verification record\n\n- [unverifiable] {RUNS}\n"
        f"  - evidence: {self_verify.NO_HEADING}\n"
    )

    def run_pass(self, comments, begin=True, closer="CLOSE: closed"):
        author = {"user": {"login": "biffo-fleet[bot]", "type": "Bot"}}
        with (
            patch("consumer.verify.load_enabled_repos", return_value=frozenset({FLEET})),
            patch.object(waiting, "_gh_json", return_value=[{"number": 902, "labels": []}]),
            patch("consumer.verify.fetch_raw_comments", return_value=[{**author, "body": c} for c in comments]),
            patch("consumer.verify.fetch_issue", return_value={"title": "T", "body": BODY}),
            patch("consumer.escalate._default_branch", return_value="main"),
            patch("consumer.budget.begin_release", return_value=begin),
            patch("consumer.budget.finish_release") as finish,
            patch.object(waiting, "find_record", return_value=(1, {})),
            patch.object(waiting, "_next_step", side_effect=lambda item, rec, step: step()),
            patch("consumer.self_verify.current_record", return_value=(9, record((RUNS, PASS)))),
            patch("consumer.verify.post_issue_comment", return_value=True),
            patch("consumer.verify.check_issue_closure", return_value=closer) as run,
        ):
            out = verify.reevaluate_unjudged_items()
        return out, run, finish

    def test_a_held_item_is_re_evaluated_without_an_owner_comment(self):
        out, closer, finish = self.run_pass([self.OLD])
        closer.assert_called_once()
        self.assertEqual(closer.call_args[0][:2], (FLEET, 902))
        finish.assert_called_once_with(Item(FLEET, 902), verify.REEVALUATION_KEY)
        self.assertEqual(len(out), 1)

    def test_only_once(self):
        _, closer, _ = self.run_pass([self.OLD], begin=False)
        closer.assert_not_called()

    def test_a_closer_with_no_verdict_is_run_again_at_the_next_start(self):
        _, _, finish = self.run_pass([self.OLD], closer="NONE: left open")
        finish.assert_not_called()

    def test_other_waiting_items_are_left_alone(self):
        for body in (
            record((HEADING, UNVERIFIABLE, "not yet observed")),
            record((VAGUE, UNJUDGEABLE, self_verify.NO_HEADING)),
            "chatter",
        ):
            with self.subTest(body):
                _, closer, _ = self.run_pass([body])
                closer.assert_not_called()

    def test_the_startup_waiting_job_runs_it(self):
        with (
            patch.object(waiting, "recheck_all_waiting", return_value=[]),
            patch.object(waiting, "retry_depth_refusals", return_value=[]),
            patch("consumer.verify.reevaluate_unjudged_items", return_value=[]) as run,
            patch.object(waiting, "_gh", return_value=None) as gh,
        ):
            poll._startup_waiting_job()
        run.assert_called_once()
        # #1204: no startup scan of closed issues (it re-fetched every match's comments on each restart)
        self.assertFalse([c for c in gh.call_args_list if "closed" in c.args[1]])


if __name__ == "__main__":
    unittest.main()
