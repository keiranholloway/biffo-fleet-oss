"""Issues the fleet files itself carry the `[intake] label` (#1363).

One test per caller: with a label set the create call carries it, without one the call is unchanged. The guard
at the bottom fails on an `issue create` call in consumer/ that does not go through intake.create_args().
"""

import ast
import contextlib
import dataclasses
import itertools
import os
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from consumer import (
    capability_gap,
    config,
    cross_repo,
    deploy_watch,
    edge_deploy,
    epic,
    intake,
    lease,
    merged_check,
    prosecutor_defects,
    prosecutor_remaining_scope,
    self_deploy,
    waiting,
)
from consumer.extensions.biffo import core_wait

HERE = Path(__file__).resolve().parent
REPO = "acme/app"
FLEET = "acme/fleet"
LABEL = "Team Bot"


def _done(args, *_a, **_k):
    """gh succeeding: an empty list for a listing, a new issue URL for a create."""
    out = "[]" if "list" in args else "https://github.com/acme/app/issues/7\n"
    return subprocess.CompletedProcess(args, 0, out, "")


class _Calls(unittest.TestCase):
    def use(self, label, enabled=(REPO, FLEET)):
        cfg = dataclasses.replace(config.get(), intake_label=label, enabled_repos=tuple(enabled))
        self.patch(config, "get", return_value=cfg)

    def patch(self, target, name, *args, **kwargs):
        patcher = mock.patch.object(target, name, *args, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def creates(self, run):
        """The argv of every `issue create` the mocked runner saw."""
        found = []
        for call in run.call_args_list:
            args = next(a for a in call.args if isinstance(a, list))
            if "create" in args and "issue" in args:
                found.append(args)
        return found

    def check(self, repo, file):
        """`file()` returns the create argv one filing produced."""
        self.use("")
        plain = file()
        self.assertEqual(plain[plain.index("--repo") + 1], repo)
        self.assertNotIn(LABEL, plain)
        self.use(LABEL)
        self.assertEqual(file(), [*plain, "--label", LABEL])
        self.use(LABEL, enabled=())  # not enabled: the repo has no such label, so the call is unchanged
        self.assertEqual(file(), plain)


class EveryCallerLabelsWhatItFiles(_Calls):
    def filed_by(self, run, action):
        def file():
            run.reset_mock()
            action()
            (args,) = self.creates(run)
            return args

        return file

    def runner(self, module, name="_run"):
        self.patch(module, "env_for", return_value={})
        return self.patch(module, name, side_effect=_done)

    def test_epic(self):
        run = self.runner(epic)
        self.check(REPO, self.filed_by(run, lambda: epic.create_milestone_issues(REPO, 1, [("t", "b")])))

    def test_cross_repo(self):
        run = self.runner(cross_repo)
        self.patch(cross_repo, "is_known_owner", return_value=True)
        self.check(REPO, self.filed_by(run, lambda: cross_repo.file_cross_repo_issue("acme/src", 1, REPO, "t", "b")))

    def test_prosecutor_defects(self):
        run = self.runner(prosecutor_defects)
        self.check(REPO, self.filed_by(run, lambda: prosecutor_defects.file_defect_issue(REPO, 1, "t", "b")))

    def test_prosecutor_remaining_scope(self):
        run = self.runner(prosecutor_remaining_scope)
        self.check(REPO, self.filed_by(run, lambda: prosecutor_remaining_scope.file_scope_issue(REPO, 1, "t", "b")))

    def test_merged_check(self):
        run = self.runner(merged_check)
        check = {"name": "lint", "detail": "failed"}
        self.check(REPO, self.filed_by(run, lambda: merged_check.file_red_check_issue(REPO, check, 1, "abc")))

    def test_deploy_watch(self):
        run = self.runner(deploy_watch)
        self.check(REPO, self.filed_by(run, lambda: deploy_watch.file_deploy_failure_issue(REPO, "t", "b", "url")))

    def test_core_wait(self):
        run = self.patch(waiting, "_gh", side_effect=lambda repo, args: _done(args))
        self.check(REPO, self.filed_by(run, lambda: core_wait._create_staleness_issue(REPO)))

    def test_capability_gap(self):
        run = self.runner(capability_gap)
        self.patch(capability_gap, "FLEET_REPO", FLEET)
        self.patch(capability_gap.usage_limit, "github_holds", return_value=False)
        self.patch(lease, "hold", return_value=contextlib.nullcontext())
        self.check(FLEET, self.filed_by(run, lambda: capability_gap.file_capability_gap("t", "b")))

    def test_edge_deploy(self):
        run = self.patch(subprocess, "run", side_effect=_done)
        self.patch(edge_deploy, "env_for", return_value={})
        self.patch(edge_deploy, "FLEET_REPO", FLEET)
        self.patch(lease, "hold", return_value=contextlib.nullcontext())
        self.check(FLEET, self.filed_by(run, lambda: edge_deploy._file_issue_once("boom")))

    def test_self_deploy(self):
        run = self.patch(subprocess, "run", side_effect=_done)
        self.patch(self_deploy, "env_for", return_value={})
        self.patch(self_deploy, "FLEET_REPO", FLEET)
        self.check(FLEET, self.filed_by(run, lambda: self_deploy._file_issue("t", "b")))


class Helper(_Calls):
    def test_repo_names_compare_case_insensitively(self):
        self.use(LABEL, enabled=("Acme/App",))
        self.assertEqual(intake.create_args(REPO, ["x"]), ["x", "--label", LABEL])


def _bypasses(source: str) -> list[int]:
    """Lines that spell an `issue create` call without it being create_args()'s second argument. It is spelt as
    adjacent "issue", "create" strings in a list, a tuple or a call's own arguments."""
    tree = ast.parse(source)
    wrapped = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "create_args"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "intake"
            and len(node.args) == 2
        ):
            wrapped.add(id(node.args[1]))
    found = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.List, ast.Tuple)):
            parts = node.elts
        elif isinstance(node, ast.Call):
            parts = node.args
        else:
            continue
        words = [p.value if isinstance(p, ast.Constant) else None for p in parts]
        if ("issue", "create") in itertools.pairwise(words) and id(node) not in wrapped:
            found.append(node.lineno)
    return found


class NoCreateCallBypassesTheHelper(unittest.TestCase):
    def test_every_issue_create_in_consumer_goes_through_the_helper(self):
        outside = []
        for root, _, names in os.walk(HERE):
            for name in names:
                if not name.endswith(".py") or name.startswith("test_") or name == "_testing.py":
                    continue
                path = Path(root) / name
                outside += [f"{path.relative_to(HERE)}:{line}" for line in _bypasses(path.read_text())]
        self.assertEqual(sorted(outside), [], "wrap the call in intake.create_args(repo, [...])")

    def test_the_guard_sees_a_bypass(self):
        for source in (
            'run(["gh", "issue", "create"])',
            'w._gh(repo, ["issue", "create"])',
            'run(["gh", "issue", "create"] + extra)',
            'gh("issue", "create")',
            'run(("gh", "issue", "create"))',
        ):
            with self.subTest(source=source):
                self.assertEqual(_bypasses(source), [1])
        self.assertEqual(_bypasses('run(intake.create_args(repo, ["gh", "issue", "create"]))'), [])


if __name__ == "__main__":
    unittest.main()
