"""Fleet fault issues are held for the owner (`needs-human`), never `ready` (#1524 M1)."""

import contextlib
import io
import unittest
from unittest.mock import patch

from consumer import (
    bounds,
    capability_gap,
    closure,
    could_not_run,
    credentials,
    deploy_gate,
    epic,
    escalate,
    liveness,
    no_verdict,
    owner_only,
    poll,
    precondition,
    retry,
    startup_migration,
    toolchain,
    waiting,
)
from consumer.test_could_not_run import SECTION, GhCase
from consumer.transition import Item

FLEET = "o/fleet"
HELD = "needs-human"
TITLE = "FLEET FAULT (Standard): x"


class FilingTest(GhCase):
    def setUp(self):
        super().setUp()
        self.states = []
        for target, kw in (
            (
                "consumer.transition.transition",
                {
                    "new": lambda item, state, *a, **k: (
                        self.states.append((item.repo, item.number, state)) or True
                    )
                },
            ),
            ("consumer.escalate.FLEET_REPO", {"new": FLEET}),
        ):
            p = patch(target, **kw)
            p.start()
            self.addCleanup(p.stop)

    def test_every_filing_site_holds_what_it_files(self):
        sites = {
            "could_not_run": lambda: could_not_run.report("o/r", 7, SECTION, "builder"),
            "toolchain": lambda: toolchain._file_runtime_fault(
                "o/r", "node 24 declared, 20 installed"
            ),
            "escalate": lambda: escalate.file_fault_gap(
                escalate.host_resource_fault("disk full")
            ),
            "precondition": lambda: precondition._file_gap(
                Item("o/r", 1), TITLE, "boom"
            ),
            "no_verdict": lambda: no_verdict._file_gap(
                no_verdict.GAP_TITLE, "o/r#1", "closer", "timeout", None
            ),
            "retry": lambda: retry._file(retry.GAP_TITLE, Item("o/r", 1), "why"),
            "credentials": lambda: credentials._file_missing_readonly_issue(
                "o/r", "no key"
            ),
            "bounds": lambda: bounds.enforce(
                "issue_states", "not-a-state-1524", "test", "o/r", 1
            ),
        }
        for name, file in sites.items():
            with self.subTest(name), contextlib.redirect_stdout(io.StringIO()):
                self.gh.issues.clear()
                self.states.clear()
                file()
                self.assertEqual(len(self.gh.issues), 1)
                self.assertEqual(self.states, [(FLEET, 1, HELD)])

    def test_a_repeat_and_a_report_that_is_no_fault_write_no_state(self):
        capability_gap.file_capability_gap(TITLE, "b")
        self.states.clear()
        capability_gap.file_capability_gap(TITLE, "b")
        capability_gap.file_capability_gap(liveness.TITLE, "b")
        self.assertEqual(self.states, [])


def fault(number=5, labels=("ready",), title=TITLE):
    return {
        "number": number,
        "title": title,
        "body": "b",
        "labels": [{"name": n} for n in labels],
        "updatedAt": "2000-01-01T00:00:00Z",
        "comments": [],
    }


class HeldTest(unittest.TestCase):
    def patched(self, target, **kw):
        p = patch(target, **kw)
        mock = p.start()
        self.addCleanup(p.stop)
        return mock

    def setUp(self):
        self.patched("consumer.capability_gap.FLEET_REPO", new=FLEET)

    def test_open_held_items_ready_or_without_a_state_are_corrected_once(self):
        def row(number, labels, title=TITLE, body="b"):
            return {"number": number, "title": title, "body": body, "labels": labels}

        finding = f"{capability_gap.HELD_ROUND}Low"
        rows = {
            FLEET: [
                row(5, ["ready"]),
                row(6, ["ready"], title="An ordinary issue"),
                row(7, []),  # filed by hand, or its label write failed
                row(8, [], title="An ordinary issue"),
                row(9, ["waiting"]),
                row(10, [HELD]),
            ],
            "o/r": [row(3, ["bug"], title="A finding", body=finding), row(4, [])],
        }

        def move(item, state):
            next(r for r in rows[item.repo] if r["number"] == item.number)["labels"] = [
                state
            ]
            return True

        self.patched("consumer.capability_gap.list_open_issues", new=rows.get)
        self.patched("consumer.intake.may_reuse", return_value=True)
        write = self.patched("consumer.transition.transition", side_effect=move)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                startup_migration.hold_unheld_items(["o/r"]),
                [f"{FLEET}#5", f"{FLEET}#7", "o/r#3"],
            )
            self.assertEqual(startup_migration.hold_unheld_items(["o/r"]), [])
        self.assertEqual(
            [c.args for c in write.call_args_list],
            [(Item(FLEET, 5), HELD), (Item(FLEET, 7), HELD), (Item("o/r", 3), HELD)],
        )

    def test_an_unreadable_repo_does_not_stop_the_correction_of_the_rest(self):
        rows = [{"number": 7, "title": TITLE, "body": "b", "labels": []}]
        self.patched(
            "consumer.capability_gap.list_open_issues",
            new=lambda repo: rows if repo == FLEET else None,
        )
        self.patched("consumer.intake.may_reuse", return_value=True)
        self.patched("consumer.capability_gap.hold_fault", return_value=True)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                startup_migration.hold_unheld_items(["a/unread"]), [f"{FLEET}#7"]
            )

    def test_the_startup_reroute_leaves_a_held_fault(self):
        self.patched(
            "consumer.waiting._gh_json",
            side_effect=lambda repo, args: (
                [fault(labels=(HELD,))] if args[0] == "issue" else []
            ),
        )
        self.patched("consumer.waiting._intake_rows", new=lambda repo, rows: rows)
        self.patched("consumer.waiting._intake_pr_rows", new=lambda repo, rows: rows)
        seen = self.patched("consumer.precondition.with_comments", return_value=[])
        precondition.reroute_needs_human([FLEET])
        self.assertEqual([c.args[1] for c in seen.call_args_list], [[], []])

    def test_triage_and_the_owners_comment_dispatch_nothing(self):
        self.patched("consumer.waiting.migrate_issue", return_value=False)
        self.patched("consumer.poll._is_waiting", return_value=False)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(
                poll.dispatch_issue_triage(FLEET, 5, TITLE, "b", "main").startswith(
                    "SKIPPED"
                )
            )
        dispatch = self.patched("consumer.poll._stalled_choice")
        self.patched("consumer.intake.require", return_value=True)
        self.patched("consumer.poll._owner_reply_labels", return_value={HELD})
        self.patched("consumer.poll._issue_closed", return_value=False)
        issue = {"title": TITLE, "body": "b", "default_branch": "main"}
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(poll.owner_reply(Item(FLEET, 5), {"body": "yes"}, issue))
        dispatch.assert_not_called()

    def test_met_waits_do_not_release_a_held_fault(self):
        record = {"stall": {"escalated_at": 1}, "targets": [[FLEET, 9]]}
        self.patched("consumer.waiting.find_record", return_value=(1, record))
        self.patched("consumer.waiting._gh_json", return_value=fault(labels=(HELD,)))
        write = self.patched("consumer.waiting.transition")
        self.assertIn("held", waiting._release_escalated(Item(FLEET, 5)))
        write.assert_not_called()

    def test_a_waiting_fault_whose_wait_clears_is_held_not_readied(self):
        record = {"targets": [[FLEET, 9]]}
        self.patched(
            "consumer.waiting.current_issue_view", return_value=(False, {"waiting"})
        )
        self.patched("consumer.waiting.find_record", return_value=(1, record))
        self.patched("consumer.waiting._unmet_targets", return_value=[])
        self.patched(
            "consumer.waiting._gh_json", return_value=fault(labels=("waiting",))
        )
        self.patched("consumer.waiting._clear")
        ready = self.patched("consumer.waiting.transition")
        hold = self.patched("consumer.capability_gap.hold_fault", return_value=True)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                waiting._recheck_issue(Item(FLEET, 5)), "held for the owner"
            )
        hold.assert_called_once_with(5)
        ready.assert_not_called()

    def test_no_wait_route_runs_an_agent_on_a_held_fault(self):
        records = {
            "closer wait": {"reason": waiting.CLOSER_PENDING_REASON},
            "post-merge wait": {"reason": waiting.POST_MERGE_REASON},
            "upstream wait": {"reason": waiting.UPSTREAM_WAIT_REASON},
            "deploy wait, check pending": {
                "reason": deploy_gate.wait_reason(3, "main"),
                "checks": [["delivered", [FLEET, "abc"]]],
            },
            "no-verdict wait": {"no_verdict": {"closer": {}}},
            "failed check": {
                "reason": waiting.CLOSER_PENDING_REASON,
                "checks": [["run_succeeded", [FLEET, "ci", "abc"]]],
            },
        }
        self.patched(
            "consumer.waiting.current_issue_view", return_value=(False, {"waiting"})
        )
        self.patched("consumer.waiting._unmet_targets", return_value=[])
        self.patched(
            "consumer.waiting.check_met",
            side_effect=lambda c: waiting.FAILED if c[0] == "run_succeeded" else False,
        )
        self.patched(
            "consumer.waiting._gh_json", return_value=fault(labels=("waiting",))
        )
        self.patched("consumer.waiting._clear")
        step = self.patched("consumer.waiting._next_step")
        ready = self.patched("consumer.waiting.transition")
        self.patched("consumer.capability_gap.hold_fault", return_value=True)
        for name, record in records.items():
            with self.subTest(name), contextlib.redirect_stdout(io.StringIO()):
                record = {**record, "targets": [[FLEET, 9]]}
                with patch("consumer.waiting.find_record", return_value=(1, record)):
                    self.assertEqual(
                        waiting._recheck_issue(Item(FLEET, 5)), "held for the owner"
                    )
        step.assert_not_called()
        ready.assert_not_called()

    def test_no_closer_runs_on_a_fault(self):
        run = self.patched("consumer.closure._closure_check")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(
                closure.check_issue_closure(FLEET, 5, TITLE, "b", "main").startswith(
                    "SKIPPED"
                )
            )
        run.assert_not_called()

    def test_the_check_pass_writes_no_checklist_for_a_held_fault(self):
        body = "There is no code to build, so do not dispatch an implementer."
        rows = [
            {**fault(labels=(HELD,)), "body": body},
            {**fault(6, labels=(HELD,), title="An owner action"), "body": body},
        ]
        self.patched("consumer.waiting._gh_json", return_value=rows)
        self.patched("consumer.intake.may_work_issue", return_value=True)
        run = self.patched("consumer.owner_only._post_missing", return_value=None)
        self.assertEqual(owner_only.post_missing_checklists([FLEET]), [])
        run.assert_called_once_with(FLEET, 6, "An owner action", body)

    def test_no_planner_runs_on_a_fault(self):
        checkout = self.patched("consumer.epic.checkout_pr")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(
                epic.dispatch_planner(
                    FLEET, 5, TITLE, "b", "main", amendment="again"
                ).startswith("SKIPPED")
            )
        checkout.assert_not_called()

    def test_a_merged_pr_referring_to_a_fault_runs_no_post_merge_step(self):
        self.patched("consumer.self_deploy.restart_requested", return_value=False)
        self.patched("consumer.intake.require", return_value=True)
        self.patched("consumer.intake.require_pr", return_value=True)
        self.patched("consumer.closure.fetch_issue", return_value=fault(labels=(HELD,)))
        deploy = self.patched("consumer.deploy_gate.wait_for_deploy")
        verify = self.patched("consumer.poll.verify_from_merged_pr")
        close = self.patched("consumer.poll.check_closure_from_merged_pr")
        pr = {"number": 3, "body": "Refs #5", "base": {"ref": "main"}, "head": {}}
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertIn("SKIPPED", poll.run_post_merge(FLEET, pr, "test"))
        for dispatch in (deploy, verify, close):
            dispatch.assert_not_called()

    def test_liveness_lists_neither_the_fault_nor_its_waiters(self):
        waiter = {"number": 8, "comments": []}
        self.patched(
            "consumer.liveness._list_items",
            side_effect=lambda repo, label: (
                [fault(labels=(HELD,))] if label == HELD else [waiter]
            ),
        )
        self.patched(
            "consumer.waiting.record_from_comments",
            return_value={"targets": [[FLEET, 5]]},
        )
        self.patched(
            "consumer.waiting._gh_json",
            side_effect=lambda repo, args: (
                []
                if args[1].endswith("/comments")
                else {**fault(labels=(HELD,)), "state": "open"}
            ),
        )
        self.assertEqual(liveness.stuck_waits_and_parks(FLEET), [])
        self.patched("consumer.liveness.in_progress_count", return_value=0)
        self.patched("consumer.liveness._list", return_value=[fault()])
        self.patched("consumer.liveness._list_prs", return_value=[])
        self.patched("consumer.liveness.stuck_waits_and_parks", return_value=[])
        self.patched("consumer.liveness.unheld_claims", return_value=[])
        with contextlib.redirect_stdout(io.StringIO()):
            found = liveness.find_stuck([FLEET])
        self.assertEqual([line for line in found if f"{FLEET}#5" in line], [])

    def test_closing_a_held_fault_releases_its_waiter(self):
        info = {
            "state": "closed",
            "labels": [HELD],
            "is_pr": False,
            "merged": False,
            "comments": [],
        }
        self.patched("consumer.liveness._target_info", return_value=info)
        self.assertIsNone(liveness._target_dead((FLEET, 5)))
        self.patched("consumer.waiting.read_target", return_value=info)
        self.assertTrue(waiting.is_met((FLEET, 5), "o/r"))


if __name__ == "__main__":
    unittest.main()
