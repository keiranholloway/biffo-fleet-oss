"""#1216: a push the fleet's own git step could not make (a transport fault, a refused ref) or a git commit or push a
signal killed is never a decision for the owner. The implementer retries, then waits on a fleet gap; the builder
retries, then takes its ordinary could-not-fix route; the rebaser waits on a fleet gap; a signal kill during a restart's
drain defers the work (the implementer re-queues it) and parks nothing at needs-human. Outside a drain the builder and
rebaser take a killed step as an ordinary failure, so a step killed every time cannot redeliver without end."""

import subprocess
import unittest

from consumer import implement, pool
from consumer import test_fleet_side_faults as base

GAP = "waiting on gap o/fleet#9"
TRANSPORT = "fatal: unable to access 'https://github.com/o/r.git/': Could not resolve host: github.com"
REF_REFUSAL = " ! [rejected] HEAD -> b (non-fast-forward)\nerror: failed to push some refs"
# fault: the git step that fails, its exit code and its stderr
FAULTS = {
    "transport_fault": ("push", 128, TRANSPORT),
    "ref_refusal": ("push", 1, REF_REFUSAL),
    "push_killed_by_a_signal": ("push", -15, ""),
    "commit_killed_by_a_signal": ("commit", -15, ""),
}
SIGNALS = ("push_killed_by_a_signal", "commit_killed_by_a_signal")


def _implementer_reason(step, code, stderr):
    if code < 0:
        return f"git {step} {implement.INTERRUPTED_PREFIX} (signal {-code}); the fleet was restarting"
    result = subprocess.CompletedProcess([], code, "", stderr)
    return f"git push failed: {implement.push_failure_detail(result)}"


class PushFailuresWaitTest(base._GitStep):
    _rebase = base.RebasePushTest.resolve
    _fix = base.BuilderPushTest.fix
    _implement = base.ImplementerStepTest.implement

    def setUp(self):
        super().setUp()
        self.patched("consumer.implement.route_to_open_pr", new=lambda *a, **k: None)

    def assert_parked_nowhere(self):
        self.assertEqual(self.states, [])
        self.assertEqual(self.posted, [])

    def check_implementer(self, fault):
        step, code, stderr = FAULTS[fault]
        self.gap_wait.return_value = GAP
        requeued = self.patched("consumer.implement.requeue_interrupted", return_value="re-queued")
        runs = self.patched("consumer.implement._run_keeping_work", return_value=("DONE", "done"))
        self._implement(_implementer_reason(step, code, stderr))
        self.assert_parked_nowhere()
        if fault in SIGNALS:
            requeued.assert_called_once()
            self.assertEqual(runs.call_count, 1)
            self.gap_wait.assert_not_called()
        else:
            requeued.assert_not_called()
            self.assertEqual(runs.call_count, 2)  # the retry, then the wait on a fleet gap
            args, kwargs = self.gap_wait.call_args
            self.assertEqual(args[1:3], ("implementer", "RETRIES_EXHAUSTED"))
            self.assertTrue(kwargs["repeated"])

    def check_builder(self, fault):
        step, code, stderr = FAULTS[fault]
        self.gap_wait.return_value = GAP
        run = base.git(**{step: (code, stderr)})
        if fault in SIGNALS:
            self.patched("consumer.self_deploy.restart_requested", return_value=True)
            with self.assertRaises(pool.AgentDeferred):
                self._fix(run)
            self.addCleanup(pool.clear_deferred)
            self.assertEqual(self.builder.call_count, 1)
            self.gap_wait.assert_not_called()
        else:
            self._fix(run)
            self.assertEqual(self.builder.call_count, 2)  # the retry, then _could_not_fix
            args, kwargs = self.gap_wait.call_args
            self.assertEqual(args[1:3], ("builder", "COULD_NOT_FIX"))
        self.assert_parked_nowhere()

    def check_rebaser(self, fault):
        step, code, stderr = FAULTS[fault]
        self.gap_wait.return_value = GAP
        finished = self.patched("consumer.rebase.finish_route")
        self.patched("consumer.rebase.agent_tmp_env", side_effect=base._plain_env)
        self.patched("consumer.rebase._run", side_effect=base.git(**{step: (code, stderr)}))
        self.patched("consumer.rebase.push_env", return_value=({}, None))
        if fault in SIGNALS:
            self.patched("consumer.self_deploy.restart_requested", return_value=True)
            with self.assertRaises(pool.AgentDeferred):
                self._rebase("RESOLVED", None)
            self.addCleanup(pool.clear_deferred)
            self.gap_wait.assert_not_called()
        else:
            self._rebase("RESOLVED", None)
            args, kwargs = self.gap_wait.call_args
            self.assertEqual(args[1:3], ("rebaser", "COULD_NOT_RESOLVE"))
            self.assertTrue(kwargs["repeated"])
            finished.assert_called_once()
        self.assert_parked_nowhere()


    def test_a_builder_step_killed_outside_a_restart_is_an_ordinary_failure_not_a_deferral(self):
        for step in ("push", "commit"):
            with self.subTest(step=step):
                self.patched("consumer.self_deploy.restart_requested", return_value=False)
                self._fix(base.git(**{step: (-9, "")}))  # no AgentDeferred: it is not redelivered
                self.assertFalse(pool.deferred_on_this_thread())
                self.assertEqual(self.builder.call_count, 2)  # the retry, then _could_not_fix: bounded

    def test_a_rebaser_step_killed_outside_a_restart_is_not_a_deferral(self):
        self.patched("consumer.rebase.finish_route")
        self.patched("consumer.rebase.agent_tmp_env", side_effect=base._plain_env)
        self.patched("consumer.rebase._run", side_effect=base.git(push=(-9, "")))
        self.patched("consumer.rebase.push_env", return_value=({}, None))
        self.patched("consumer.self_deploy.restart_requested", return_value=False)
        self._rebase("RESOLVED", None)  # no AgentDeferred: it is not redelivered
        self.assertFalse(pool.deferred_on_this_thread())


def _case(agent, fault):
    def test(self):
        getattr(self, f"check_{agent}")(fault)

    return test


# {transport fault, ref refusal, signal kill} x {implementer, builder, rebaser}
for _agent in ("implementer", "builder", "rebaser"):
    for _fault in FAULTS:
        setattr(PushFailuresWaitTest, f"test_{_agent}_{_fault}", _case(_agent, _fault))


if __name__ == "__main__":
    unittest.main()
