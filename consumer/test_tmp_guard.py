"""bin/tmp_guard.py: the PreToolUse hook that refuses literal /tmp paths, and its wiring into every agent."""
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


if __name__ == "__main__":
    unittest.main()
