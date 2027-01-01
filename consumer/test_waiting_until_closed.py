"""A wait on a target read as open is never released at once because is_met() already counts it.

An implementer's `### Blocked by` an open, post-merge `waiting` issue whose PR had merged logged "waits on",
then went straight back to `ready`, so the same block was dispatched until the budget was spent. Such a target is
now also recorded as `check(issue_closed, <ref>)`. Other waits keep the rule that a merged PR releases the waiter.
"""

import json
import unittest
from pathlib import Path
from unittest.mock import patch

from consumer import run_item
from consumer import implement, open_pr_dependency, precondition, waiting
from consumer.owner_comments import OwnerInput
from consumer.test_waiting import REPO, FakeGitHub, cp
from consumer.transition import KIND_EPIC, Item

WAITER, TARGET = 905, 902
REF = f"{REPO}#{TARGET}"
HELD = [("issue_closed", (REF,))]
BLOCKED = f"This is blocked.\n\n### Blocked by\n{REF}\n\nVERDICT: COULD_NOT_COMPLETE"


class RecordingGitHub(FakeGitHub):
    """FakeGitHub whose records keep every extra field (checks), with `issue_closed` read from it."""

    def find_record(self, item):
        i = self.issues.get((item.repo, item.number))
        if not i or not (i["targets"] or i.get("extras")):
            return None, None
        return 1, {"targets": list(i["targets"]), "reason": i.get("reason", ""), **i.get("extras", {})}

    def write_record(self, item, cid, targets, reason, **extras):
        super().write_record(item, cid, targets, reason)
        self.issues[(item.repo, item.number)]["extras"] = {k: v for k, v in extras.items() if v}
        return True

    def checks_gh(self, args, repo, env=None):
        owner_repo, number = args[1].removeprefix("repos/").split("/issues/")
        return cp(out=json.dumps({"state": self.issues[(owner_repo, int(number))]["state"]}))

    def checks_of(self, number):
        return self.issues[(REPO, number)].get("extras", {}).get("checks", [])

    def patches(self):
        return super().patches() + [
            patch("consumer.checks._gh", side_effect=self.checks_gh),
            patch("consumer.pool.submit_background", side_effect=lambda fn, *a: fn(*a)),
            patch("consumer.issue_state.current_issue_labels", side_effect=self.current_labels),
            patch("consumer.waiting._open_escalated", return_value=[]),
            patch("consumer.waiting._open_waiting_prs", return_value=[]),
        ]


def github(post_merge=True, **waiter):
    target = (
        {"labels": ["waiting"], "targets": [(REPO, 911)], "reason": waiting.POST_MERGE_REASON} if post_merge else {}
    )
    return RecordingGitHub(
        {
            (REPO, WAITER): {"labels": ["fleet-in-progress"], **waiter},
            (REPO, TARGET): target,
            (REPO, 911): {"state": "closed", "is_pr": True},
        }
    )


class ImplementerBlockTest(unittest.TestCase):
    def _implement(self):
        with (
            patch("consumer.implement.route_to_open_pr", return_value=None),
            patch("consumer.extensions.classify_issue", return_value=None),
            patch("consumer.extensions.wait_before_implement", return_value=None),
            patch("consumer.implement.checkout_new_branch", return_value=(Path("/fake-workdir"), "fleet/x")),
            patch("consumer.implement.cleanup"),
            patch("consumer.implement.install_dependencies", return_value="ok"),
            patch("consumer.implement.env_for", return_value={}),
            patch("consumer.implement.owner_input", return_value=OwnerInput([], "")),
            patch("consumer.implement.fetch_referenced_specs_section", return_value=""),
            patch("consumer.implement.fetch_gaps_section", return_value=""),
            patch("consumer.implement.fetch_requeued_gaps", return_value=None),
            patch("consumer.implement._prior_failure_section", return_value=""),
            patch("consumer.implement._saved_work_section", return_value=""),
            patch("consumer.implement.default_branch_ci_evidence", return_value=""),
            patch("consumer.implement.write_dispatch_status"),
            patch("consumer.implement.apply_route") as route,
            patch("consumer.implement.run_implement", return_value=("COULD_NOT_COMPLETE", BLOCKED)) as run,
        ):
            outcome = implement.implement_issue(REPO, WAITER, "t", "b", "main")
        return outcome, run, route

    def test_an_open_post_merge_target_with_a_merged_pr_is_waited_on_until_it_closes(self):
        with github() as gh:
            self.assertTrue(waiting.is_met((REPO, TARGET), REPO))  # the disagreement's precondition
            outcome, run, route = self._implement()
            for _ in range(2):  # the check pass: nothing releases it, so no implementer is dispatched again
                waiting.recheck(Item(REPO, WAITER))

            self.assertEqual(gh.issues[(REPO, WAITER)]["labels"], ["waiting"])
            self.assertEqual(gh.issues[(REPO, WAITER)]["targets"], [(REPO, TARGET)])
            self.assertEqual(gh.checks_of(WAITER), HELD)
            self.assertNotIn((REPO, WAITER, "ready"), gh.transitions)
        run.assert_called_once()
        route.assert_not_called()
        self.assertIn(f"blocked by open {REF}, waiting on it", outcome)

    def test_it_is_released_once_when_that_issue_closes(self):
        with github() as gh:
            self._implement()
            gh.issues[(REPO, TARGET)]["state"] = "closed"
            waiting.recheck_waiters(REPO, TARGET)
            waiting.recheck_waiters(REPO, TARGET)
            waiting.recheck(Item(REPO, WAITER))

            self.assertEqual(gh.transitions.count((REPO, WAITER, "ready")), 1)
            self.assertEqual((gh.issues[(REPO, WAITER)]["targets"], gh.checks_of(WAITER)), ([], []))

    def test_a_block_on_an_ordinary_open_issue_records_the_wait_as_before(self):
        with github(post_merge=False) as gh:
            outcome, run, _ = self._implement()

            self.assertEqual(gh.issues[(REPO, WAITER)]["labels"], ["waiting"])
            self.assertEqual(gh.issues[(REPO, WAITER)]["targets"], [(REPO, TARGET)])
            self.assertEqual(gh.checks_of(WAITER), [])
        run.assert_called_once()
        self.assertIn("waiting on it", outcome)


class OtherWaitsTest(unittest.TestCase):
    def test_an_ordinary_dependency_on_an_issue_whose_pr_merged_is_still_released(self):
        with github() as gh:
            self.assertTrue(waiting.wait_on(Item(REPO, WAITER), [TARGET], "Waiting on a prerequisite"))

            self.assertEqual(gh.issues[(REPO, WAITER)]["labels"], ["ready"])
            self.assertEqual((gh.issues[(REPO, WAITER)]["targets"], gh.checks_of(WAITER)), ([], []))

    def test_a_failure_blocked_by_block_on_an_issue_or_pr_waits_until_it_closes(self):
        for kind in ("issue", "pr"):
            for detail in (BLOCKED, f"We are blocked by #{TARGET}, which is still open."):
                with self.subTest(kind=kind, detail=detail), github() as gh:
                    out = precondition.resolve(Item(REPO, WAITER, kind), "builder", "COULD_NOT_FIX", detail=detail)

                    self.assertEqual(out, f"waiting on {REF}")
                    self.assertEqual(gh.issues[(REPO, WAITER)]["labels"], ["waiting"])
                    self.assertEqual(gh.checks_of(WAITER), HELD)

    def test_a_found_gap_issue_that_is_already_met_is_waited_on_until_it_closes(self):
        with (
            github() as gh,
            patch("consumer.capability_gap.FLEET_REPO", REPO),
            patch("consumer.precondition._file_gap", return_value=TARGET),
        ):
            out = precondition.resolve(
                Item(REPO, WAITER),
                "closer",
                "UNVERIFIED",
                detail="### Blocked by\nCondition: gap: cannot read the page",
            )

            self.assertEqual(out, f"waiting on gap {REF}")
            self.assertEqual(gh.issues[(REPO, WAITER)]["labels"], ["waiting"])
            self.assertEqual(gh.checks_of(WAITER), HELD)

    @patch("consumer.open_pr_dependency._pr_held_live", new=lambda *a, **k: False)  # the PR is read: not held
    def test_a_release_prerequisite_resolved_to_an_open_issue_waits_until_it_closes(self):
        with (
            github() as gh,
            patch("consumer.open_pr_dependency._run", return_value=cp()),
            patch("consumer.open_pr_dependency.env_for", return_value={}),
        ):
            self.assertTrue(open_pr_dependency.depend_on_target(REPO, WAITER, f"#{TARGET}", until_closed=True))

            self.assertEqual(gh.issues[(REPO, WAITER)]["labels"], ["waiting"])
            self.assertEqual(gh.checks_of(WAITER), HELD)

    def test_a_closer_wait_does_not_run_the_closer_again_until_the_target_closes(self):
        with github() as gh, patch("consumer.closure.recheck_closure", return_value="ran") as closer:
            waiting.wait_on(Item(REPO, WAITER), [TARGET], waiting.CLOSER_PENDING_REASON, until_closed=True)
            waiting.recheck(Item(REPO, WAITER))
            closer.assert_not_called()

            gh.issues[(REPO, TARGET)]["state"] = "closed"
            waiting.recheck(Item(REPO, WAITER))
            closer.assert_called_once_with(REPO, WAITER, trigger=run_item.MET_WAIT)

    def test_dropping_a_closer_edge_to_break_a_cycle_drops_its_hold_too(self):
        with github(post_merge=False) as gh, patch("consumer.closure.recheck_closure", return_value="ran"):
            gh.issues[(REPO, TARGET)]["labels"] = ["waiting"]
            gh.issues[(REPO, TARGET)].update(
                targets=[(REPO, WAITER)],
                reason=waiting.CLOSER_PENDING_REASON,
                extras={"checks": [("issue_closed", (f"{REPO}#{WAITER}",))]},
            )
            self.assertTrue(waiting.wait_on(Item(REPO, WAITER), [TARGET], "blocked by open", until_closed=True))

            self.assertEqual((gh.issues[(REPO, TARGET)]["targets"], gh.checks_of(TARGET)), ([], []))

    def test_an_epic_does_not_run_its_closure_while_a_held_target_is_open(self):
        with github() as gh, patch("consumer.epic.check_epic_completion", return_value="checked") as completion:
            waiting.wait_on(Item(REPO, WAITER, KIND_EPIC), [TARGET], waiting.CLOSER_PENDING_REASON, until_closed=True)
            gh.issues[(REPO, WAITER)]["labels"] = ["waiting", "epic"]
            waiting.recheck(Item(REPO, WAITER))
            completion.assert_not_called()

            gh.issues[(REPO, TARGET)]["state"] = "closed"
            waiting.recheck(Item(REPO, WAITER))
            completion.assert_called_once_with(REPO, WAITER)


if __name__ == "__main__":
    unittest.main()
