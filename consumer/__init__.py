import os
import sys

# Bare `python3 -m unittest ...` must be hermetic too: apply the harness env in-process
# before any test module imports. Only when launched via unittest, never in production.
# Limitation: this only runs when the `consumer` package is imported. Running unittest from
# inside `consumer/` (e.g. `cd consumer && python3 -m unittest test_x`) imports test modules as
# top-level modules, so this hook does NOT engage. Use `scripts/test.sh` or run from the repo root.
def _launched_by_unittest() -> bool:
    spec = getattr(sys.modules.get("__main__"), "__spec__", None)
    name = getattr(spec, "name", "") or ""
    return name == "unittest" or name.startswith("unittest.")


if not os.environ.get("FLEET_TEST_HARNESS") and _launched_by_unittest():
    from consumer import _testing as _t

    os.environ.update(_t.build_env())
