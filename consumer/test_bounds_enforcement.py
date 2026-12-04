"""Runtime enforcement: the state-writing paths refuse anything not in fleet-bounds.yml."""
import unittest
from unittest import mock

from consumer import bounds, epic_state, issue_state, labels, transition


class RuntimeEnforcementTests(unittest.TestCase):
    def setUp(self):
        bounds._REFUSED.clear()

    def test_unlisted_state_refuses_and_files_once_when_repeated(self):
        with mock.patch("consumer.capability_gap.file_capability_gap") as file_gap, \
             mock.patch.object(issue_state, "_run") as run:
            for _ in range(3):
                self.assertFalse(transition._write_issue(transition.Item("o/r", 1), "made-up-state"))
            run.assert_not_called()
            self.assertEqual(file_gap.call_count, 1)

    def test_helper_creates_exactly_one_issue_across_repeats(self):
        from consumer import capability_gap
        created = []

        def fake_run(args, env=None):
            r = mock.Mock(returncode=0, stderr="")
            if args[:2] == ["gh", "api"]:
                r.stdout = "".join(f'{{"number": {n}, "title": "{t}", "body": ""}}\n' for n, t in created)
            elif args[:3] == ["gh", "issue", "create"]:
                created.append((7, args[args.index("--title") + 1]))
                r.stdout = "https://github.com/example-owner/biffo-fleet/issues/7\n"
            else:
                r.stdout = ""
            return r

        with mock.patch.object(capability_gap, "_run", fake_run), \
             mock.patch.object(capability_gap, "env_for", return_value={}), \
             mock.patch.object(issue_state, "_run"):
            for _ in range(3):
                transition._write_issue(transition.Item("o/r", 1), "made-up-state")
        self.assertEqual(len(created), 1)

    def test_other_setters_refuse(self):
        with mock.patch("consumer.capability_gap.file_capability_gap"), \
             mock.patch.object(transition, "_run") as r1, mock.patch("consumer.transition.subprocess.run") as r2, \
             mock.patch.object(labels, "_run") as r3, mock.patch.object(labels, "assert_canonical_label"):
            self.assertFalse(transition._write_issue(transition.Item("o/r", 1, "pr"), "nope"))
            self.assertFalse(labels.apply_label("o/r", 1, "nope"))
            for r in (r1, r2, r3):
                r.assert_not_called()

    def test_listed_state_allowed(self):
        self.assertTrue(bounds.is_allowed("issue_states", "ready"))
        self.assertTrue(bounds.is_allowed("issue_states", "waiting"))
        self.assertFalse(bounds.is_allowed("labels", "depends-on:o/r#1"))


if __name__ == "__main__":
    unittest.main()
