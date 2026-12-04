import json
import threading
import time
import unittest
from unittest import mock

from consumer import liveness, pool, poll, self_deploy, waiting
from consumer.pool import AgentDeferred, Dispatcher, agent_slot

SUITE_BODY = json.dumps({"action": "completed", "repository": {"full_name": "o/r"},
                         "check_suite": {"head_sha": "641912936fc7c418baceb70e30332b8ff5a521fa"}})
ATTRS = {"x-github-event": {"StringValue": "check_suite"}, "x-hub-signature-256": {"StringValue": "x"},
         "x-github-delivery": {"StringValue": "d1"}}


class FakeSqs:
    def __init__(self):
        self.deleted = []

    def delete_message(self, QueueUrl, ReceiptHandle):
        self.deleted.append(ReceiptHandle)


def _message():
    return {"Body": SUITE_BODY, "MessageAttributes": ATTRS, "ReceiptHandle": "h", "MessageId": "m"}


class IntakeTests(unittest.TestCase):
    def setUp(self):
        self.d = Dispatcher(2)
        pool.set_dispatcher(self.d)
        self.addCleanup(pool.set_dispatcher, None)
        for p in (mock.patch.object(poll, "verify", return_value=True),
                  mock.patch.object(poll, "load_enabled_repos", return_value={"o/r"}),
                  mock.patch.object(poll, "record_delivery"),
                  mock.patch("consumer.tmp_hygiene.guard_dispatch", return_value=True)):
            p.start()
            self.addCleanup(p.stop)

    def test_merge_is_attempted_with_every_agent_slot_full(self):
        self.d.acquire_agent()
        self.d.acquire_agent()
        self.assertEqual(self.d.free(), 0)
        merged = []
        with mock.patch.object(waiting, "recheck_check_suite",
                               side_effect=lambda *a, **k: merged.append("merge attempted") or ["MERGED"]):
            start = time.time()
            self.d.submit(poll._process_message, FakeSqs(), "q", "s", _message()).result(5)
        self.assertEqual(merged, ["merge attempted"])
        self.assertLess(time.time() - start, 3)

    def test_agent_waits_for_a_slot_not_the_receive_loop(self):
        self.d.acquire_agent()
        self.d.acquire_agent()
        started = threading.Event()

        def work():
            with agent_slot():
                started.set()

        fut = self.d.submit(work)
        self.assertFalse(started.wait(0.3))
        self.d.release_agent()
        fut.result(5)
        self.assertTrue(started.is_set())

    def test_drain_handles_events_but_starts_no_agent(self):
        self.d.acquire_agent()  # an agent is running
        handled = []
        sqs = FakeSqs()

        def recheck(*a, **k):
            handled.append(1)
            return []

        with mock.patch.object(self_deploy, "restart_requested", return_value=True), \
                mock.patch.object(waiting, "recheck_check_suite", side_effect=recheck):
            self.d.submit(poll._process_message, sqs, "q", "s", _message()).result(5)
            self.assertEqual(handled, [1])
            self.assertEqual(sqs.deleted, ["h"])  # no agent needed: handled and deleted
            started = []

            def needs_agent(*a, **k):
                with agent_slot():
                    started.append(1)

            with mock.patch.object(waiting, "recheck_check_suite", side_effect=needs_agent):
                sqs2 = FakeSqs()
                self.d.submit(poll._process_message, sqs2, "q", "s", _message()).result(5)
            self.assertEqual(started, [])
            self.assertEqual(sqs2.deleted, [])  # left for redelivery
            self.assertEqual(len(self.d.deferred_messages), 1)
        self.assertFalse(self.d.agents_idle())  # the restart waits for the running agent


class SuitePendingTests(unittest.TestCase):
    def test_empty_runner_suite_is_not_pending(self):
        data = {"total_count": 3, "check_suites": [
            {"id": 101455637707, "status": "queued", "conclusion": None, "latest_check_runs_count": 0,
             "app": {"slug": "example-aws-github-runners"}},
            {"id": 1, "status": "completed", "conclusion": "success", "latest_check_runs_count": 4,
             "app": {"slug": "github-actions"}},
            {"id": 2, "status": "completed", "conclusion": "success", "latest_check_runs_count": 1,
             "app": {"slug": "biffo-fleet"}}]}
        with mock.patch.object(waiting, "_gh_json", return_value=data):
            self.assertFalse(waiting._suite_pending("example-org/example-service", "641912936fc7c418baceb70e30332b8ff5a521fa"))
        data["check_suites"][1]["status"] = "in_progress"
        with mock.patch.object(waiting, "_gh_json", return_value=data):
            self.assertTrue(waiting._suite_pending("example-org/example-service", "641912936fc7c418baceb70e30332b8ff5a521fa"))


class LivenessTests(unittest.TestCase):
    def test_stateless_fleet_pr_is_reported(self):
        now = 1_800_000_000.0
        row = {"number": 691, "updatedAt": "2027-01-15T05:00:00Z", "labels": [],
               "author": {"login": "app/biffo-fleet"}}
        three_hours_ago = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 3 * 3600))
        row["updatedAt"] = three_hours_ago
        with mock.patch.object(liveness, "_list", return_value=[]), \
                mock.patch.object(liveness, "_list_prs", return_value=[row]), \
                mock.patch.object(liveness, "repo_at_capacity", return_value=True), \
                mock.patch.object(liveness.lease, "held_names", return_value=[]), \
                mock.patch.object(liveness.lease, "held_since", return_value=None), \
                mock.patch.object(liveness, "queue_oldest_age_seconds", return_value=None):
            lines = liveness.find_stuck(["o/r"], now)
            self.assertEqual(len(lines), 1)
            self.assertIn("o/r#691", lines[0])
            row["labels"] = [{"name": "waiting"}]  # a state label: not stranded
            self.assertEqual(liveness.find_stuck(["o/r"], now), [])
            row["labels"] = []
            row["author"] = {"login": "someone"}  # not a fleet PR
            self.assertEqual(liveness.find_stuck(["o/r"], now), [])

    def test_old_queue_is_reported(self):
        with mock.patch.object(liveness, "queue_oldest_age_seconds", return_value=600.0), \
                mock.patch.object(liveness, "_list", return_value=[]), \
                mock.patch.object(liveness, "_list_prs", return_value=[]), \
                mock.patch.object(liveness, "repo_at_capacity", return_value=True), \
                mock.patch.object(liveness.lease, "held_names", return_value=[]):
            self.assertTrue(any("queue" in l for l in liveness.find_stuck(["o/r"], 1.0)))


class StatelessReleaseTests(unittest.TestCase):
    def test_second_pass_does_not_redispatch(self):
        rows = [{"number": 5, "labels": [], "author": {"login": "app/biffo-fleet"}}]
        attempts = []

        def begin(item, key, agent="release", legacy=None):
            if any(a.get("done") for a in attempts):
                return False
            if not attempts:
                attempts.append({"release": key})
            return True

        def finish(item, key):
            for a in attempts:
                a["done"] = True

        with mock.patch.object(poll, "load_enabled_repos", return_value={"o/r"}), \
                mock.patch.object(waiting, "_gh_json", return_value=rows), \
                mock.patch.object(poll.lease, "held_since", return_value=None), \
                mock.patch.object(poll.budget, "begin_release", side_effect=begin), \
                mock.patch.object(poll.budget, "finish_release", side_effect=finish), \
                mock.patch.object(poll, "fetch_pr", return_value={"state": "OPEN", "labels": [{"name": "waiting"}]}), \
                mock.patch.object(poll, "redispatch_pr", return_value="SURVIVES") as redispatch:
            poll.release_stateless_prs()
            poll.release_stateless_prs()
        redispatch.assert_called_once()

    def test_release_cut_short_by_drain_is_released_again(self):
        """The rebase pushed a new head, the run at it was deferred by the drain, restart."""
        from consumer import pool
        rows = [{"number": 5, "labels": [], "author": {"login": "app/biffo-fleet"}}]
        attempts = []

        def begin(item, key, agent="release", legacy=None):
            if any(a.get("done") for a in attempts):
                return False
            if not attempts:
                attempts.append({"release": key})
            return True

        def finish(item, key):
            for a in attempts:
                a["done"] = True

        pr = {"state": "OPEN", "labels": []}
        runs = []

        def redispatch(repo, number, context):
            runs.append(1)
            if len(runs) == 1:  # the first startup: deferred by the drain, PR left without a state
                try:
                    pool.defer("self-deploy draining")
                except pool.AgentDeferred:
                    pass
            else:  # the next startup: the run ends with a state
                pr["labels"] = [{"name": "waiting"}]
            return "SURVIVES"

        with mock.patch.object(poll, "load_enabled_repos", return_value={"o/r"}), \
                mock.patch.object(waiting, "_gh_json", return_value=rows), \
                mock.patch.object(poll.lease, "held_since", return_value=None), \
                mock.patch.object(poll.budget, "begin_release", side_effect=begin), \
                mock.patch.object(poll.budget, "finish_release", side_effect=finish), \
                mock.patch.object(poll, "fetch_pr", side_effect=lambda *a, **k: pr), \
                mock.patch.object(poll, "redispatch_pr", side_effect=redispatch):
            try:
                poll.release_stateless_prs()
                self.assertFalse(any(a.get("done") for a in attempts))
                poll.release_stateless_prs()
                self.assertEqual(len(runs), 2)
                self.assertTrue(attempts[0].get("done"))
                poll.release_stateless_prs()
                self.assertEqual(len(runs), 2)
            finally:
                pool.clear_deferred()


class FleetLoginShapeTests(unittest.TestCase):
    """The App's login as each real call returns it."""

    def test_every_shape_is_recognised(self):
        from consumer.owner_comments import is_fleet_actor, is_fleet_login
        graphql = {"author": {"login": "biffo-fleet", "__typename": "Bot"}}  # GraphQL
        rest = [{"user": {"login": "biffo-fleet[bot]", "type": "Bot"}}]  # REST comments API
        pr_list = [{"author": {"login": "app/biffo-fleet"}}]  # gh pr list --json author
        self.assertTrue(is_fleet_actor(graphql["author"]))
        self.assertTrue(is_fleet_actor(rest[0]["user"]))
        self.assertFalse(is_fleet_login("biffo-fleet"))  # `--json comments` drops "[bot]": not identifiable
        self.assertTrue(is_fleet_login(pr_list[0]["author"]["login"]))
        self.assertFalse(is_fleet_login("app/someone-else"))
        self.assertFalse(is_fleet_login(None))


if __name__ == "__main__":
    unittest.main()
