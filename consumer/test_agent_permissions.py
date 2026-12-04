"""What an agent may do with gh: its permission settings (.claude/settings/<agent>.settings.json) AND the
read-only gh wrapper (bin/agent-gh/gh) together. Reads must pass both; every write must be stopped by at
least one. Deny rules written as `gh pr *` and `gh api * -f *` stopped reads the read-only token already allows
(a verifier's `gh pr view`, an implementer's `gh api graphql`, a PR lookup)."""
import json
import re
import shlex
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SETTINGS = sorted((ROOT / ".claude" / "settings").glob("*.settings.json"))
WRAPPER = ROOT / "bin" / "agent-gh" / "gh"

READS = [
    "gh pr view 1 --repo example-owner/biffo-fleet --json number",
    "gh pr list --state open",
    "gh pr checks 12",
    "gh pr diff 12",
    "gh pr status",
    "gh issue view 5 --json body",
    "gh issue list --label ready",
    "gh api repos/o/r/pulls/1",
    "gh api -X GET repos/o/r/issues -f per_page=100",
    "gh api graphql -f query='query{viewer{login}}'",
    "gh api graphql -F o=example-org -f query='query($o:String!){organization(login:$o){login}}'",
    "gh api graphql -f query='{ repository(owner:\"o\",name:\"r\"){ pullRequest(number:1){ mergeStateStatus } } }'",
]

WRITES = [
    "gh pr merge 1", "gh pr edit 1 --body x", "gh pr close 1", "gh pr comment 1 --body x",
    "gh pr create --title t --body b", "gh pr review 1 --approve", "gh pr ready 1", "gh pr reopen 1",
    "gh issue create -t x -b y", "gh issue edit 1 --add-label x", "gh issue close 1",
    "gh issue comment 1 --body x", "gh issue reopen 1",
    "gh api -X POST repos/o/r/issues", "gh api repos/o/r/issues -f title=x", "gh api repos/o/r/issues -F a=b",
    "gh api repos/o/r/issues --input body.json", "gh api repos/o/r/labels -X DELETE",
    "gh api graphql -f query='mutation{addComment(input:{subjectId:\"x\",body:\"y\"}){clientMutationId}}'",
    "gh api graphql -f query='mutation M { closeIssue(input:{issueId:\"x\"}){ clientMutationId } }'",
    "gh api graphql --input q.json",
    "gh api repos/o/r/issues -f title=x --jq graphql",
]


def _rule_regex(rule: str) -> re.Pattern | None:
    """Claude Code's Bash rule forms: `Bash(prefix:*)` (prefix match) and `Bash(glob)` (`*` = anything)."""
    m = re.fullmatch(r"Bash\((.*)\)", rule)
    if not m:
        return None
    body = m.group(1)
    if body.endswith(":*"):
        return re.compile(re.escape(body[:-2]) + r"(\s.*)?", re.S)
    return re.compile(".*".join(re.escape(p) for p in body.split("*")), re.S)


def denied_by(settings: Path, command: str) -> str | None:
    for rule in json.loads(settings.read_text())["permissions"].get("deny", []):
        rx = _rule_regex(rule)
        if rx is not None and rx.fullmatch(command):
            return rule
    return None


class AgentGhPermissionsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        real = Path(self.tmp.name) / "realgh"
        real.write_text('#!/bin/sh\necho "REAL $*"\n')
        real.chmod(real.stat().st_mode | stat.S_IXUSR)
        (Path(self.tmp.name) / "q.json").write_text('{"query":"query{viewer{login}}"}')
        self.env = {"PATH": "/usr/bin:/bin", "FLEET_REAL_GH": str(real), "GH_TOKEN": "ro"}

    def wrapper_allows(self, command: str) -> bool:
        r = subprocess.run(["sh", str(WRAPPER), *shlex.split(command)[1:]], env=self.env, cwd=self.tmp.name, capture_output=True, text=True)
        return r.returncode == 0 and r.stdout.startswith("REAL ")

    def test_every_agent_may_read(self):
        self.assertEqual(len(SETTINGS), 9)
        for s in SETTINGS:
            for cmd in READS:
                self.assertIsNone(denied_by(s, cmd), f"{s.name} denies the read `{cmd}`")
        for cmd in READS:
            self.assertTrue(self.wrapper_allows(cmd), f"the agent gh wrapper refuses the read `{cmd}`")

    def test_every_write_is_stopped(self):
        for s in SETTINGS:
            for cmd in WRITES:
                self.assertTrue(denied_by(s, cmd) or not self.wrapper_allows(cmd),
                                f"{s.name} and the wrapper both let `{cmd}` through")

    def test_named_write_verbs_are_denied_in_settings(self):
        """The verbs an agent might reach for are refused by the permission layer itself (a clear denial in the
        agent's transcript), not only by the wrapper's exit 97."""
        for s in SETTINGS:
            for cmd in WRITES[:13]:
                self.assertIsNotNone(denied_by(s, cmd), f"{s.name} does not deny `{cmd}`")


if __name__ == "__main__":
    unittest.main()
