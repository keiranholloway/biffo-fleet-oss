"""Hermetic test harness: run the suite with `scripts/test.sh` (or `python3 -m consumer._testing`).

Sets, BEFORE any test module imports, a throwaway HOME, an invalid GH_TOKEN, temp state
paths/lock dirs, dummy AWS credentials with an unreachable endpoint, and puts shims for `gh`
and `git push` first on PATH that exit 97 ("unmocked gh call in tests"). A missing mock is
then a red test, not a production side effect.
"""
from __future__ import annotations

import atexit
import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from unittest.mock import patch

UNMOCKED_EXIT = 97
HARNESS_FLAG = "FLEET_TEST_HARNESS"
TEST_CONFIG = Path(__file__).resolve().parent / "fixtures" / "test-estate-config.toml"


def _write_shim(path: Path, body: str) -> None:
    path.write_text(body)
    path.chmod(0o755)


def build_env(base: dict | None = None, root: str | None = None) -> dict:
    """Return a hermetic copy of `base` (default os.environ). Creates temp dirs under `root`."""
    env = dict(os.environ if base is None else base)
    if root is None:
        root = tempfile.mkdtemp(prefix="biffo-fleet-test-")
        atexit.register(shutil.rmtree, root, True)
    home = Path(root) / "home"
    shim = Path(root) / "shims"
    for d in (home, shim, Path(root) / "gh-config"):
        d.mkdir(parents=True, exist_ok=True)
    real_git = shutil.which("git", path=env.get("PATH")) or "/usr/bin/git"
    _write_shim(shim / "gh", f'#!/bin/sh\necho "unmocked gh call in tests: gh $*" >&2\nexit {UNMOCKED_EXIT}\n')
    # No real systemd scopes from tests: the probe fails, so agents run unscoped (dispatch._scopes_work()).
    _write_shim(shim / "systemd-run", '#!/bin/sh\necho "no user scopes in tests" >&2\nexit 1\n')
    _write_shim(shim / "git", (
        '#!/bin/sh\n'
        'for a in "$@"; do\n'
        f'  if [ "$a" = push ]; then echo "unmocked git push in tests" >&2; exit {UNMOCKED_EXIT}; fi\n'
        'done\n'
        f'exec "{real_git}" "$@"\n'
    ))
    env.update({
        HARNESS_FLAG: "1",
        "HOME": str(home),
        "GH_TOKEN": "invalid-test-token",
        "GITHUB_TOKEN": "invalid-test-token",
        "GH_CONFIG_DIR": str(Path(root) / "gh-config"),
        "FLEET_BOT_LOGINS": "",
        # The suite runs against a config holding the estate's values, never the operator's real one.
        "BIFFO_FLEET_CONFIG": str(TEST_CONFIG),
        "FLEET_HEARTBEAT_PATH": str(Path(root) / "heartbeat"),
        "FLEET_STATE_DIR": str(Path(root) / "state"),
        "AWS_ACCESS_KEY_ID": "test",
        "AWS_SECRET_ACCESS_KEY": "test",
        "AWS_DEFAULT_REGION": "us-east-1",
        "AWS_REGION": "us-east-1",
        "AWS_ENDPOINT_URL": "http://127.0.0.1:9",
        "AWS_EC2_METADATA_DISABLED": "true",
        "PATH": f"{shim}{os.pathsep}{env.get('PATH', '')}",
    })
    for k in ("AWS_PROFILE", "AWS_SESSION_TOKEN", "AWS_SHARED_CREDENTIALS_FILE", "AWS_CONFIG_FILE"):
        env.pop(k, None)
    env["TMPDIR"] = root
    return env


def _no_branch(item):
    raise LookupError("no decider in this test")


# Class or test decorators for a test whose subject is not these reads (unmocked, they now defer the step).
# The decider cannot run, so escalate gives the fallback question.
no_decider = mock.patch("consumer.escalate._branch_for_decider", new=_no_branch)
# The PR a `release` route reads names no issue, so none is released.
pr_names_no_issue = mock.patch("consumer.poll.fetch_pr", new=lambda repo, number: {})


def row_comments(rows):
    """Patch: owner_comments.fetch_raw_comments() answers each item's comments from the `comments` of `rows`,
    standing in for the per-item REST read that follows a mocked `gh issue|pr list`."""
    by_number = {r["number"]: r.get("comments", []) for r in rows}
    return mock.patch("consumer.owner_comments.fetch_raw_comments", side_effect=lambda repo, n: by_number.get(n, []))


class LabelRecorder:
    """In-memory stand-in for GitHub's label API, for behaviour-preservation tests (ADR-0020
    path 1). Used as a context manager it replaces `subprocess.run`, answers
    `gh issue|pr view --json labels` from its store, applies `gh issue|pr edit
    --add-label/--remove-label` to the store, and records every label write as
    `(entity, repo, number, added, removed)` in `.writes`. Everything else succeeds with empty
    output. A call site's behaviour is `labels_written(fn)`; a later milestone asserts the same
    call site yields an equal result before and after its writer is replaced.
    """

    def __init__(self, labels: dict | None = None):
        # {(repo, number): {labels}}
        self.labels = {k: set(v) for k, v in (labels or {}).items()}
        self.writes: list[tuple] = []
        self.other_calls: list[list[str]] = []

    @staticmethod
    def _opt(args: list[str], flag: str) -> list[str]:
        return [args[i + 1] for i, a in enumerate(args[:-1]) if a == flag]

    def run(self, args, *_a, **_k):
        args = list(args)
        done = subprocess.CompletedProcess(args, 0, "", "")
        if args[:1] != ["gh"] or len(args) < 4 or args[1] not in ("issue", "pr"):
            self.other_calls.append(args)
            return done
        entity, verb, number = args[1], args[2], args[3]
        repo = (self._opt(args, "--repo") or [""])[0]
        key = (repo, int(number)) if number.isdigit() else None
        if verb == "view" and key and "labels" in ",".join(self._opt(args, "--json")).split(","):
            names = sorted(self.labels.get(key, set()))
            jq = (self._opt(args, "--jq") or [""])[0]
            out = json.dumps({"labels": names, "body": ""}) if jq.startswith("{") else json.dumps(names)
            return subprocess.CompletedProcess(args, 0, out, "")
        if verb == "edit" and key:
            added, removed = self._opt(args, "--add-label"), self._opt(args, "--remove-label")
            store = self.labels.setdefault(key, set())
            store.update(added)
            store.difference_update(removed)
            self.writes.append((entity, repo, int(number), tuple(sorted(added)), tuple(sorted(removed))))
            return done
        self.other_calls.append(args)
        return done

    def __enter__(self):
        self._patches = [mock.patch("subprocess.run", side_effect=self.run),
                         mock.patch("consumer.credentials.gh_token_for", return_value="test-token")]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in reversed(self._patches):
            p.stop()
        return False


def labels_written(call, initial: dict | None = None) -> list[tuple]:
    """Run `call()` against a LabelRecorder seeded with `initial` and return its label writes."""
    with LabelRecorder(initial) as rec:
        call()
    return rec.writes


def no_review_open_module() -> None:
    """Called from a module's setUpModule() whose PRs have no reviews to read: decide() reads them before it merges a
    PR or puts it to a person, and no request for changes is open."""
    # Entered, not start()ed: a test's patch.stopall() leaves it in place.
    unittest.enterModuleContext(patch("consumer.decide.review_rejected", return_value=False))


def main(argv: list[str]) -> int:
    root = tempfile.mkdtemp(prefix="biffo-fleet-test-")
    atexit.register(shutil.rmtree, root, True)  # every exit path, not only the finally below
    env = build_env(root=root)
    os.environ.clear()
    os.environ.update(env)
    import unittest  # noqa: PLC0415

    from consumer import reads  # noqa: PLC0415

    reads.sleep = lambda _seconds: None  # no backoff between a failed read's tries

    args = argv or ["discover"]
    try:
        prog = unittest.main(module=None, argv=[sys.argv[0], *args], exit=False)
        return 0 if prog.result.wasSuccessful() else 1
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
