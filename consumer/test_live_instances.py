import json
import unittest
from unittest import mock

from consumer import live_instances as li
from consumer.live_instances import LiveInstance, check_instance, check_live_instances, parse_live_instances

REPO = "o/r"


def cp(rc=0, out=""):
    return mock.Mock(returncode=rc, stdout=out)


def issue(state, *labels):
    return cp(0, json.dumps({"state": state, "labels": [{"name": l} for l in labels]}))


def check(pred, result, repo="x/y"):
    with mock.patch.object(li, "_run", return_value=result), mock.patch.object(li, "env_for", return_value=None):
        return check_instance(LiveInstance(repo, 5, pred))


class ParseTest(unittest.TestCase):
    def test_parses_all_predictions_and_cross_repo(self):
        body = (
            "Intro #1\n\n### Live instances\n"
            "- a/b#2: closes\n- #3 leaves needs-human\n* c/d#4 - stops reaching the implementer\n"
            "1. e/f#5: deploy passes\n\n### Other\n- g/h#9: closes\n"
        )
        self.assertEqual(parse_live_instances(body, REPO), [
            LiveInstance("a/b", 2, "closes"),
            LiveInstance(REPO, 3, "leaves needs-human"),
            LiveInstance("c/d", 4, "stops reaching the implementer"),
            LiveInstance("e/f", 5, "deploy passes"),
        ])

    def test_missing_section_and_bad_input(self):
        for body in ("no section\n- a/b#2: closes", "", None, 5):
            self.assertEqual(parse_live_instances(body, REPO), [])
            self.assertEqual(check_live_instances(body, REPO), [])

    def test_malformed_lines_skipped(self):
        body = "### Live instances\n- no ref: closes\n- a/b#2: explodes\n- a/b#3\nprose a/b#4 closes\n- a/b#6: closes\n- a/b#6: closes\n"
        self.assertEqual(parse_live_instances(body, REPO), [LiveInstance("a/b", 6, "closes")])

    def test_empty_section(self):
        self.assertEqual(parse_live_instances("### Live instances\n\n### Next\n", REPO), [])


class CheckTest(unittest.TestCase):
    def test_closes(self):
        self.assertTrue(check("closes", issue("CLOSED")).moved)
        self.assertFalse(check("closes", issue("OPEN")).moved)

    def test_leaves_needs_human(self):
        self.assertTrue(check("leaves needs-human", issue("OPEN", "ready")).moved)
        self.assertTrue(check("leaves needs-human", issue("CLOSED", "needs-human")).moved)
        self.assertFalse(check("leaves needs-human", issue("OPEN", "needs-human")).moved)

    def test_stops_reaching_implementer(self):
        p = "stops reaching the implementer"
        self.assertTrue(check(p, issue("OPEN", "needs-human")).moved)
        self.assertTrue(check(p, issue("CLOSED", "ready")).moved)
        self.assertFalse(check(p, issue("OPEN", "ready")).moved)
        self.assertFalse(check(p, issue("OPEN", "fleet-in-progress")).moved)

    def test_deploy_passes(self):
        runs = lambda *r: cp(0, json.dumps(list(r)))
        ok = {"name": "Deploy", "status": "completed", "conclusion": "success"}
        bad = {"name": "Deploy", "status": "completed", "conclusion": "failure"}
        other = {"name": "CI", "status": "completed", "conclusion": "failure"}
        running = {"name": "Deploy", "status": "in_progress", "conclusion": ""}
        self.assertTrue(check("deploy passes", runs(other, running, ok, bad)).moved)
        self.assertFalse(check("deploy passes", runs(running, bad, ok)).moved)
        self.assertFalse(check("deploy passes", runs(other)).moved)

    def test_unreadable_is_not_moved(self):
        for p in li.PREDICTIONS:
            self.assertFalse(check(p, cp(1)).moved)
            self.assertFalse(check(p, cp(0, "not json")).moved)

    def test_cross_repo_uses_instance_repo(self):
        with mock.patch.object(li, "_run", return_value=issue("CLOSED")) as run, mock.patch.object(li, "env_for", return_value=None):
            res = check_live_instances("### Live instances\n- a/b#2: closes\n", REPO)
        self.assertTrue(res[0].moved)
        self.assertIn("a/b", run.call_args[0][0])


if __name__ == "__main__":
    unittest.main()
