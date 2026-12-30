"""bin/tmp_guard.py: the PreToolUse hook that refuses literal /tmp paths and too many pytest workers, and its wiring
into every agent."""
import glob
import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GUARD = ROOT / "bin" / "tmp_guard.py"


def run_guard(payload) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(GUARD)], input=json.dumps(payload), text=True,
                          capture_output=True, check=False)


def bash(cmd: str) -> dict:
    return {"tool_name": "Bash", "tool_input": {"command": cmd}}


class TmpGuardTest(unittest.TestCase):
    def test_literal_tmp_paths_are_refused(self):
        for cmd in ("mkdir /tmp/up", "cd /tmp && ls", "git clone x /tmp/src-is", "cp a \"/tmp/pm\"",
                    "tar -C /tmp/x -xf a.tar", "echo hi > /tmp/out", "ls /tmp"):
            r = run_guard(bash(cmd))
            self.assertEqual(r.returncode, 2, cmd)
            self.assertIn("$TMPDIR", r.stderr)

    def test_tmpdir_and_lookalikes_pass(self):
        for cmd in ("mkdir \"$TMPDIR/up\"", "mktemp -d", "ls /var/tmp/x", "cat ./tmp/a", "ls $HOME/tmp",
                    "ls /tmpfoo", "echo ${TMPDIR:-/tmp}", "ls src/tmp/a"):
            self.assertEqual(run_guard(bash(cmd)).returncode, 0, cmd)

    def test_file_tools(self):
        for tool in ("Write", "Edit"):
            self.assertEqual(run_guard({"tool_name": tool, "tool_input": {"file_path": "/tmp/a.txt"}}).returncode, 2)
            self.assertEqual(run_guard({"tool_name": tool, "tool_input": {"file_path": "/home/u/a.txt"}}).returncode, 0)

    def test_unparseable_input_fails_open(self):
        r = subprocess.run([sys.executable, str(GUARD)], input="not json", text=True, capture_output=True)
        self.assertEqual(r.returncode, 0)

    def test_every_agent_settings_wires_the_hook(self):
        files = glob.glob(str(ROOT / ".claude" / "settings" / "*.settings.json"))
        self.assertTrue(files)
        for f in files:
            hooks = json.loads(Path(f).read_text())["hooks"]["PreToolUse"]
            cmds = [h["command"] for entry in hooks for h in entry["hooks"]]
            self.assertTrue(any("bin/tmp_guard.py" in c for c in cmds), f)
            matcher = hooks[0]["matcher"]
            for tool in ("Bash", "Write", "Edit"):
                self.assertIn(tool, matcher)


class XdistWorkerGuardTest(unittest.TestCase):
    """biffo-fleet#1335. guards: a prosecutor ran the first command below at 2026-12-08T10:16:24Z, three minutes after
    #1333's PYTEST_XDIST_AUTO_NUM_WORKERS cap deployed: `env -i` dropped the variable and `-n 8` never read it, so 8
    workers plus the controller (11 x python, 4,301 MB) put its scope past MemoryMax=4G and it was OOM-killed."""

    REFUSED = [
        'env -i CI=true PATH="$PATH" TMPDIR="$TMPDIR" HOME="$TMPDIR/home" UV_PROJECT_ENVIRONMENT="$TMPDIR/venv" '
        '"$U" run --no-sync pytest -q -p no:cacheprovider -n 8 2>&1 | grep -v Warning | tail -30',
        "pytest -n auto",
        "uv run pytest -n logical tests",
        "timeout 200 uv run pytest -n12",
        "python -m pytest --numprocesses=12 tests",
        "python3 -m pytest --numprocesses 6",
        "py.test -n=5",
        'bash -c "cd x && pytest -n 8"',
        'PYTEST_ADDOPTS="-n 8" pytest -q',
    ]
    ALLOWED = [
        "pytest -n 4", "uv run pytest -n2 -q", "pytest -n 0", "pytest -q tests", "pytest --no-header -n 3",
        "grep -n pytest pyproject.toml", "cat pytest.ini; head -n 50 conftest.py", "sed -n 1,5p a | pytest -q",
        "pytest -q 2>&1 | tail -n 40", "pip show pytest-xdist",
    ]

    def test_more_workers_than_the_cap_are_refused(self):
        for cmd in self.REFUSED:
            with self.subTest(cmd=cmd):
                r = run_guard(bash(cmd))
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertIn("4G memory cap", r.stderr)
                self.assertIn("-n 4", r.stderr)

    def test_the_cap_or_fewer_and_other_tools_pass(self):
        for cmd in self.ALLOWED:
            with self.subTest(cmd=cmd):
                r = run_guard(bash(cmd))
                self.assertEqual(r.returncode, 0, r.stderr)

    def test_the_hook_cap_is_the_environment_cap(self):
        """The hook is stdlib only and cannot import it, so the two numbers are held together here."""
        import importlib.util

        from consumer import tmp_hygiene

        spec = importlib.util.spec_from_file_location("tmp_guard", GUARD)
        guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard)
        self.assertEqual(guard.XDIST_MAX_WORKERS, tmp_hygiene.XDIST_AUTO_WORKERS)


class HeavyJobsGuardTest(unittest.TestCase):
    """biffo-fleet#1375. guards: at 2026-12-30T06:15:39Z an implementer backgrounded `pnpm install && vitest` for
    eight frontend trees in one loop; 8 x node = 4,462 MB put its scope past MemoryMax=4G and it was OOM-killed."""

    REFUSED = (
        ('cd "$R"; for t in apps/a apps/b apps/c apps/d apps/e apps/f apps/g apps/h; do ( cd $t; echo "== $t"; '
        'pnpm install --frozen-lockfile >"$TMPDIR/i.log" 2>&1 && CI=1 timeout 100 ./node_modules/.bin/vitest run '
        '2>&1 | tail -5 ) & done; wait'),
        'for t in */; do\n  (cd "$t" && npm ci) &\ndone\nwait',
        'ls -d apps/* | while read t; do pnpm --dir "$t" test > "$TMPDIR/x" 2>&1 & done; wait',
        'for t in $TREES; do bash -c "cd $t && pnpm build" & done',
        'for t in a b c; do { cd $t; uv run pytest -q; } & done; wait',
        "pnpm -C a test & pnpm -C b test & pnpm -C c test & wait",
    )
    ALLOWED = (
        'for n in 1 2 3 4 5; do gh issue view $n > "$TMPDIR/$n" & done; wait',
        'for n in $PRS; do gh pr list --search "pnpm install" & done; wait',
        "printf '%s\\n' a b c d | xargs -P 2 -I{} bash -c 'cd {} && pnpm install && pnpm test'",
        'i=0; for t in */; do (cd $t && pnpm test) & (( ++i % 2 == 0 )) && wait; done; wait',
        'for t in */; do while [ $(jobs -rp | wc -l) -ge 2 ]; do wait -n; done; (cd $t && pnpm test) & done; wait',
        "for t in a b; do (cd $t && pnpm test) & done; wait",
        "(cd a && pnpm test) & (cd b && pnpm test) & wait; (cd c && pnpm test) & wait",
        "for t in */; do (cd $t && pnpm install && pnpm test) 2>&1; done",
    )

    def test_unbounded_heavy_jobs_are_refused(self):
        for cmd in self.REFUSED:
            with self.subTest(cmd=cmd):
                r = run_guard(bash(cmd))
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertIn("4G memory cap", r.stderr)
                self.assertIn("xargs -P 2", r.stderr)

    def test_light_parallel_and_bounded_heavy_jobs_pass(self):
        for cmd in self.ALLOWED:
            with self.subTest(cmd=cmd):
                r = run_guard(bash(cmd))
                self.assertEqual(r.returncode, 0, r.stderr)

    def test_the_hook_and_the_brief_state_the_dispatch_cap(self):
        import importlib.util

        from consumer import dispatch, runner

        spec = importlib.util.spec_from_file_location("tmp_guard", GUARD)
        guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard)
        self.assertEqual(guard.MEMORY_CAP, dispatch.AGENT_MEMORY_MAX)
        self.assertIn(f"{dispatch.AGENT_MEMORY_MAX} memory cap", runner.HEAVY_JOBS_INSTRUCTION)

    def test_every_agent_is_told_the_cap_and_the_limit(self):
        from consumer import runner

        for agent in runner.AGENTS:
            argv = runner.claude_command(agent, "brief", "/subject")
            prompt = argv[argv.index("--append-system-prompt") + 1]
            self.assertIn("4G memory cap", prompt, agent)
            self.assertIn("at most two heavy jobs", prompt, agent)


if __name__ == "__main__":
    unittest.main()
