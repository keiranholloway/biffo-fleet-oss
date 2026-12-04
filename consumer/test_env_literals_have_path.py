"""Guard: a test env dict handed to a subprocess must keep PATH, or an unmocked `gh`
bypasses the hermetic harness's shim directory and reaches whatever real gh is installed."""
import re
import unittest
from pathlib import Path

HERE = Path(__file__).parent
# Assigned / keyword-passed dict literals (FAKE_ENV = {...}, env=..., return_value=...), not assertion operands.
_LITERAL = re.compile(r"(?<==)\s*\{[^{}]*\"GH_TOKEN\"[^{}]*\}")


class EnvLiteralsKeepPathTest(unittest.TestCase):
    def test_no_env_literal_lacks_path(self):
        bad = []
        for f in sorted(HERE.glob("test_*.py")):
            if f.name == Path(__file__).name:
                continue
            for m in _LITERAL.finditer(f.read_text()):
                body = m.group(0)
                if "PATH" not in body and "os.environ" not in body:
                    bad.append(f"{f.name}: {m.group(0).strip()}")
        self.assertEqual(bad, [], "env literals without PATH bypass the gh shim")


if __name__ == "__main__":
    unittest.main()
