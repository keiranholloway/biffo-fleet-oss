"""Stalled wait chains (consumer/stall.py): replay of the 2026-10-11 chain behind biffo-template#2485."""
import time
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from consumer import stall, waiting

T0 = datetime(2026, 10, 11, 12, 0, tzinfo=timezone.utc).timestamp()
H = 3600
ROOT = ("example-owner/biffo-template", 2485)
CHECK = ("release_published", ("example-owner/biffo-template", "core-v0.429.0"))
ABSENT = "release_published(example-owner/biffo-template, core-v0.429.0): the tag is pushed; waiting on publish-cli.yml"


def node(repo, number, targets=(), checks=(), labels=("waiting",), **rec):
    r = {"targets": list(targets), "reason": "", **rec}
    if checks:
        r["checks"] = list(checks)
    return {"repo": repo, "number": number, "labels": set(labels), "rec": r}


class World:
    """The records of the chain, written back by update_record so successive passes see them."""

    def __init__(self):
        S = "example-owner/biffo-plugin-idea-scout"
        self.nodes = {
            ROOT: node(*ROOT, checks=[CHECK]),
            (S.lower(), 197): node(S, 197, [ROOT]),
            (S.lower(), 187): node(S, 187, [ROOT]),
            (S.lower(), 178): node(S, 178, [(S, 197)]),
            ("example-owner/biffo-agent-config", 1): node("example-owner/biffo-agent-config", 1, [(S, 187)]),
            ("example-owner/biffo-fleet", 658): node("example-owner/biffo-fleet", 658, [(S, 178)]),
        }
        # keys are lower-cased in the graph
        self.nodes = {stall._key(*k): v for k, v in self.nodes.items()}
        self.now = T0
        self.evidence = ABSENT
        self.changed = T0
        self.parked = []
        self.check_state = False  # waiting.check_met of the root's check
        self.dispatched = []

    def run(self):
        def update(item, **ch):
            n = self.nodes[stall._key(item.repo, item.number)]
            for k, v in ch.items():
                if v:
                    n["rec"][k] = v
                else:
                    n["rec"].pop(k, None)
            return True

        def park(item, body):
            self.parked.append((item.number, body))
            self.nodes[stall._key(item.repo, item.number)]["labels"] = {"needs-human"}
            return True

        with patch("consumer.stall.time.time", lambda: self.now), \
                patch("consumer.stall._load", lambda repos: {k: v for k, v in self.nodes.items()
                                                             if "waiting" in v["labels"]}), \
                patch("consumer.stall._state_changed_at", lambda r, n: self.changed), \
                patch("consumer.stall._evidence", lambda c: self.evidence), \
                patch("consumer.waiting.update_record", update), \
                patch("consumer.waiting.check_met", lambda c: self.check_state), \
                patch("consumer.stall._dispatch_ready", lambda t: self.dispatched.append(t) or True), \
                patch("consumer.waiting._park", park):
            return stall.escalate_stalled(["example-owner/biffo-template"])


class StallTest(unittest.TestCase):
    def test_replay(self):
        """The chain behind biffo-template#2485 at 48h: the wait is external, so nothing is handed over."""
        w = World()
        w.now = T0 + 1 * H
        self.assertEqual(w.run(), [])  # baseline evidence recorded
        w.now = T0 + 47 * H
        self.assertEqual(w.run(), [])
        w.now = T0 + 48 * H
        self.assertEqual(w.run(), [])
        self.assertEqual(w.parked, [])  # A4(c): stays waiting
        self.assertTrue(w.nodes[ROOT]["rec"]["stall"]["shown_at"])  # shown on the dashboard
        for n in (197, 187, 178):
            self.assertIn("waiting", w.nodes[("example-owner/biffo-plugin-idea-scout", n)]["labels"])

    def test_impossible_root_is_the_redesign_or_close_decision(self):
        w = World()
        w.now = T0 + 1 * H
        w.run()
        w.check_state = waiting.FAILED
        w.now = T0 + 48 * H
        out = w.run()
        self.assertEqual(len(out), 1)
        self.assertEqual([n for n, _ in w.parked], [2485])
        body = w.parked[0][1]
        self.assertIn("release_published(example-owner/biffo-template, core-v0.429.0)", body)
        self.assertIn("Items waiting behind it: 5", body)
        for old in ("Re-run", "Keep waiting 48h", "Close as not needed"):
            self.assertNotIn(old, body)

    def test_root_met_releases_the_item(self):
        w = World()
        w.now = T0 + 1 * H
        w.run()
        w.check_state = True
        w.now = T0 + 48 * H
        with patch("consumer.waiting.recheck", return_value="released to ready") as recheck:
            out = w.run()
        recheck.assert_called_once()
        self.assertEqual(w.parked, [])
        self.assertIn("released to ready", out[0])

    def test_root_closed_target_releases_the_item(self):
        node_ = node("o/r", 2, [("o/r", 1)])
        with patch("consumer.stall._target_info", return_value={"state": "closed", "labels": [], "not_planned": False}):
            self.assertEqual(stall.assess(node_)[0], "met")

    def test_root_closed_not_planned_is_impossible(self):
        node_ = node("o/r", 2, [("o/r", 1)])
        with patch("consumer.stall._target_info", return_value={"state": "closed", "labels": [], "not_planned": True}):
            self.assertEqual(stall.assess(node_)[0], "impossible")

    def test_ready_root_is_dispatched(self):
        p = patch("consumer.waiting._gh_json", return_value={"state": "OPEN", "labels": []})  # the gap is open, unparked
        p.start()
        self.addCleanup(p.stop)
        w = World()
        w.nodes[ROOT]["rec"].pop("checks")
        w.nodes[ROOT]["rec"]["targets"] = [("o/gap", 7)]
        w.now = T0 + 1 * H
        w.run()
        w.now = T0 + 48 * H
        with patch("consumer.stall._target_info", return_value={"state": "open", "labels": ["ready"], "not_planned": False}):
            out = w.run()
        self.assertEqual(w.dispatched, [("o/gap", 7)])
        self.assertEqual(w.parked, [])
        self.assertIn("dispatched", out[0])

    def test_changed_evidence_is_progress(self):
        w = World()
        w.check_state = waiting.FAILED
        w.now = T0 + 1 * H
        w.run()
        w.now = T0 + 40 * H
        w.evidence = "workflow_succeeded(x): running"
        self.assertEqual(w.run(), [])
        w.now = T0 + 70 * H  # 30h after the change
        self.assertEqual(w.run(), [])
        w.now = T0 + 88 * H  # 48h after the change
        self.assertEqual(len(w.run()), 1)

    def test_keep_waiting_resets_once(self):
        """An answer given under the withdrawn options still works."""
        w = World()
        w.check_state = waiting.FAILED
        w.now = T0 + 1 * H
        w.run()
        w.now = T0 + 48 * H
        self.assertEqual(len(w.run()), 1)
        item = waiting.Item(*ROOT)
        calls = []
        with patch("consumer.stall.time.time", lambda: w.now), \
                patch("consumer.waiting.find_record", lambda i: (1, w.nodes[ROOT]["rec"])), \
                patch("consumer.waiting.update_record",
                      lambda i, **ch: w.nodes[ROOT]["rec"].update(ch) or True), \
                patch("consumer.waiting._ensure_waiting_label"), \
                patch("consumer.transition.transition",
                      lambda i, s: calls.append(s) or w.nodes[ROOT]["labels"].add("waiting") or True):
            self.assertTrue(stall.keep_waiting(item))
        w.nodes[ROOT]["labels"] = {"waiting"}
        self.assertEqual(calls, ["waiting"])
        self.assertEqual(w.nodes[ROOT]["rec"]["stall"]["kept"], 1)
        w.now += 47 * H
        self.assertEqual(w.run(), [])
        w.now += 1 * H
        self.assertEqual(len(w.run()), 1)

    def test_in_progress_or_ready_never_escalated(self):
        for label in ("fleet-in-progress", "ready"):
            w = World()
            w.nodes[ROOT]["labels"] = {"waiting", label}
            w.now = T0 + 100 * H
            self.assertEqual(w.run(), [], label)

    def test_timed_recheck_inside_window_not_escalated(self):
        w = World()
        w.nodes[ROOT]["rec"]["recheck_at"] = T0 + 120 * H
        w.now = T0 + 100 * H
        self.assertEqual(w.run(), [])

    def test_check_pass_reports_escalations(self):
        with patch("consumer.waiting.load_enabled_repos", return_value=["o/r"]), \
                patch("consumer.waiting.waiting_with_checks", return_value=[]), \
                patch("consumer.stall.escalate_stalled", return_value=["o/r#1: stalled"]):
            self.assertIn("o/r#1: stalled", waiting.check_pass())


class ParkedBlockerTest(unittest.TestCase):
    def _run(self, nodes, parked, now):
        with patch("consumer.waiting.check_met", lambda c: waiting.FAILED), \
                patch("consumer.stall._target_info", lambda t: {"state": "closed", "labels": [], "not_planned": True}), \
                patch("consumer.stall.time.time", lambda: now), \
                patch("consumer.stall._load", lambda repos: nodes), \
                patch("consumer.stall._parked_targets", lambda n: parked), \
                patch("consumer.stall._state_changed_at", lambda r, n: T0), \
                patch("consumer.stall._evidence", lambda c: None), \
                patch("consumer.waiting.update_record", lambda i, **ch: True), \
                patch("consumer.waiting._park", lambda i, b: True):
            return stall.escalate_stalled(["o/r"])

    def test_behind_parked_blocker_not_escalated(self):
        nodes = {("o/r", 2): node("o/r", 2, [("o/r", 1)])}
        self.assertEqual(self._run(nodes, {("o/r", 1)}, T0 + 500 * H), [])

    def test_open_waiting_target_escalates_deepest_root_only(self):
        nodes = {("o/r", 2): node("o/r", 2, [("o/r", 1)]),
                 ("o/r", 1): node("o/r", 1, [], checks=[CHECK])}
        out = self._run(nodes, set(), T0 + 500 * H)
        self.assertEqual(len(out), 1)
        self.assertIn("o/r#1", out[0])


class ReleaseEscalatedTest(unittest.TestCase):
    def _release(self, rec, met, current=True, labels=frozenset({"needs-human"})):
        item = waiting.Item("o/r", 5)
        calls = []
        with patch("consumer.waiting.find_record", lambda i: (1, rec)), \
                patch("consumer.waiting.is_met", lambda t, w=None: met(t)), \
                patch("consumer.waiting.transition", lambda i, s: calls.append(("t", s)) or True), \
                patch("consumer.waiting._clear", lambda i, met=False: calls.append(("clear", met))), \
                patch("consumer.waiting._run", lambda *a, **k: calls.append(("comment",))), \
                patch("consumer.waiting.env_for", lambda r: {}), \
                patch("consumer.waiting._stall_is_current", lambda i: current), \
                patch("consumer.epic_state.current_issue_labels", lambda r, n: labels), \
                patch("consumer.epic.run_epic_closure", lambda r, n, **kw: calls.append(("epic_closer", n)) or "closed"), \
                patch("consumer.epic.closer_inputs", lambda *a: "inputs"), \
                patch("consumer.waiting.update_record", lambda i, **ch: calls.append(("update", ch)) or True), \
                patch("consumer.waiting.current_issue_view", lambda r, n: (False, {"needs-human"})):
            out = waiting.recheck(item)
        return out, calls

    def test_released_when_target_closed(self):
        rec = {"targets": [("o/r", 1)], "stall": {"escalated_at": 1.0}}
        out, calls = self._release(rec, lambda t: True)
        self.assertIn(("t", "ready"), calls)
        self.assertIn(("clear", True), calls)
        self.assertIn(("comment",), calls)

    def test_later_decision_supersedes_stale_stall_marker(self):
        rec = {"targets": [("o/r", 1)], "stall": {"escalated_at": 1.0}}
        out, calls = self._release(rec, lambda t: True, current=False)
        self.assertEqual(calls, [])

    def test_escalated_epic_goes_to_epic_closer_not_ready(self):
        rec = {"targets": [("o/r", 1)], "stall": {"escalated_at": 1.0}}
        out, calls = self._release(rec, lambda t: True, labels={"needs-human", "epic"})
        self.assertIn(("epic_closer", 5), calls)
        self.assertNotIn(("t", "ready"), calls)

    def test_not_escalated_untouched(self):
        out, calls = self._release({"targets": [("o/r", 1)]}, lambda t: True)
        self.assertEqual(calls, [])

    def test_one_target_open_stays(self):
        rec = {"targets": [("o/r", 1), ("o/r", 2)], "stall": {"escalated_at": 1.0}}
        out, calls = self._release(rec, lambda t: t[1] == 1)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
