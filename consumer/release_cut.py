"""The fleet cuts a release when an item waits on one that nothing else will publish (cutting releases is
the fleet's job).

Items can wait on `release_published(<owner>/<repo>, v1.2.0)` for a repo that releases by a tag push: its
`publish.yml` runs on `push: tags: v*` and publishes a package, and it makes no GitHub Release. `package.json` on dev already read 1.2.0, but no fleet step pushes
tags, so the wait could never be met.

ensure() runs where a `release_published` wait is recorded and where a pending one is re-checked
(waiting._runnable_checks). It cuts the release when every guard holds; a guard that fails is a refusal, and the
item goes to needs-human naming it. It leaves the wait alone (KEEP) when the repo is not one the fleet runs, the
tag or release already exists (a tag is never moved), the repo's own automation tags on a push to its integration
branch (for example a core-tag.yml), the head's CI is still running, or a read a guard rests on failed (UNREAD): a
failed read is never "absent", "green", "matches" or "none", and never a refusal either, so the next check reads
again and nothing irreversible is done on a guess.

Guards, each required:
  * the tag is `vX.Y.Z`, strictly greater than the repo's newest `vX.Y.Z` tag, and names no staging/production;
  * it is cut at the head of the integration branch: `dev` when the repo has one (every fleet repo integrates on
    dev, including tag-only package repos whose default branch may be dev), else the default branch. That head is
    read once: the commit whose CI, version files and workflows were checked is the commit tagged, even when the
    branch has moved since;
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
from consumer.reads import COULD_NOT_READ

KEEP, CUT, REFUSED = "keep", "cut", "refused"
UNREAD = "unread"  # what a guard returns, in the place of its refusal, when a read it rests on failed: KEEP
_HTTP_404_RE = re.compile(r"\bHTTP 404\b")
SEMVER = re.compile(r"v(\d+)\.(\d+)\.(\d+)")
GREEN = {"success", "neutral", "skipped"}
_lock = threading.Lock()
_cut: set[tuple[str, str]] = set()  # (repo, tag) cut by this process: one cut per tag


def log(msg: str) -> None:
    print(msg, flush=True)


def _version(tag: str) -> tuple[int, int, int] | None:
    m = SEMVER.fullmatch(tag)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def _get(repo: str, path: str):
    """The JSON at `path`; None when GitHub answers 404 (absent); COULD_NOT_READ for any other failure (dd._api_json
    cannot tell the two apart). Raises RuntimeError when there is no token for the owner (ensure() takes it as KEEP)."""
    r = dd._run(["gh", "api", path], repo)
    if r.returncode != 0:
        return None if _HTTP_404_RE.search(r.stderr or "") else COULD_NOT_READ
    try:
        return json.loads(r.stdout)
    except json.JSONDecodeError:
        return COULD_NOT_READ


def _exists(repo: str, tag: str):
    """Whether the tag exists; COULD_NOT_READ when that could not be read (never "does not exist")."""
    found = _get(repo, f"repos/{repo}/git/ref/tags/{tag}")
    return found if found is COULD_NOT_READ else found is not None


def _uses_releases(repo: str):
    """Whether the repo publishes GitHub Releases; COULD_NOT_READ when that could not be read (a Release would be cut
    as a bare tag)."""
    found = _get(repo, f"repos/{repo}/releases?per_page=1")
    return found if found is COULD_NOT_READ else bool(found)


def integration_branch(repo: str):
    """The base branch (`dev`, per the config) when the repo has it, else its default branch; None when neither is
    there; COULD_NOT_READ when the base branch could not be read (never a fall back to the default branch) or the
    default branch could not."""
    base = config.get().base_branch
    found = _get(repo, f"repos/{repo}/branches/{base}")
    if found is COULD_NOT_READ:
        return COULD_NOT_READ
    if found is not None:
        return base
    meta = _get(repo, f"repos/{repo}")
    if meta is COULD_NOT_READ:
        return COULD_NOT_READ
    return (meta or {}).get("default_branch") if isinstance(meta, dict) else None


def auto_tags(repo: str, branch: str, ref: str = ""):
    """True when a workflow named for tags or releases runs on a push to `branch`: the repo tags itself (for example a
    core-tag.yml on `push: branches: [dev]`), so the fleet waits rather than cutting. The workflows are read at `ref`
    (a commit), else at `branch`. COULD_NOT_READ when the workflows (or one that might tag) could not be read: never
    "does not tag itself"."""
    ref = ref or branch
    listing = _get(repo, f"repos/{repo}/contents/.github/workflows?ref={ref}")
    if listing is None:  # no workflows directory: nothing tags it
        return False
    if not isinstance(listing, list):
        return COULD_NOT_READ
    for entry in listing:
        name = str((entry or {}).get("name") or "")
        if not re.search(r"tag|release", name, re.IGNORECASE) or not re.search(r"\.ya?ml$", name):
            continue
        doc = dd._workflow_doc(repo, name, ref)
        if doc is None:  # unreadable, or not YAML: it may be what tags the repo
            return COULD_NOT_READ
        events = dd.triggers(doc)
        if events and "push" in events and dd._push_runs(events["push"] or {}, branch, None) is not False:
            return True
    return False


def _newest(repo: str):
    """The newest `vX.Y.Z` tag as a tuple, None when the repo has none; COULD_NOT_READ when its tags could not be read
    (never "none", which would let any tag through as newer)."""
    tags = _get(repo, f"repos/{repo}/tags?per_page=100")
    if not isinstance(tags, list):
        return COULD_NOT_READ
    versions = [v for v in (_version(str((t or {}).get("name") or "")) for t in tags) if v]
    return max(versions) if versions else None


def ci_state(repo: str, sha: str) -> str:
    """"green", "running", UNREAD when a read failed, or why it is not green."""
    listed = _get(repo, f"repos/{repo}/commits/{sha}/check-runs?per_page=100")
    if not isinstance(listed, dict):
        return UNREAD
    runs = listed.get("check_runs") or []
    if not runs:
        return f"no CI ran on {sha[:10]}, so it cannot be shown green"
    if any(r.get("status") != "completed" for r in runs):
        return "running"
    bad = sorted({f"{r.get('name')}={r.get('conclusion')}" for r in runs if r.get("conclusion") not in GREEN})
    if bad:
        return f"CI on {sha[:10]} is not green: {', '.join(bad)}"
    status = _get(repo, f"repos/{repo}/commits/{sha}/status")
    if not isinstance(status, dict):  # not "no statuses": a failing one may be what it did not show
        return UNREAD
    if status.get("total_count") and status.get("state") != "success":
        return "running" if status.get("state") == "pending" else f"commit statuses on {sha[:10]} are {status.get('state')}"
    return "green"


def _file(repo: str, path: str, sha: str):
    """The file's text; None when the repo has no such file (GitHub answers 404); COULD_NOT_READ when it could not be
    read (never "absent")."""
    content = _get(repo, f"repos/{repo}/contents/{path}?ref={sha}")
    if content is None:
        return None
    if not isinstance(content, dict):
        return COULD_NOT_READ
    try:
        return base64.b64decode(content.get("content") or "").decode()
    except (ValueError, TypeError):
        return COULD_NOT_READ


def version_mismatch(repo: str, sha: str, want: str) -> str:
    """Why a version file at `sha` disagrees with `want`, or "". UNREAD when a version file could not be read (never
    "matches")."""
    pkg = _file(repo, "package.json", sha)
    if pkg is COULD_NOT_READ:
        return UNREAD
    if pkg is not None:
        try:
            got = json.loads(pkg).get("version")
        except json.JSONDecodeError:
            return "package.json is not valid JSON"
        if got != want:
            return f"package.json is at {got}, not {want}: the repo's own release PR bumps it, the fleet does not"
    py = _file(repo, "pyproject.toml", sha)
    if py is COULD_NOT_READ:
        return UNREAD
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
            exists = False if (repo.lower(), tag) in _cut else _exists(repo, tag)
            if exists is COULD_NOT_READ:
                return _unread(repo, tag, "whether the tag exists")
            if (repo.lower(), tag) in _cut or exists:
                return KEEP, ""
            branch = integration_branch(repo)
            if branch is COULD_NOT_READ:
                return _unread(repo, tag, "the integration branch")
            if branch is None:
                return KEEP, ""
            held = _self_tag_hold(repo, tag, branch)
            if held:
                return held
            why, sha = _refusal(repo, tag, branch)
            if why == UNREAD:
                return _unread(repo, tag, f"the head of {branch}, its CI, its tags or its version files")
            if why == "running":
                log(f"release_cut: {repo} {tag}: CI on {branch} is still running, cutting on a later check")
                return KEEP, ""
            if why:
                return REFUSED, f"the fleet will not cut {tag} in {repo}: {why}"
            held = _self_tag_hold(repo, tag, branch, sha)  # again, at the commit to be tagged: the branch may have moved
            if held:
                return held
            releases = _uses_releases(repo)
            if releases is COULD_NOT_READ:
                return _unread(repo, tag, "whether the repo publishes GitHub Releases")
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


def _unread(repo: str, tag: str, what: str) -> tuple[str, str]:
    """ensure()'s KEEP for a guard read that failed: the wait stays, the next check reads again."""
    log(f"release_cut: {repo} {tag}: {what} could not be read: not cutting it now, reading again on a later check")
    return KEEP, ""


def _self_tag_hold(repo: str, tag: str, branch: str, ref: str = "") -> tuple[str, str] | None:
    """ensure()'s KEEP when the repo tags itself on a push to `branch` (auto_tags() at `ref`) or that could not be
    read; None when the fleet may go on."""
    tags_itself = auto_tags(repo, branch, ref)
    if tags_itself is COULD_NOT_READ:
        return _unread(repo, tag, f"the workflows on {branch}")
    if tags_itself:
        log(f"release_cut: {repo} tags itself on a push to {branch}: waiting for {tag}, not cutting it")
        return KEEP, ""
    return None


def _refusal(repo: str, tag: str, branch: str) -> tuple[str, str]:
    """(why `tag` must not be cut at `branch`'s head, "") -- "running" while its CI runs, UNREAD when a read failed --
    or ("", the head sha that was checked): the only commit the caller may tag."""
    want = _version(tag)
    if want is None:
        return f"{tag} is not a vX.Y.Z tag", ""
    if dd._forbidden(tag) or dd._forbidden(branch):
        return f"{tag} on {branch} names staging or production", ""
    newest = _newest(repo)
    if newest is COULD_NOT_READ:
        return UNREAD, ""
    if newest is not None and want <= newest:
        return f"{tag} is not newer than the latest tag v{'.'.join(map(str, newest))}", ""
    head = _get(repo, f"repos/{repo}/branches/{branch}")
    sha = ((head or {}).get("commit") or {}).get("sha") if isinstance(head, dict) else None
    if not sha:
        return UNREAD, ""
    ci = ci_state(repo, sha)
    why = version_mismatch(repo, sha, tag[1:]) if ci == "green" else ci
    return why, "" if why else sha
