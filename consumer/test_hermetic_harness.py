"""Harness self-tests. Hermetic assertions only apply when run under scripts/test.sh."""
import ast
import os
import sys
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from consumer import _testing

HARNESS = os.environ.get(_testing.HARNESS_FLAG) == "1"


class BuildEnvTest(unittest.TestCase):
    def test_env_is_hermetic(self):
        with tempfile.TemporaryDirectory() as d:
            env = _testing.build_env({"PATH": "/usr/bin:/bin", "HOME": "/real"}, root=d)
        self.assertTrue(env["HOME"].startswith(d))
        self.assertEqual(env["FLEET_BOT_LOGINS"], "")
        self.assertEqual(env["AWS_ENDPOINT_URL"], "http://127.0.0.1:9")

    def test_shim_fails_gh_and_git_push_only(self):
        with tempfile.TemporaryDirectory() as d:
            env = _testing.build_env({"PATH": "/usr/bin:/bin"}, root=d)
            gh = subprocess.run(["gh", "issue", "create"], env=env, capture_output=True, text=True)
            push = subprocess.run(["git", "push"], env=env, capture_output=True, text=True)
            ver = subprocess.run(["git", "--version"], env=env, capture_output=True, text=True)
        self.assertEqual(gh.returncode, 97)
        self.assertIn("unmocked gh call in tests", gh.stderr)
        self.assertEqual(push.returncode, 97)
        self.assertEqual(ver.returncode, 0)


@unittest.skipUnless(HARNESS, "run via scripts/test.sh")
class UnderHarnessTest(unittest.TestCase):
    def test_unmocked_gh_issue_create_fails(self):
        r = subprocess.run(["gh", "issue", "create", "--title", "x"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 97)
        self.assertIn("unmocked gh call in tests", r.stderr)

    def test_home_is_a_temp_dir(self):
        self.assertNotEqual(Path.home(), Path("/home") / os.environ.get("USER", ""))

    def test_credentials_resolve_to_empty_temp(self):
        self.assertFalse((Path.home() / ".config" / "biffo-fleet-app.pem").exists())


class ZeroLeakGuardTest(unittest.TestCase):
    def test_full_suite_leaves_no_temp_entries(self):
        repo = Path(__file__).resolve().parent.parent
        mods = [f"consumer.{p.stem}" for p in sorted(Path(__file__).parent.glob("test_*.py"))
                if p.stem != Path(__file__).stem]  # this module would recurse
        with tempfile.TemporaryDirectory() as fresh:
            env = dict(os.environ, TMPDIR=fresh)
            r = subprocess.run([sys.executable, "-m", "consumer._testing", *mods],
                               cwd=repo, env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr[-2000:])
            self.assertEqual(os.listdir(fresh), [])


def _is_call_to(n, name):
    return isinstance(n, ast.Call) and (
        (isinstance(n.func, ast.Attribute) and n.func.attr == name)
        or (isinstance(n.func, ast.Name) and n.func.id == name))


def _keys(nodes):
    return {ast.unparse(n) for n in nodes}


def leaky_tempdirs(src: str) -> list[str]:
    """Names of functions that create a temp dir they never remove.

    mkdtemp() needs addCleanup(shutil.rmtree, <target>) or shutil.rmtree(<target>);
    a TemporaryDirectory() that is not a context manager needs addCleanup(<target>.cleanup).
    """
    bad = []
    for fn in ast.walk(ast.parse(src)):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        removed, cleaned = set(), set()
        for n in ast.walk(fn):
            if not isinstance(n, ast.Call):
                continue
            f = n.func
            if isinstance(f, ast.Attribute) and f.attr in ("addCleanup", "addClassCleanup") and n.args:
                first = n.args[0]
                if ast.unparse(first).split(".")[-1] == "rmtree":
                    removed |= _keys(n.args[1:2])
                elif isinstance(first, ast.Attribute) and first.attr == "cleanup":
                    cleaned.add(ast.unparse(first.value))
            elif _is_call_to(n, "rmtree") and n.args:
                removed |= _keys(n.args[:1])
        for n in ast.walk(fn):
            if not isinstance(n, (ast.Assign, ast.Expr)):
                continue  # with-items and other uses are not flagged
            value = n.value
            targets = [ast.unparse(t) for t in n.targets] if isinstance(n, ast.Assign) else []
            for c in ast.walk(value):
                if _is_call_to(c, "mkdtemp"):
                    if not targets or not (set(targets) & removed):
                        bad.append(f"{fn.name}:{','.join(targets) or '<unassigned mkdtemp>'}")
                elif _is_call_to(c, "TemporaryDirectory") and c is value:
                    if not targets or not (set(targets) & cleaned):
                        bad.append(f"{fn.name}:{','.join(targets) or '<unassigned TemporaryDirectory>'}")
    return bad


def unguarded_check_pass_loops(src: str) -> bool:
    """True when a test module runs the real poll._check_pass_loop() without stopping the daemon thread that
    fleet_metrics.start_publish_if_due() starts (it writes under FLEET_STATE_DIR and outlives the test's temp dir)."""
    runs_it = any(_is_call_to(n, "_check_pass_loop") for n in ast.walk(ast.parse(src)))
    return runs_it and "start_publish_if_due" not in src and "fleet_metrics.threading.Thread" not in src


class PublishThreadGuardTest(unittest.TestCase):
    def test_no_test_runs_the_check_pass_with_a_live_publish_thread(self):
        bad = [p.name for p in sorted(Path(__file__).parent.glob("test_*.py"))
               if p.name != Path(__file__).name and unguarded_check_pass_loops(p.read_text())]
        self.assertEqual(bad, [], "runs poll._check_pass_loop() without patching fleet_metrics.start_publish_if_due")

    def test_the_guard_flags_an_unpatched_loop(self):
        self.assertTrue(unguarded_check_pass_loops("def t():\n    poll._check_pass_loop()\n"))
        self.assertFalse(unguarded_check_pass_loops(
            "def t():\n    patch('consumer.fleet_metrics.start_publish_if_due')\n    poll._check_pass_loop()\n"))
        self.assertFalse(unguarded_check_pass_loops("def t():\n    patch.object(poll, '_check_pass_loop')\n"))


class MkdtempLintTest(unittest.TestCase):
    def test_every_mkdtemp_in_tests_is_removed(self):
        bad = []
        for path in sorted(Path(__file__).parent.glob("test_*.py")):
            if path.name == Path(__file__).name:
                continue
            bad += [f"{path.name}:{b}" for b in leaky_tempdirs(path.read_text())]
        self.assertEqual(bad, [], "temp dir created but never removed in same function")

    def test_unrelated_addcleanup_does_not_count(self):
        src = (
            "def setUp(self):\n"
            "    d = tempfile.mkdtemp()\n"
            "    p = patch.dict(os.environ, {'X': d})\n"
            "    self.addCleanup(p.stop)\n"
        )
        self.assertEqual(leaky_tempdirs(src), ["setUp:d"])
        src2 = "def setUp(self):\n    d = tempfile.TemporaryDirectory()\n    self.addCleanup(p.stop)\n"
        self.assertEqual(leaky_tempdirs(src2), ["setUp:d"])

    def test_proper_cleanups_pass(self):
        for body in (
            "d = tempfile.mkdtemp()\n    self.addCleanup(shutil.rmtree, d, True)",
            "d = tempfile.mkdtemp()\n    shutil.rmtree(d)",
            "d = tempfile.TemporaryDirectory()\n    self.addCleanup(d.cleanup)",
            "with tempfile.TemporaryDirectory() as d:\n        pass",
        ):
            self.assertEqual(leaky_tempdirs(f"def t(self):\n    {body}\n"), [], body)


if __name__ == "__main__":
    unittest.main()
