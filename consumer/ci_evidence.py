"""What GitHub Actions found on the default branch's current head (for the closer's, triage's and the implementer's
briefs) or on a PR's head (for the prosecutor's).

The closer checks an issue against a checkout of the default branch but cannot run the repo's CI lanes (a real
Postgres, the deploy) and its sandbox denies `gh`, so an issue whose evidence is "these tests pass" reached the owner
as "the closer could not confirm" while CI on that same commit had already passed every named test (for example 9 pg
tests, all green in `dev`'s RLS (real Postgres) check). This hands the closer each
check's conclusion on that commit and, for the tests the issue names, their passed/failed counts from the job logs.
"""
from __future__ import annotations

import json
import re

from consumer.credentials import env_for
from consumer.dispatch import run_bounded

TEST_NAME = re.compile(r"\btest_\w+")
MAX_LOG_JOBS = 8  # job logs read per call, at most (the jobs that ran tests come first)
RECENT = 15  # commits looked back over when the head's test jobs have not finished (a busy branch cancels
# superseded runs: on a busy `dev`, 4 of the last 5 commits can have RLS `cancelled`)
_TEST_JOB = re.compile(r"test|pg|postgres|python|rls|pytest", re.IGNORECASE)


def _api(repo: str, path: str) -> str | None:
    result = run_bounded(["gh", "api", f"repos/{repo}/{path}"], env=env_for(repo), timeout=120)
    return result.stdout if result.returncode == 0 else None


def _counts(log: str, name: str) -> tuple[int, int]:
    pattern = re.compile(rf"(?:\b{re.escape(name)}\.py::\S+|::{re.escape(name)}(?:\[[^\]\s]*\])?)\s+(PASSED|FAILED|ERROR)")
    results = pattern.findall(log)
    return results.count("PASSED"), len(results) - results.count("PASSED")


def _runs(repo: str, sha: str) -> list[dict]:
    raw = _api(repo, f"commits/{sha}/check-runs?per_page=100")
    if not raw:
        return []
    data = json.loads(raw)
    return data.get("check_runs", []) if isinstance(data, dict) else data


def _settled(runs: list[dict]) -> bool:
    """Every job that runs tests on this commit ran to a result (not still running, cancelled or skipped)."""
    tests = [r for r in runs if _TEST_JOB.search(r.get("name") or "")]
    return bool(tests) and all(r.get("conclusion") in ("success", "failure") for r in tests)


def _test_counts(repo: str, runs: list[dict], names: list[str],
                 unread: list[str] | None = None) -> dict[str, list[int]]:
    """Each named test's [passed, failed] over the jobs' logs. A job whose log could not be read is appended to
    `unread` (by name) and skipped: what it held is not known, so a test absent from the rest is not "not found"."""
    found: dict[str, list[int]] = {}
    done = [r for r in runs if r.get("status") == "completed" and (r.get("app") or {}).get("slug") == "github-actions"]
    done.sort(key=lambda r: 0 if _TEST_JOB.search(r.get("name") or "") else 1)
    for run in done[:MAX_LOG_JOBS]:
        log = _api(repo, f"actions/jobs/{run.get('id')}/logs")
        if log is None:
            if unread is not None:
                unread.append(str(run.get("name") or run.get("id")))
            continue
        for name in names:
            passed, failed = _counts(log, name)
            if passed or failed:
                total = found.setdefault(name, [0, 0])
                total[0] += passed
                total[1] += failed
        if len(found) == len(names):
            break
    return found


def _recent_shas(repo: str, branch: str | None = None) -> list[str]:
    """The branch's (default: the default branch's) last RECENT commits, newest first."""
    raw = (_api(repo, f"commits?{f'sha={branch}&' if branch else ''}per_page={RECENT}") or "").strip()
    shas = [c.get("sha", "") for c in json.loads(raw)] if raw.startswith("[") else [raw.split()[0]] if raw else []
    return [s for s in shas if s]


def ci_evidence(repo: str, ref: str, text: str, *, heading: str, look_back: bool = True) -> str:
    """The CI section for an agent's brief at `ref` (a branch or a sha), or "" when its checks cannot be read. Never
    raises. `heading` is the section's title, formatted with `sha` (the head's first 8). With `look_back`, when the
    head's test jobs have not run to a result (running, or cancelled by a newer push), the named tests are read from
    the newest of the last RECENT commits whose test jobs have, and the brief says which; a PR's head is judged on
    its own runs only (an older push's pass says nothing about the head)."""
    try:
        shas = _recent_shas(repo, ref) if look_back else [ref]
        if not shas:
            return ""
        head_runs = _runs(repo, shas[0])
        if not head_runs:
            return ""
        lines = [f"- {r.get('name')}: {r.get('conclusion') or r.get('status')}" for r in head_runs]
        section = f"\n\n## {heading.format(sha=shas[0][:8])}\n" + "\n".join(lines)
        names = sorted(set(TEST_NAME.findall(text or "")))
        if names:
            sha, runs = shas[0], head_runs
            if not _settled(head_runs):
                for older in shas[1:]:
                    older_runs = _runs(repo, older)
                    if _settled(older_runs):
                        sha, runs = older, older_runs
                        break
            unread: list[str] = []
            found = _test_counts(repo, runs, names, unread)
            tests = [f"- {n}: {p} passed, {f} failed" for n, (p, f) in sorted(found.items())]
            # A log that could not be read is not evidence of absence: the brief says so, never "not found".
            missing = (f"could not be read (the log of {', '.join(unread)} could not be read)" if unread
                       else "not found in these runs' logs")
            tests += [f"- {n}: {missing}" for n in names if n not in found]
            where = ("those runs" if sha == shas[0] else
                     f"the newest finished runs, at `{sha[:8]}` ({shas.index(sha)} commit(s) before the head, whose "
                     "test jobs have not finished)")
            section += f"\n\nTests this issue names, as {where} reported them:\n" + "\n".join(tests)
        return section + ("\n\nThese are GitHub's own results for those commits. A named test reported passed is "
                          "verified even though you cannot run it; one reported failed, or not found, is not.")
    except Exception:  # noqa: BLE001 -- evidence is optional; the agent still runs without it
        return ""


def default_branch_ci_evidence(repo: str, branch: str, text: str) -> str:
    """ci_evidence() for the closer's, triage's and the implementer's briefs: the default branch's head."""
    return ci_evidence(repo, branch, text, heading=(f"CI on the default branch (GitHub Actions on `{branch}` at "
                                                   "`{sha}`, the commit this checkout is at)"))


def pr_head_ci_evidence(repo: str, sha: str, text: str) -> str:
    """ci_evidence() for the prosecutor's brief: the PR head's own check runs and the named tests' results there. The
    prosecutor's sandbox cannot run a repo's CI lanes (a real Postgres, the deploy); without this an UNVERIFIED on
    "these tests pass" went to the owner while CI on that head had run them."""
    return ci_evidence(repo, sha, text, heading="CI on this PR's head (GitHub Actions at `{sha}`, the commit this "
                                                "checkout is at)", look_back=False)
