"""The fleet cuts a release when an item waits on one that nothing else will publish (cutting releases is
the fleet's job).

Items can wait on `release_published(<owner>/<repo>, v1.2.0)` for a repo that releases by a tag push: its
`publish.yml` runs on `push: tags: v*` and publishes a package, and it makes no GitHub Release. `package.json` on dev already read 1.2.0, but no fleet step pushes
tags, so the wait could never be met.

ensure() runs where a `release_published` wait is recorded and where a pending one is re-checked
(waiting._runnable_checks). It cuts the release when every guard holds; a guard that fails is a refusal, and the
item goes to needs-human naming it. It leaves the wait alone (KEEP) when the repo is not one the fleet runs, the
tag or release already exists (a tag is never moved), the repo's own automation tags on a push to its integration
branch (for example a core-tag.yml), or the head's CI is still running.

Guards, each required:
  * the tag is `vX.Y.Z`, strictly greater than the repo's newest `vX.Y.Z` tag, and names no staging/production;
  * it is cut at the head of the integration branch: `dev` when the repo has one (every fleet repo integrates on
    dev, including tag-only package repos whose default branch may be dev), else the default branch;
  * that head's CI is green: at least one check run, all completed with success/neutral/skipped, and any commit
    statuses successful;
  * `package.json` / `pyproject.toml` at that head, when present, already carry the tag's version: the repo's own
    process bumps it in a PR, and the fleet never invents a bump;
  * one cut per tag.

The cut uses the repo's own mechanism: a repo that publishes GitHub Releases gets one (which creates its tag); a
tag-only repo gets an annotated tag, whose push starts its tag-triggered publish workflow. Both are written with
the App's installation token (`contents: write`); an App token's push, unlike GITHUB_TOKEN's, triggers workflows.
checks.release_published then sees the release, and the waiters proceed.
"""
from __future__ import annotations

import base64
import json
import re
import threading
import tomllib

from consumer import config, dev_dispatch as dd

KEEP, CUT, REFUSED = "keep", "cut", "refused"
SEMVER = re.compile(r"v(\d+)\.(\d+)\.(\d+)")
GREEN = {"success", "neutral", "skipped"}
_lock = threading.Lock()
_cut: set[tuple[str, str]] = set()  # (repo, tag) cut by this process: one cut per tag


def log(msg: str) -> None:
    print(msg, flush=True)


def _version(tag: str) -> tuple[int, int, int] | None:
    m = SEMVER.fullmatch(tag)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def _exists(repo: str, tag: str) -> bool:
    return dd._api_json(repo, f"repos/{repo}/git/ref/tags/{tag}") is not None


def _uses_releases(repo: str) -> bool:
    return bool(dd._api_json(repo, f"repos/{repo}/releases?per_page=1"))


def integration_branch(repo: str) -> str | None:
    """The base branch (`dev`, per the config) when the repo has it, else its default branch; None when neither can be read."""
    base = config.get().base_branch
    if dd._api_json(repo, f"repos/{repo}/branches/{base}") is not None:
        return base
    meta = dd._api_json(repo, f"repos/{repo}")
    return (meta or {}).get("default_branch") if isinstance(meta, dict) else None


def auto_tags(repo: str, branch: str) -> bool:
    """True when a workflow named for tags or releases runs on a push to `branch`: the repo tags itself (for example a
    core-tag.yml on `push: branches: [dev]`), so the fleet waits rather than cutting."""
    for entry in dd._api_json(repo, f"repos/{repo}/contents/.github/workflows?ref={branch}") or []:
        name = str((entry or {}).get("name") or "")
        if not re.search(r"tag|release", name, re.IGNORECASE) or not re.search(r"\.ya?ml$", name):
            continue
        doc = dd._workflow_doc(repo, name, branch)
        events = dd.triggers(doc) if doc else None
        if events and "push" in events and dd._push_runs(events["push"] or {}, branch, None) is not False:
            return True
    return False


def _newest(repo: str) -> tuple[int, int, int] | None:
    tags = dd._api_json(repo, f"repos/{repo}/tags?per_page=100") or []
    versions = [v for v in (_version(str((t or {}).get("name") or "")) for t in tags) if v]
    return max(versions) if versions else None


def ci_state(repo: str, sha: str) -> str:
    """"green", "running", or why it is not green."""
    runs = (dd._api_json(repo, f"repos/{repo}/commits/{sha}/check-runs?per_page=100") or {}).get("check_runs") or []
    if not runs:
        return f"no CI ran on {sha[:10]}, so it cannot be shown green"
    if any(r.get("status") != "completed" for r in runs):
        return "running"
    bad = sorted({f"{r.get('name')}={r.get('conclusion')}" for r in runs if r.get("conclusion") not in GREEN})
    if bad:
        return f"CI on {sha[:10]} is not green: {', '.join(bad)}"
    status = dd._api_json(repo, f"repos/{repo}/commits/{sha}/status") or {}
    if status.get("total_count") and status.get("state") != "success":
        return "running" if status.get("state") == "pending" else f"commit statuses on {sha[:10]} are {status.get('state')}"
    return "green"


def _file(repo: str, path: str, sha: str) -> str | None:
    content = dd._api_json(repo, f"repos/{repo}/contents/{path}?ref={sha}")
    try:
        return base64.b64decode((content or {}).get("content") or "").decode() if content else None
    except (ValueError, TypeError):
        return None


def version_mismatch(repo: str, sha: str, want: str) -> str:
    """Why a version file at `sha` disagrees with `want`, or ""."""
    pkg = _file(repo, "package.json", sha)
    if pkg is not None:
        try:
            got = json.loads(pkg).get("version")
        except json.JSONDecodeError:
            return "package.json is not valid JSON"
        if got != want:
            return f"package.json is at {got}, not {want}: the repo's own release PR bumps it, the fleet does not"
    py = _file(repo, "pyproject.toml", sha)
    if py is not None:
        try:
            got = (tomllib.loads(py).get("project") or {}).get("version")
        except tomllib.TOMLDecodeError:
            return "pyproject.toml is not valid TOML"
        if got is not None and got != want:
            return f"pyproject.toml is at {got}, not {want}: the repo's own release PR bumps it, the fleet does not"
    return ""


def _post(repo: str, path: str, body: dict) -> tuple[dict | None, str]:
    r = dd._run(["gh", "api", "-X", "POST", path, "--input", "-"], repo, stdin=json.dumps(body))
    if r.returncode != 0:
        return None, (r.stderr or r.stdout).strip()[:300]
    try:
        return json.loads(r.stdout or "{}"), ""
    except json.JSONDecodeError:
        return {}, ""


def cut(repo: str, tag: str, sha: str, releases: bool) -> str:
    """Writes the release; "" when done (or someone else made it first), else why it failed."""
    note = f"Release {tag}, cut by biffo-fleet at {sha} because an item waits on release_published({repo}, {tag})."
    if releases:
        _, err = _post(repo, f"repos/{repo}/releases",
                       {"tag_name": tag, "target_commitish": sha, "name": tag, "body": note, "draft": False})
    else:
        obj, err = _post(repo, f"repos/{repo}/git/tags",
                         {"tag": tag, "message": note, "object": sha, "type": "commit"})
        if not err:
            _, err = _post(repo, f"repos/{repo}/git/refs", {"ref": f"refs/tags/{tag}", "sha": (obj or {}).get("sha")})
    if err and "already exists" in err:
        return ""
    return err


def ensure(check: tuple) -> tuple[str, str]:
    """(KEEP, ""), (CUT, what was done) or (REFUSED, why) for a `release_published(repo, tag)` check; any other check
    is KEEP. Never raises."""
    primitive, args = check
    if primitive != "release_published" or len(args) != 2:
        return KEEP, ""
    repo, tag = str(args[0]), str(args[1])
    from consumer.repos import load_enabled_repos

    try:
        if repo.lower() not in {r.lower() for r in load_enabled_repos()}:
            return KEEP, ""
        with _lock:
            if (repo.lower(), tag) in _cut or _exists(repo, tag):
                return KEEP, ""
            branch = integration_branch(repo)
            if branch is None:
                return KEEP, ""
            if auto_tags(repo, branch):
                log(f"release_cut: {repo} tags itself on a push to {branch}: waiting for {tag}, not cutting it")
                return KEEP, ""
            why = _refusal(repo, tag, branch)
            if why == "running":
                log(f"release_cut: {repo} {tag}: CI on {branch} is still running, cutting on a later check")
                return KEEP, ""
            if why:
                return REFUSED, f"the fleet will not cut {tag} in {repo}: {why}"
            sha = dd._api_json(repo, f"repos/{repo}/branches/{branch}")["commit"]["sha"]
            releases = _uses_releases(repo)
            err = cut(repo, tag, sha, releases)
            if err:
                return REFUSED, f"cutting {tag} in {repo} failed: {err}"
            _cut.add((repo.lower(), tag))
        done = f"cut {tag} in {repo} at {branch} {sha[:10]} ({'GitHub Release' if releases else 'annotated tag'})"
        log(f"release_cut: {done}")
        return CUT, done
    except Exception as e:  # noqa: BLE001 -- never let a probe block recording a wait
        log(f"release_cut: could not decide on {repo} {tag}: {e!r}")
        return KEEP, ""


def _refusal(repo: str, tag: str, branch: str) -> str:
    """Why `tag` must not be cut at `branch`'s head ("running" while its CI runs), or ""."""
    want = _version(tag)
    if want is None:
        return f"{tag} is not a vX.Y.Z tag"
    if dd._forbidden(tag) or dd._forbidden(branch):
        return f"{tag} on {branch} names staging or production"
    newest = _newest(repo)
    if newest is not None and want <= newest:
        return f"{tag} is not newer than the latest tag v{'.'.join(map(str, newest))}"
    head = dd._api_json(repo, f"repos/{repo}/branches/{branch}")
    sha = ((head or {}).get("commit") or {}).get("sha") if isinstance(head, dict) else None
    if not sha:
        return f"the head of {branch} cannot be read"
    ci = ci_state(repo, sha)
    if ci != "green":
        return ci
    return version_mismatch(repo, sha, tag[1:])
