"""The briefs of the agents that write plugin code say how Core-side state is reconciled and reported."""

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HEADING = "## Plugin authoring: Core-side state is reconciled, never hand-seeded"
STATEMENTS = (
    "When the repo is a plugin (`biffo.plugin.json` at the root)",
    "(workflow definitions, agent rows, catalog rows) is reconciled on startup, never seeded by a hand-run script",
    "a deploy does not update hand-seeded state",
    '`{"reconcile": {"status_url": "https://<domain>/api/v1/plugins/<name>/reconcile-status"}}`',
    "`report_reconciled()` (`biffo-plugin-sdk` 1.10 or later) only after every reconcile step has succeeded",
    "The shared plugin host serves that endpoint, not the plugin",
    '`{"sha": "<plugin sha last reconciled>"}` once reported and 503 until then',
)


class PluginAuthoringBriefTest(unittest.TestCase):
    def test_the_briefs_that_write_plugin_code_state_the_reconcile_contract(self):
        for agent in ("implementer", "builder"):
            text = (ROOT / ".claude" / "agents" / f"{agent}.md").read_text()
            self.assertIn(HEADING, text, agent)
            section = " ".join(text.split(HEADING, 1)[1].split("\n## ", 1)[0].split())
            for statement in STATEMENTS:
                with self.subTest(agent=agent, statement=statement):
                    self.assertIn(statement, section)


if __name__ == "__main__":
    unittest.main()
