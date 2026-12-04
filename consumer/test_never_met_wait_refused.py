"""A wait whose check already reports it can never be met is not recorded (the #78 loop)."""
import unittest
from unittest.mock import patch

from consumer import waiting
from consumer.transition import Item

ITEM = Item("o/r", 78)
A = "a" * 40
B = "b" * 40
DISABLED = {"ok": False, "failed": True, "evidence": "deploy.yml: the workflow is disabled_manually, so no run will come"}
RUNNING = {"ok": False, "evidence": "deploy.yml: a run is in progress"}


def _fake(result):
    def workflow_succeeded(repo, workflow, sha):
        return result(repo, workflow, sha)
    return workflow_succeeded


def run_wait(result, check, recorded=None):
    refusals = []
    rec = {"checks": recorded} if recorded else None
    with patch("consumer.waiting.load_enabled_repos", return_value=["o/r"]), \
            patch("consumer.waiting._gh", return_value=None), \
            patch("consumer.waiting._runnable_checks", side_effect=lambda c: (c, False, "")), \
            patch("consumer.checks.workflow_lookup", return_value=("ok", "deploy.yml")), \
            patch("consumer.waiting.find_record", return_value=(1 if rec else None, rec)), \
            patch("consumer.checks.workflow_succeeded", new=_fake(result)) as ev, \
            patch("consumer.waiting._write_record", return_value=True) as write, \
            patch("consumer.waiting._ensure_waiting_label"), patch("consumer.waiting.transition", return_value=True), \
            patch("consumer.waiting._validate"):
        ok = waiting.wait_on(ITEM, [], waiting.CLOSER_PENDING_REASON, checks=[check], on_refusal=refusals.append)
    return ok, refusals, write, ev


class NeverMetTest(unittest.TestCase):
    def test_a_disabled_workflow_is_not_recorded_and_is_handed_back_with_the_evidence(self):
        ok, refusals, write, _ = run_wait(lambda *a: DISABLED, ("workflow_succeeded", ("o/r", "deploy.yml", A)))
        self.assertFalse(ok)
        write.assert_not_called()
        self.assertIn("disabled_manually", refusals[0])

    def test_the_78_sequence_refuses_the_second_wait_at_a_newer_sha(self):
        ok, refusals, write, _ = run_wait(lambda *a: DISABLED, ("workflow_succeeded", ("o/r", "deploy.yml", B)),
                                          recorded=[("workflow_succeeded", ("o/r", "deploy.yml", A))])
        self.assertFalse(ok)
        write.assert_not_called()
        self.assertTrue(refusals)

    def test_a_new_sha_after_a_recorded_failed_check_is_refused_even_if_it_is_pending(self):
        def result(repo, wf, sha):
            return DISABLED if sha == A else RUNNING
        ok, refusals, write, _ = run_wait(result, ("workflow_succeeded", ("o/r", "deploy.yml", B)),
                                          recorded=[("workflow_succeeded", ("o/r", "deploy.yml", A))])
        self.assertFalse(ok)
        write.assert_not_called()
        self.assertIn("differs only in sha", refusals[0])

    def test_an_ordinary_pending_check_is_still_recorded(self):
        ok, refusals, write, _ = run_wait(lambda *a: RUNNING, ("workflow_succeeded", ("o/r", "deploy.yml", A)))
        self.assertTrue(ok)
        self.assertEqual(refusals, [])
        write.assert_called_once()


if __name__ == "__main__":
    unittest.main()
