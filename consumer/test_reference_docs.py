"""The generated reference (docs/reference) matches the code and covers every config key, CLI
command, label and route. CI also runs `python3 scripts/gen_reference.py --check`."""
from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_generator():
    spec = importlib.util.spec_from_file_location("gen_reference", ROOT / "scripts" / "gen_reference.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ReferenceDocsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gen = _load_generator()
        cls.pages = cls.gen.generate()

    def _text(self, name: str) -> str:
        return self.pages[f"docs/reference/{name}"]

    def test_no_drift_between_code_and_committed_pages(self):
        for rel, content in self.pages.items():
            on_disk = (ROOT / rel).read_text()
            self.assertEqual(on_disk, content, f"{rel} is stale: run python3 scripts/gen_reference.py")
        committed = {str(p.relative_to(ROOT)) for p in (ROOT / "docs/reference").rglob("*.md")}
        self.assertEqual(committed - set(self.pages), set(), "committed reference page the generator no longer makes")

    def test_every_example_config_key_is_in_the_reference(self):
        import tomllib

        doc = tomllib.loads((ROOT / "config.example.toml").read_text())
        text = self._text("config.md")
        for section, table in doc.items():
            if isinstance(table, dict):
                for key in table:
                    if isinstance(table[key], dict):
                        continue  # a per-owner / per-repo map: named by its own table
                    self.assertIn(f"`{section}.{key}`", text)

    def test_every_config_key_the_loader_reads_is_described(self):
        text = self._text("config.md")
        keys = self.gen._config_keys()
        self.assertGreater(len(keys), 20)
        for key in keys:
            self.assertIn(f"`{key}`", text)

    def test_every_cli_command_label_and_route_appears(self):
        from consumer.bounds import load_manifest
        from consumer.cli import build_parser
        from consumer.routes import ROUTES

        cli = self._text("cli.md")
        for name, _sub, _help in self.gen._subcommands(build_parser()):
            self.assertIn(f"biffo-fleet {name}", cli)
        labels = self._text("labels.md")
        manifest = load_manifest(str(ROOT))
        for label in manifest["labels"] + manifest["state_markers"] + manifest["dedup_markers"]:
            self.assertIn(f"`{label}`", labels)
        verdicts = self._text("verdicts.md")
        for (agent, outcome) in ROUTES:
            self.assertRegex(verdicts, rf"\| `{agent}` \| `{outcome}` \|")
        for tokens in manifest["verdict_tokens"].values():
            for token in tokens:
                self.assertIn(f"`{token}`", verdicts)

    def test_one_page_per_agent(self):
        for md in (ROOT / ".claude/agents").glob("*.md"):
            self.assertIn(f"docs/reference/agents/{md.stem}.md", self.pages)

    def test_site_nav_lists_every_reference_page(self):
        nav = (ROOT / "mkdocs.yml").read_text()
        for rel in self.pages:
            self.assertIn(rel.removeprefix("docs/"), nav)


if __name__ == "__main__":
    unittest.main()
