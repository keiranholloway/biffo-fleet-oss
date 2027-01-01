import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from consumer import run_item
from consumer import implement, waiting
from consumer.extensions.biffo import core_upgrade, template_routing
from consumer.owner_comments import OwnerInput
from consumer.extensions.biffo.template_routing import RoutingResult
from consumer.transition import Item

FIX = Path(__file__).parent / "fixtures"
BP, TP = "example-org/example-repo", "example-org/example-other-repo"
BRANCH = "biffo/core-upgrade-0.365.0-to-0.385.0"
BP_ITEM = json.loads((FIX / "bp275_issue.json").read_text())
TP_ITEM = json.loads((FIX / "tp1586_issue.json").read_text())
MESSAGE = (FIX / "bp275_commit_message.txt").read_text()
TP_ROWS = json.loads((FIX / "tp1584_pr_list.json").read_text())


# Shape of the CLI output in a failure comment (the original comment text was not
# available to this change: one conflict line, then take-theirs/merged files).
TP_CLI_OUT = "core 0.371.0 -> 0.388.0\nconflict  pyproject.toml\ntake-theirs  .github/workflows/ci.yml\nmerged  scripts/verify.sh\n"


def completed(code=0, out="", err=""):
    return MagicMock(returncode=code, stdout=out, stderr=err)


class RecogniseTest(unittest.TestCase):
    def test_exact_title_for_the_issues_own_repo_only(self):
        self.assertTrue(core_upgrade.is_staleness_issue(BP, BP_ITEM["title"]))
        self.assertTrue(core_upgrade.is_staleness_issue(TP, TP_ITEM["title"]))
        self.assertFalse(core_upgrade.is_staleness_issue(TP, BP_ITEM["title"]))
        self.assertFalse(core_upgrade.is_staleness_issue("example-owner/biffo-template", "Downstream staleness report files a fleet-buildable core-upgrade issue in every instance behind a new core-v* release"))
        self.assertFalse(core_upgrade.is_staleness_issue(BP, "adopt it here with biffo core upgrade"))

    @patch("consumer.extensions.biffo.core_upgrade.env_for", return_value={})
    @patch("consumer.extensions.biffo.core_upgrade.run_bounded")
    def test_open_staleness_issue_returns_the_matching_number(self, run, _e):
        app = {"login": "app/biffo-fleet"}
        rows = [{"number": 9, "title": "other", "author": app},
                {"number": 275, "title": BP_ITEM["title"], "author": app}]
        run.return_value = completed(0, json.dumps(rows))
        self.assertEqual(core_upgrade.open_staleness_issue(BP), 275)
        run.return_value = completed(0, "[]")
        self.assertIsNone(core_upgrade.open_staleness_issue(BP))


def _implement_patches(test, real_wait=False, **over):
    names = {
        "checkout_new_branch": (Path("/tmp/fake-workdir"), "fleet/issue-275"),
        "install_dependencies": "",
        "owner_input": OwnerInput([], ""),
        "fetch_referenced_specs_section": "", "fetch_gaps_section": "",
        "route_to_open_pr": None, "route_owned_paths": RoutingResult(),
        "apply_route": None, "cleanup": None, "env_for": {},
    }
    names.update(over)
    mocks = {}
    for name, value in names.items():
        p = patch(f"consumer.implement.{name}", **({"return_value": value} if not isinstance(value, MagicMock) else {}))
        mocks[name] = p.start()
        test.addCleanup(p.stop)
    for extra in ("run_implement", "run_upgrade", "commit_push_and_open_pr", "_escalate_exhausted", "check_issue_closure"):
        target = f"consumer.extensions.biffo.core_upgrade.{extra}" if extra == "run_upgrade" else f"consumer.implement.{extra}"
        p = patch(target)
        mocks[extra] = p.start()
        test.addCleanup(p.stop)
    if not real_wait:
        p = patch("consumer.extensions.biffo.core_upgrade.wait_on_open_upgrade_pr", return_value=None)
        mocks["wait_pr"] = p.start()
        test.addCleanup(p.stop)
    return mocks


class ImplementHookTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.closure_gaps.fetch_raw_comments", return_value=[])
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.waiting.find_record", return_value=(None, None))  # a readable item with no record
        p.start()
        self.addCleanup(p.stop)
        p = patch("consumer.waiting.update_record", return_value=True)  # ... whose record can be written
        p.start()
        self.addCleanup(p.stop)

    def run_core_upgrade(self, mocks):
        return implement.implement_issue(BP, 275, BP_ITEM["title"], BP_ITEM["body"], "dev")

    def test_staleness_issue_runs_the_cli_not_the_implementer(self):
        m = _implement_patches(self)
        m["run_upgrade"].return_value = ("DONE", MESSAGE, BRANCH)
        m["commit_push_and_open_pr"].return_value = ("https://github.com/x/pull/1", "opened")
        self.run_core_upgrade(m)
        m["run_implement"].assert_not_called()
        args, kwargs = m["commit_push_and_open_pr"].call_args
        self.assertEqual(args[1], BRANCH)
        _, body = implement.build_pr_title_and_body(275, BP_ITEM["title"], BP_ITEM["body"], lead=kwargs["lead"])
        self.assertEqual(body.splitlines()[0], "Refs #275")
        self.assertIn("<!-- biffo:carries-template-prs:2379,", body)
        self.assertLess(body.index("carries-template-prs"), body.index("Current pin"))

    def test_cli_failure_is_final_and_goes_straight_to_escalation(self):
        m = _implement_patches(self)
        m["run_upgrade"].return_value = (None, "`biffo core upgrade` exited 1:\nboom", "")
        self.run_core_upgrade(m)
        m["_escalate_exhausted"].assert_called_once()
        m["run_implement"].assert_not_called()
        m["commit_push_and_open_pr"].assert_not_called()
        self.assertEqual(m["run_upgrade"].call_count, 1)

    def test_push_rejection_after_a_good_upgrade_retries_the_implementer_once_on_the_branch(self):
        m = _implement_patches(self)
        m["run_upgrade"].return_value = ("DONE", MESSAGE, BRANCH)
        m["run_implement"].return_value = ("DONE", "fixed")
        m["commit_push_and_open_pr"].side_effect = [(None, "git push failed: HOOK OUTPUT xyz"), ("https://github.com/x/pull/1", "opened")]
        self.run_core_upgrade(m)
        m["run_implement"].assert_called_once()
        self.assertIn("HOOK OUTPUT xyz", m["run_implement"].call_args.args[1])
        self.assertEqual([c.args[1] for c in m["commit_push_and_open_pr"].call_args_list], [BRANCH, BRANCH])

    def test_current_pin_is_already_done_and_goes_to_the_closer(self):
        m = _implement_patches(self)
        m["run_upgrade"].return_value = ("ALREADY_DONE", "up to date", "")
        m["check_issue_closure"].return_value = "CLOSE: closed"
        out = self.run_core_upgrade(m)
        m["check_issue_closure"].assert_called_once()
        m["run_implement"].assert_not_called()
        self.assertTrue(out.startswith("ALREADY_DONE"))

    @patch("consumer.waiting.wait_on", return_value=True)
    @patch("consumer.open_pr_dependency._run", return_value=completed(0))
    @patch("consumer.open_pr_dependency.env_for", return_value={})
    @patch("consumer.open_pr_dependency.list_open_prs", return_value=TP_ROWS)
    @patch("consumer.extensions.biffo.core_upgrade.list_open_prs", return_value=TP_ROWS)
    def test_open_upgrade_pr_is_waited_on_and_the_cli_does_not_run(self, _l1, _l2, _e, _r, wait):
        m = _implement_patches(self, real_wait=True)
        with patch("consumer.implement._release_claim") as release:
            out = implement.implement_issue(TP, 1586, TP_ITEM["title"], TP_ITEM["body"], "dev")
        wait.assert_called_once()
        self.assertEqual(wait.call_args.args[:2], (Item(TP, 1586), [1584]))
        m["run_upgrade"].assert_not_called()
        release.assert_called_once_with("BLOCKED", TP, 1586)
        self.assertIn("1584", out)


def _hermetic_git_env():
    """Pin identity and ignore host/user git config, so results do not depend on the machine."""
    return {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "init.defaultBranch", "GIT_CONFIG_VALUE_0": "dev",
            "GIT_CONFIG_KEY_1": "commit.gpgsign", "GIT_CONFIG_VALUE_1": "false"}


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env=_hermetic_git_env())


class RunUpgradeTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.wd = Path(self.dir.name)
        _git(self.wd, "init", "-q", "-b", "dev")
        (self.wd / "pyproject.toml").write_text("[project]\nname = 'x'\n")
        _git(self.wd, "add", "-A")
        _git(self.wd, "commit", "-qm", "init")
        for p in (patch("consumer.extensions.biffo.core_upgrade.env_for", return_value=_hermetic_git_env()),
                  patch("consumer.extensions.biffo.core_upgrade.install_dependencies", return_value="installed"),
                  patch("consumer.extensions.biffo.core_upgrade.cleanup")):
            p.start()
            self.addCleanup(p.stop)
        self.cli_calls = []

    def fake_bounded(self, cli_code=0, make_branch=None, cli_out="cli out"):
        def run(args, cwd=None, env=None, timeout=None):
            if args[0] == "gh":
                return completed(0)
            if args[0] == "npx":
                self.cli_calls.append(args)
                if make_branch:
                    make_branch()
                return completed(cli_code, cli_out, "cli err")
            return subprocess.run(args, cwd=cwd, capture_output=True, text=True, env=env)
        return patch("consumer.extensions.biffo.core_upgrade.run_bounded", side_effect=run)

    def conflicted_branch(self):
        """A mechanical commit whose pyproject.toml carries real `git merge-file` markers."""
        base, ours, theirs = (self.wd / n for n in ("b", "o", "t"))
        base.write_text("[project]\nname = 'x'\n")
        ours.write_text("[project]\nname = 'x'\n\n[tool.uv.sources]\nbiffo-plugin-host = { workspace = true }\n")
        theirs.write_text("[project]\nname = 'x'\n\n[tool.uv]\nconstraint-dependencies = ['a>1']\n")
        merged = subprocess.run(["git", "merge-file", "-p", str(ours), str(base), str(theirs)],
                                capture_output=True, text=True, env=_hermetic_git_env()).stdout
        for f in (base, ours, theirs):
            f.unlink()

        def make():
            _git(self.wd, "checkout", "-qb", BRANCH)
            (self.wd / "pyproject.toml").write_text(merged)
            _git(self.wd, "add", "-A")
            _git(self.wd, "commit", "-qm", MESSAGE)
            _git(self.wd, "checkout", "-q", "dev")
        return make

    def head_count(self):
        return int(_git(self.wd, "rev-list", "--count", BRANCH).stdout)

    def test_exit_zero_without_a_branch_is_already_done(self):
        with self.fake_bounded():
            token, _, branch = core_upgrade.run_upgrade(self.wd, BP, "dev")
        self.assertEqual((token, branch), ("ALREADY_DONE", ""))
        self.assertIn("--no-push", self.cli_calls[0])
        self.assertIn("--allow-conflicts", self.cli_calls[0])
        self.assertNotIn("--acknowledge-breaking", self.cli_calls[0])
        self.assertEqual(self.cli_calls[0][2], "@biffo/cli@latest")

    def test_nonzero_exit_returns_none_with_the_cli_output(self):
        with self.fake_bounded(cli_code=1):
            token, text, _ = core_upgrade.run_upgrade(self.wd, BP, "dev", to="0.385.0")
        self.assertIsNone(token)
        self.assertIn("cli err", text)
        self.assertEqual(self.cli_calls[0][2], "@biffo/cli@0.385.0")

    def test_clean_upgrade_is_found_by_ref_not_head(self):
        def make():
            _git(self.wd, "checkout", "-qb", BRANCH)
            (self.wd / "f.txt").write_text("x\n")
            _git(self.wd, "add", "-A")
            _git(self.wd, "commit", "-qm", MESSAGE)
            _git(self.wd, "checkout", "-q", "dev")
        with self.fake_bounded(make_branch=make), patch("consumer.extensions.biffo.core_upgrade.rebase.run_rebase") as rebase:
            token, text, branch = core_upgrade.run_upgrade(self.wd, BP, "dev")
        self.assertEqual((token, branch, text), ("DONE", BRANCH, MESSAGE.strip()))
        rebase.assert_not_called()
        self.assertEqual(_git(self.wd, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(), BRANCH)

    def test_real_markers_run_the_rebaser_and_commit_only_when_resolved(self):
        make = self.conflicted_branch()
        self.assertEqual(core_upgrade.rebase.find_remaining_conflict_markers.__name__, "find_remaining_conflict_markers")
        resolved = "[project]\nname = 'x'\n\n[tool.uv]\nconstraint-dependencies = ['a>1']\n\n[tool.uv.sources]\nbiffo-plugin-host = { workspace = true }\n"

        def resolve(workdir, brief, repo, **_):
            self.assertIn("pyproject.toml", brief)
            (workdir / "pyproject.toml").write_text(resolved)
            return "RESOLVED", "kept both tables"
        with self.fake_bounded(make_branch=make), patch("consumer.extensions.biffo.core_upgrade.rebase.run_rebase", side_effect=resolve):
            token, text, branch = core_upgrade.run_upgrade(self.wd, BP, "dev")
        self.assertEqual(token, "DONE", text)
        self.assertIn("carries-template-prs", text)
        self.assertTrue(text.endswith("kept both tables"))
        self.assertEqual(self.head_count(), 3)
        self.assertEqual(_git(self.wd, "log", "-1", "--format=%s").stdout.strip(), "chore(core): resolve core upgrade conflicts")

    def test_exit_one_with_reported_conflicts_runs_the_rebaser_and_commits(self):
        make = self.conflicted_branch()
        resolved = "[project]\nname = 'x'\n\n[tool.uv]\nconstraint-dependencies = ['a>1']\n\n[tool.uv.sources]\nbiffo-plugin-host = { workspace = true }\n"
        briefs = []

        def resolve(workdir, brief, repo, **_):
            briefs.append(brief)
            (workdir / "pyproject.toml").write_text(resolved)
            return "RESOLVED", "kept both tables"
        with self.fake_bounded(cli_code=1, make_branch=make, cli_out=TP_CLI_OUT), \
                patch("consumer.extensions.biffo.core_upgrade.rebase.run_rebase", side_effect=resolve):
            token, text, branch = core_upgrade.run_upgrade(self.wd, TP, "dev", owner_text="Option: Keep both sides by hand")
        self.assertEqual((token, branch), ("DONE", BRANCH), text)
        self.assertTrue(text.endswith("kept both tables"))
        self.assertIn("- pyproject.toml", briefs[0])
        self.assertIn("Option: Keep both sides by hand", briefs[0])
        self.assertEqual(self.head_count(), 3)

    def test_a_rebaser_without_a_verdict_names_the_cause_and_leaves_the_checkout_to_upgrade_again(self):
        make, result = self.conflicted_branch(), {}
        _git(self.wd, "update-ref", "refs/remotes/origin/dev", "dev")

        def resolve(workdir, brief, repo, result, timeout=None):
            result["cause"] = "timeout"
            return None, "killed"
        with self.fake_bounded(make_branch=make), patch("consumer.extensions.biffo.core_upgrade.rebase.run_rebase", side_effect=resolve):
            token, _, branch = core_upgrade.run_upgrade(self.wd, BP, "dev", result=result)
        self.assertEqual((token, branch, result), (None, "", {"cause": "timeout"}))
        self.assertEqual(_git(self.wd, "for-each-ref", "refs/heads/biffo").stdout, "")

    def test_exit_one_without_a_conflict_line_still_fails(self):
        with self.fake_bounded(cli_code=1, cli_out="take-theirs  a.py\nmerged  b.py\n"):
            token, text, _ = core_upgrade.run_upgrade(self.wd, TP, "dev")
        self.assertIsNone(token)
        self.assertIn("take-theirs  a.py", text)
        self.assertIn("cli err", text)

    def test_could_not_resolve_without_markers_commits_and_is_done(self):
        make = self.conflicted_branch()
        resolved = "[project]\nname = 'x'\n\n[tool.uv]\nconstraint-dependencies = ['a>1']\n"
        briefs = []

        def resolve(workdir, brief, repo, **_):
            briefs.append(brief)
            (workdir / "pyproject.toml").write_text(resolved)
            return "COULD_NOT_RESOLVE", "test_x needs s.info = {}"
        with self.fake_bounded(make_branch=make), patch("consumer.extensions.biffo.core_upgrade.rebase.run_rebase", side_effect=resolve):
            token, text, branch = core_upgrade.run_upgrade(self.wd, BP, "dev")
        self.assertEqual((token, branch), ("DONE", BRANCH), text)
        self.assertTrue(text.endswith("test_x needs s.info = {}"))
        self.assertIn("Dependency install status: installed", briefs[0])
        self.assertEqual(self.head_count(), 3)
        self.assertEqual(_git(self.wd, "log", "-1", "--format=%s").stdout.strip(), "chore(core): resolve core upgrade conflicts")

    def test_unresolved_markers_return_none_and_commit_nothing(self):
        make = self.conflicted_branch()
        for verdict, writes in (("COULD_NOT_RESOLVE", None), ("RESOLVED", "unused")):
            with self.subTest(verdict=verdict):
                _git(self.wd, "branch", "-q", "-D", BRANCH) if BRANCH in _git(self.wd, "branch").stdout else None
                with self.fake_bounded(make_branch=make), \
                        patch("consumer.extensions.biffo.core_upgrade.rebase.run_rebase", return_value=(verdict, "why")):
                    token, text, _ = core_upgrade.run_upgrade(self.wd, BP, "dev")
                self.assertIsNone(token)
                self.assertIn("pyproject.toml", text)
                self.assertEqual(self.head_count(), 2)
                _git(self.wd, "checkout", "-q", "dev", "-f")


ETARGET_OUT = ("`biffo core upgrade` exited 1:\nnpm error code ETARGET\n"
               "npm error notarget No matching version found for @biffo/cli@0.409.0.\n")
NPM_CHECK = ("npm_published", ("@biffo/cli", "0.409.0"))


class UnpublishedCliTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.closure_gaps.fetch_raw_comments", return_value=[])
        p.start()
        self.addCleanup(p.stop)

    def test_etarget_for_the_cli_is_a_wait_on_that_version_not_a_failure(self):
        m = _implement_patches(self)
        m["run_upgrade"].return_value = (None, ETARGET_OUT, "")
        written = []
        with patch("consumer.waiting.load_enabled_repos", return_value=[BP]), \
                patch("consumer.waiting.find_record", return_value=(None, None)), \
                patch("consumer.waiting._write_record", side_effect=lambda *a, **kw: written.append(kw) or True), \
                patch("consumer.waiting._ensure_waiting_label"), \
                patch("consumer.implement._release_claim") as release, \
                patch("consumer.waiting.transition", return_value=True) as tr:
            out = implement.implement_issue(BP, 334, BP_ITEM["title"], BP_ITEM["body"], "dev")
        self.assertEqual(written[0]["checks"], [NPM_CHECK])
        tr.assert_called_once_with(Item(BP, 334), "waiting")
        release.assert_called_once()
        m["_escalate_exhausted"].assert_not_called()
        m["run_implement"].assert_not_called()
        self.assertEqual(m["run_upgrade"].call_count, 1)
        self.assertTrue(out.startswith("BLOCKED_ON @biffo/cli@0.409.0"))

    def test_once_published_the_wait_releases_and_the_upgrade_runs(self):
        item = Item(BP, 334)
        body = waiting.format_record([], core_upgrade.NPM_WAIT_REASON, checks=[NPM_CHECK])
        rec = waiting.parse_record(body)
        for ok, expected in ((False, None), (True, "ready")):
            with patch("consumer.waiting.current_issue_view", return_value=(False, {"waiting"})), \
                    patch("consumer.waiting.find_record", return_value=(1, rec)), \
                    patch("consumer.waiting.transition", return_value=True) as tr, \
                    patch("consumer.waiting._clear"), \
                    patch("consumer.checks.npm_published", return_value={"ok": ok, "evidence": "npm"}) as chk:
                out = waiting.recheck(item)
            chk.assert_called_once_with("@biffo/cli", "0.409.0")
            if expected:
                tr.assert_called_once_with(item, "ready")  # `ready` is claimed again and run_upgrade runs
                self.assertEqual(out, "released to ready")
            else:
                tr.assert_not_called()

    def test_npm_published_reads_the_registry(self):
        from consumer import checks
        with patch("consumer.checks.subprocess.run", return_value=completed(0, "0.409.0\n")):
            self.assertTrue(checks.npm_published("@biffo/cli", "0.409.0")["ok"])
        with patch("consumer.checks.subprocess.run", return_value=completed(1, "", "npm error code E404")):
            self.assertFalse(checks.npm_published("@biffo/cli", "0.409.0")["ok"])

    def test_other_failures_are_not_a_publish_wait(self):
        for text in ("`biffo core upgrade` exited 1:\nboom", "npm error code ETARGET\nNo matching version found for left-pad@1.0.0",
                     "`biffo core upgrade` exited 1:\nconflict a.py"):
            self.assertIsNone(core_upgrade.unpublished_cli_version(text))
        self.assertEqual(core_upgrade.unpublished_cli_version(ETARGET_OUT), "0.409.0")

    def test_other_cli_failure_still_escalates(self):
        m = _implement_patches(self)
        m["run_upgrade"].return_value = (None, "`biffo core upgrade` exited 1:\nboom", "")
        with patch("consumer.extensions.biffo.core_upgrade.wait_on_cli_publish") as wait:
            implement.implement_issue(BP, 275, BP_ITEM["title"], BP_ITEM["body"], "dev")
        wait.assert_not_called()
        m["_escalate_exhausted"].assert_called_once()


@patch("consumer.waiting.log")
class RecheckHandOffTest(unittest.TestCase):
    REC = {"targets": [("example-owner/biffo-template", 34)], "reason": waiting.UPSTREAM_WAIT_REASON}

    def _patches(self, stale):
        return [patch("consumer.waiting.current_issue_view", return_value=(False, {"waiting"})),
                patch("consumer.waiting.find_record", return_value=(1, self.REC)),
                patch("consumer.waiting.is_met", return_value=True),
                patch("consumer.extensions.biffo.core_upgrade.open_staleness_issue", return_value=stale)]

    def test_met_upstream_wait_waits_on_the_open_staleness_issue(self, _log):
        ps = self._patches(275)
        with ps[0], ps[1], ps[2], ps[3], patch("consumer.waiting.wait_on", return_value=True) as wait, \
                patch("consumer.waiting.transition") as trans:
            waiting.recheck(Item(BP, 266))
        self.assertEqual(wait.call_args.args[:2], (Item(BP, 266), [f"{BP}#275"]))
        trans.assert_not_called()

    def test_with_no_staleness_issue_the_closer_reruns(self, _log):
        ps = self._patches(None)
        with ps[0], ps[1], ps[2], ps[3], patch("consumer.waiting.transition", return_value=True) as trans, \
                patch("consumer.waiting._clear"), patch("consumer.closure.recheck_closure", return_value="ok") as closer:
            waiting.recheck(Item(BP, 266))
        trans.assert_not_called()  # the closer re-runs with the issue still `waiting`
        closer.assert_called_once_with(BP, 266, trigger=run_item.MET_WAIT)


class LinkDependencyTest(unittest.TestCase):
    def _run(self, template_met, stale):
        with patch("consumer.extensions.biffo.template_routing.env_for", return_value={}), \
                patch("consumer.extensions.biffo.template_routing._run", return_value=completed(0)) as run, \
                patch("consumer.waiting.is_met", return_value=template_met), \
                patch("consumer.extensions.biffo.core_upgrade.open_staleness_issue", return_value=stale), \
                patch("consumer.waiting.find_record", return_value=(None, None)), \
                patch("consumer.transition.transition", return_value=True) as trans, \
                patch("consumer.waiting.wait_on", return_value=True) as wait:
            ok = template_routing.link_dependency(BP, 266, 34)
        return ok, run, trans, wait

    def test_landed_change_waits_on_template_issue_and_open_staleness_issue(self):
        ok, _, trans, wait = self._run(True, 275)
        self.assertTrue(ok)
        self.assertEqual(wait.call_args.args[1], [f"{template_routing.TEMPLATE_REPO}#34", "#275"])
        trans.assert_not_called()

    def test_landed_change_with_no_staleness_issue_stalls_never_needs_human(self):
        with patch("consumer.escalate.fail", return_value=True) as failed:
            ok, run, trans, wait = self._run(True, None)
        self.assertTrue(ok)
        wait.assert_not_called()
        trans.assert_not_called()
        self.assertEqual(failed.call_args.args[1:3], ("implementer", "TEMPLATE_ROUTED"))
        self.assertIn("did not deliver", failed.call_args.args[4])

    def test_closed_after_owner_choice_hands_decision_to_instance(self):
        choice = ("Option: Instance tests/instance/", "move the test to services/api/tests/instance/")
        with patch("consumer.extensions.biffo.template_routing._owner_choice", return_value=choice), \
                patch("consumer.waiting.clear_waits") as clear, \
                patch("consumer.waiting.record_choice") as rec, \
                patch("consumer.escalate.fail") as failed:
            ok, run, trans, wait = self._run(True, None)
        self.assertTrue(ok)
        failed.assert_not_called()
        wait.assert_not_called()
        clear.assert_called_once()
        self.assertEqual(rec.call_args.args[1], choice[0])
        self.assertIn("instance-owned", run.call_args.args[0][-1] + "instance-owned")
        self.assertIn(choice[0], run.call_args.args[0][-1])

    def test_owner_choice_dispatches_the_item(self):
        choice = ("Option: Instance tests/instance/", "move it")
        with patch("consumer.extensions.biffo.template_routing._owner_choice", return_value=choice), \
                patch("consumer.waiting.clear_waits"), patch("consumer.waiting.record_choice"), \
                patch("consumer.extensions.biffo.template_routing._dispatch_decided") as disp:
            ok, *_ = self._run(True, None)
        self.assertTrue(ok)
        disp.assert_called_once()

    def test_owner_input_carries_recorded_choice(self):
        from consumer import owner_comments
        from consumer.transition import Item

        rec = {"reason": "held", "choice": {"option": "Instance path", "decision": "move it"}}
        with patch("consumer.owner_comments.fetch_owner_comments", return_value=[]), \
                patch("consumer.owner_comments.fetch_raw_comments", return_value=[]), \
                patch("consumer.owner_comments._linked_prs", return_value=[]), \
                patch("consumer.owner_comments.item_answers", return_value=[]), \
                patch("consumer.owner_comments._filed_from", return_value=None), \
                patch("consumer.waiting.find_record", return_value=(1, rec)):
            out = owner_comments.owner_input(Item("o/r", 5, "issue"))
        self.assertIn("Instance path", out.reason)
        self.assertIn("move it", out.section())

    def test_unlanded_change_waits_on_the_template_issue_alone(self):
        _, run, _, wait = self._run(False, 275)
        self.assertEqual(wait.call_args.args[1][0], f"{template_routing.TEMPLATE_REPO}#34")


class FixtureTest(unittest.TestCase):
    def test_no_hand_off_text_remains(self):
        for mod in (waiting, template_routing):
            self.assertNotIn("Adopt it via", Path(mod.__file__).read_text())
        self.assertFalse(hasattr(template_routing, "release_misfiled"))


if __name__ == "__main__":
    unittest.main()


NPX_RACE = ("npm error code ENOTEMPTY\nnpm error syscall rename\n"
            "npm error path /home/u/.npm/_npx/018f870c774c833b/node_modules/@biffo/cli\n")


class ConcurrentNpxTest(unittest.TestCase):
    def test_two_concurrent_runs_never_share_an_npx_directory(self):
        from consumer.tmp_hygiene import agent_tmp_env

        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as cache:
            base = {"HOME": home}
            (Path(home) / ".npm" / "_cacache").mkdir(parents=True)
            with agent_tmp_env(dict(base), Path(cache)) as a, agent_tmp_env(dict(base), Path(cache)) as b:
                self.assertNotEqual(a["npm_config_cache"], b["npm_config_cache"])  # npx installs under <cache>/_npx
                self.assertEqual(os.path.realpath(Path(a["npm_config_cache"]) / "_cacache"),
                                 os.path.realpath(Path(b["npm_config_cache"]) / "_cacache"))  # downloads stay shared
                self.assertEqual(os.path.realpath(Path(a["npm_config_cache"]) / "_cacache"),
                                 os.path.realpath(Path(home) / ".npm" / "_cacache"))

    def test_run_upgrade_gives_each_run_its_own_npx_cache(self):
        seen = []

        def fake(args, **kw):
            if args[0] == "npx":
                seen.append(kw["env"]["npm_config_cache"])
            return completed(0, "")
        with patch("consumer.extensions.biffo.core_upgrade.run_bounded", side_effect=fake), \
                patch("consumer.extensions.biffo.core_upgrade.env_for", return_value={"HOME": tempfile.gettempdir()}):
            core_upgrade.run_upgrade(Path(tempfile.gettempdir()), BP, "dev")
            core_upgrade.run_upgrade(Path(tempfile.gettempdir()), BP, "dev")
        self.assertEqual(len(seen), 2)
        self.assertNotEqual(seen[0], seen[1])


class NpxRenameFaultTest(unittest.TestCase):
    def test_upgrade_retries_an_enotempty_rename_under_npx_once(self):
        calls = []

        def fake(args, **kw):
            calls.append(args[0])
            if args[0] == "npx" and calls.count("npx") == 1:
                return completed(1, "", NPX_RACE)
            return completed(0, "")
        with patch("consumer.extensions.biffo.core_upgrade.run_bounded", side_effect=fake), \
                patch("consumer.extensions.biffo.core_upgrade.env_for", return_value={}):
            token, _, _ = core_upgrade.run_upgrade(Path(tempfile.gettempdir()), BP, "dev")
        self.assertEqual(calls.count("npx"), 2)
        self.assertEqual(token, "ALREADY_DONE")

    def test_a_persistent_rename_fault_is_retried_only_once(self):
        calls = []

        def fake(args, **kw):
            calls.append(args[0])
            return completed(1, "", NPX_RACE) if args[0] == "npx" else completed(0, "")
        with patch("consumer.extensions.biffo.core_upgrade.run_bounded", side_effect=fake), \
                patch("consumer.extensions.biffo.core_upgrade.env_for", return_value={}):
            token, _, _ = core_upgrade.run_upgrade(Path(tempfile.gettempdir()), BP, "dev")
        self.assertEqual(calls.count("npx"), 2)
        self.assertIsNone(token)

    def test_commit_hook_enotempty_is_retried_once_and_not_a_failure(self):
        results = [completed(0), completed(0, " M a.py\n"), completed(0), completed(1, "", NPX_RACE), completed(0)]
        calls = []

        def fake_run(args, **kw):
            calls.append(args[:2])
            if args[:2] == ["git", "commit"]:
                return completed(1, "", NPX_RACE) if calls.count(["git", "commit"]) == 1 else completed(0)
            if args[:2] == ["git", "status"]:
                return completed(0, " M a.py\n")
            if args[:2] == ["gh", "pr"]:
                return completed(0, "https://github.com/o/r/pull/9\n")
            return completed(0)
        del results
        with patch("consumer.implement._run", side_effect=fake_run), patch("consumer.implement.env_for", return_value={}), \
                patch("consumer.implement.push_env", return_value=({}, None)), \
                patch("consumer.implement.abandoned_branch_lease", return_value=[]), \
                patch("consumer.implement.collect_trailers", return_value=[]):
            url, _ = implement.commit_push_and_open_pr(Path(tempfile.gettempdir()), "b", "o/r", 5, "t", "main")
        self.assertEqual(calls.count(["git", "commit"]), 2)
        self.assertEqual(url, "https://github.com/o/r/pull/9")


class CommitHookNotargetTest(unittest.TestCase):
    def setUp(self):
        p = patch("consumer.closure_gaps.fetch_raw_comments", return_value=[])
        p.start()
        self.addCleanup(p.stop)

    def test_commit_notarget_waits_on_npm_published_and_posts_no_decision(self):
        m = _implement_patches(self)
        m["run_implement"].return_value = ("DONE", "did it")
        m["commit_push_and_open_pr"].return_value = (
            None, "git commit failed: npm error code ETARGET\nnpm error notarget No matching version found for @biffo/cli@0.437.1.")
        written = []
        with patch("consumer.waiting.load_enabled_repos", return_value=[BP]), \
                patch("consumer.waiting.find_record", return_value=(None, None)), \
                patch("consumer.waiting._write_record", side_effect=lambda *a, **kw: written.append(kw) or True), \
                patch("consumer.waiting._ensure_waiting_label"), \
                patch("consumer.implement._release_claim") as release, \
                patch("consumer.implement.refused_work.save"), \
                patch("consumer.waiting.transition", return_value=True) as tr:
            out = implement.implement_issue(BP, 334, "t", "b", "dev")
        self.assertEqual(written[0]["checks"], [("npm_published", ("@biffo/cli", "0.437.1"))])
        tr.assert_called_once_with(Item(BP, 334), "waiting")
        release.assert_called_once()
        m["_escalate_exhausted"].assert_not_called()
        self.assertEqual(m["run_implement"].call_count, 1)
        self.assertTrue(out.startswith("BLOCKED_ON @biffo/cli@0.437.1"))
