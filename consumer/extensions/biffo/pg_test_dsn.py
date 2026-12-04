"""Shared push-env helper: gives pre-push the Postgres DSN its `pg-test` lane requires.

A repo's pre-push `verify` fails closed (`pg-test-required`) on a change touching
db/imports/** or a *_pg.py module when BIFFO_TEST_PG_DSN is unset. Repos with the lane ship
`scripts/pg-test-db.sh --export`, which prints `export NAME=value` lines. Every fleet push
site (implement, build.commit_and_push, rebase) calls push_env() so they cannot drift.
Never falls back to BIFFO_SKIP_PGTEST.
"""
from __future__ import annotations

import shlex
from pathlib import Path

from consumer.dispatch import process_failure_detail, run_bounded

SCRIPT = "scripts/pg-test-db.sh"
SCRIPT_TIMEOUT_SECONDS = 600


def parse_exports(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("export "):
            continue
        try:
            parts = shlex.split(line[len("export "):])
        except ValueError:
            continue
        for part in parts:
            name, sep, value = part.partition("=")
            if sep and name.isidentifier():
                out[name] = value
    return out


def push_env(workdir: Path, env: dict | None) -> tuple[dict | None, str | None]:
    """Returns (env_for_push, failure_reason). No script: env unchanged, no failure."""
    if not (Path(workdir) / SCRIPT).is_file():
        return env, None
    try:
        result = run_bounded(["sh", SCRIPT, "--export"], cwd=workdir, env=env, timeout=SCRIPT_TIMEOUT_SECONDS)
    except Exception as exc:  # timeout or spawn failure: report, never skip the lane
        return env, f"{SCRIPT} --export failed: {exc}"
    if result.returncode != 0:
        detail = (result.stderr or "").strip() or process_failure_detail(result)
        return env, f"{SCRIPT} --export failed: {detail}"
    import os
    merged = dict(env if env is not None else os.environ)
    merged.update(parse_exports(result.stdout or ""))
    return merged, None
