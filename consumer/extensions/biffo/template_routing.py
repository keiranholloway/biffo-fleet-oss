"""Routes template-owned hunks of an implementation upstream instead of committing them.

A dependency fix can touch `_skeletons/`, which
core-manifest.json lists under `templateOwned`. The instance's own hook correctly refuses
edits there, and the implementer had no route for it, so the issue was parked. The fix
belongs in example-owner/biffo-template and reaches instances via `biffo core upgrade`.

Deterministic (never the agent): before committing, the diff is checked against the
instance's core-manifest.json (longest matching prefix wins; a tie goes to userOwned; a path
matching neither is treated as user-owned, i.e. committed as usual). Template-owned hunks are
filed (or found) as a biffo-template issue via the CROSS_REPO filing mechanism, removed from
the working tree, and the instance issue waits on `example-owner/biffo-template#N` (a recorded wait).
"""
from __future__ import annotations
from consumer.branding import PRODUCT_NAME

import base64
import fnmatch
import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from consumer import config, intake, just_filed, pool, reads
from consumer.credentials import env_for
from consumer.cross_repo import file_cross_repo_issue
from consumer.owner_comments import trusted_issues
from consumer.plan_preamble import without_shared_preamble
from consumer.reads import COULD_NOT_READ

TEMPLATE_REPO = config.get().template_repo  # [repos] template
MANIFEST_NAME = "core-manifest.json"
DIVERGENCE_NAME = "biffo.divergence.json"
TEMPLATE_BRANCH = config.get().base_branch  # [branches] base
USER_OWNED_HINT = "services/api/tests/instance/"
MAX_PATCH_CHARS = 50000
OWNER_TEMPLATE = "template"
OWNER_USER = "user"


def _run(args: list[str], cwd: Path | None = None, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True)


def load_manifest(workdir: Path, name: str = MANIFEST_NAME) -> dict | None:
    path = Path(workdir) / name
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _prefixes(manifest: dict, key: str) -> list[str]:
    out = []
    for entry in manifest.get(key) or []:
        if isinstance(entry, str) and entry.strip():
            out.append(entry.strip().lstrip("./") if entry.startswith("./") else entry.strip())
    return out


def _matches(path: str, entry: str) -> bool:
    """A prefix match, or an fnmatch for an entry containing `*` (e.g. `.github/workflows/*.instance.yml`)."""
    if "*" in entry:
        return fnmatch.fnmatchcase(path, entry)
    return path.startswith(entry)


def classify_path(path: str, manifest: dict) -> str:
    """Longest matching prefix wins; on a tie userOwned wins; no match -> user-owned."""
    best_len, owner = -1, OWNER_USER
    for key, who in (("templateOwned", OWNER_TEMPLATE), ("userOwned", OWNER_USER)):
        for prefix in _prefixes(manifest, key):
            if _matches(path, prefix) and (len(prefix) > best_len or (len(prefix) == best_len and who == OWNER_USER)):
                best_len, owner = len(prefix), who
    return owner


def warn_only_prefixes(workdir: Path) -> list[str]:
    div = load_manifest(workdir, DIVERGENCE_NAME) or {}
    out = []
    for e in div.get("warnOnly") or []:
        # The instance guard reads objects `{"prefix", "reason", "upstream"}`; plain strings are still accepted.
        value = e.get("prefix") if isinstance(e, dict) else e
        if isinstance(value, str) and value.strip():
            out.append(value.strip())
    return out


def _is_warn_only(path: str, prefixes: list[str]) -> bool:
    return any(path.startswith(p) for p in prefixes)


def split_paths(paths: list[str], manifest: dict) -> tuple[list[str], list[str]]:
    """Returns (template_owned, user_owned)."""
    template, user = [], []
    for p in paths:
        (template if classify_path(p, manifest) == OWNER_TEMPLATE else user).append(p)
    return template, user


def format_template_issue_body(source_repo: str, source_issue_number: int, paths: list[str], patch: str,
                               pr: bool = False, context: str = "", unchecked: bool = False) -> str:
    """`unchecked`: the change could not be checked against the template's tree (the fetch failed), and the filed
    text says so."""
    patch = patch if len(patch) <= MAX_PATCH_CHARS else patch[:MAX_PATCH_CHARS] + "\n... (patch truncated)\n"
    files = "\n".join(f"- `{p}`" for p in paths)
    extra = ""
    if context.strip():
        extra = f"\n\nWhy it was needed (the failing check's output / the refusal):\n\n```\n{context.strip()[:MAX_PATCH_CHARS]}\n```"
    if unchecked:
        extra += (f"\n\nNote: this change could not be checked against {TEMPLATE_REPO}'s current `{TEMPLATE_BRANCH}` "
                  "tree (it could not be fetched), so it may not apply cleanly or may name a file the template does "
                  "not ship.")
    return (
        f"{marker(source_repo, source_issue_number, pr)}\n"
        f"The live instance {source_repo}#{source_issue_number} needs a change to template-owned "
        f"paths (core-manifest.json `templateOwned`), which an instance must never edit. Please make "
        f"this change here so it reaches instances via `biffo core upgrade`.\n\n"
        f"Files:\n{files}\n\nRequested change (as a diff against the instance's current content):\n\n"
        f"```diff\n{patch}\n```{extra}"
    )


def marker(source_repo: str, source_issue_number: int, pr: bool = False) -> str:
    # A PR's marker differs so bounce() (which releases an *issue* to ready) never matches it.
    name = "fleet-template-routing-pr" if pr else "fleet-template-routing"
    return f"<!-- {name}: {source_repo}#{source_issue_number} -->"


def _list_template_issues(reader: str, item: str, search: str, fields: str):
    """The biffo-template issues (open or closed) matching `search`, read with reads.read()'s tries; COULD_NOT_READ
    when they could not be (gh failing, no token, output that is not a list)."""
    def run():
        try:
            env = env_for(TEMPLATE_REPO)
        except RuntimeError:  # no token for the owner
            return None
        return _run(["gh", "issue", "list", "--repo", TEMPLATE_REPO, "--state", "all", "--limit", "100", "--search",
                     search, "--json", fields], env=env)

    def answer(result: subprocess.CompletedProcess):
        if result.returncode != 0:
            return COULD_NOT_READ
        try:
            listed = json.loads(result.stdout or "[]")
        except ValueError:
            return COULD_NOT_READ
        return listed if isinstance(listed, list) else COULD_NOT_READ

    return reads.read(f"template_routing.{reader}", item, run, answer, lambda: "no credentials for the owner")


def find_existing_issue(source_repo: str, source_issue_number: int, pr: bool = False):
    """The biffo-template issue routed from the source, None when there is none; COULD_NOT_READ when the lookup could
    not be read: never "none", which files a duplicate of one that exists. Callers file nothing on it."""
    items = _list_template_issues("find_existing_issue", f"{source_repo}#{source_issue_number}",
                                  f'"{source_repo}#{source_issue_number}" in:body', "number,body,state,author,labels")
    if items is COULD_NOT_READ:
        return COULD_NOT_READ
    mark = marker(source_repo, source_issue_number, pr)
    # Prefer an open issue; otherwise reuse the newest matching closed one (the change already shipped
    # or is being adopted) rather than filing a duplicate every sweep.
    matches = [i for i in trusted_issues(items) if mark in (i.get("body") or "")
               and (str(i.get("state", "")).upper() != "OPEN"
                    or intake.may_reuse(TEMPLATE_REPO, int(i["number"]), i.get("labels") or []) is True)]
    open_ones = [i for i in matches if str(i.get("state", "")).upper() == "OPEN"]
    pool = open_ones or matches
    return max(int(i["number"]) for i in pool) if pool else None


TEMPLATE_FILING = "template-filing"  # held across every lookup-then-create of a routed biffo-template issue


def _paths_key(paths: list[str]) -> str:
    return "template-paths:" + "\n".join(sorted(paths))


def _record_filed(number: int, source_key: str, paths: list[str]) -> None:
    just_filed.record(source_key, number)
    just_filed.record(_paths_key(paths), number)


def _filed_unlisted(key: str):
    """The open biffo-template issue filed for `key` that the search does not show yet: number, None, COULD_NOT_READ."""
    issue = just_filed.still_open(TEMPLATE_REPO, key)
    if issue is None or issue is COULD_NOT_READ:
        return issue
    allowed = intake.may_reuse(TEMPLATE_REPO, issue["number"], issue.get("labels") or [])
    return issue["number"] if allowed is True else None


REUSE_CLOSED_DAYS = 7


def find_issue_naming_paths(paths: list[str]):
    """An existing biffo-template issue, filed by the fleet or an owner, that names every one of `paths`: an open
    one, else the newest closed in the last REUSE_CLOSED_DAYS days whose fix is in a published core release. None
    when there is none; COULD_NOT_READ when the lookup could not be read (never "none": the caller would file a
    duplicate of the change already asked for)."""
    from datetime import datetime, timedelta, timezone

    if not paths:
        return None
    items = _list_template_issues("find_issue_naming_paths", paths[0], f'"{paths[0]}" in:body',
                                  "number,body,state,closedAt,author,labels")
    if items is COULD_NOT_READ:
        return COULD_NOT_READ
    named = [i for i in trusted_issues(items, owners=True)
             if all(p in without_shared_preamble(i.get("body") or "") for p in paths)]
    open_ones = [int(i["number"]) for i in named if str(i.get("state", "")).upper() == "OPEN"
                 and intake.may_reuse(TEMPLATE_REPO, int(i["number"]), i.get("labels") or []) is True]
    if open_ones:
        return max(open_ones)
    cutoff = datetime.now(timezone.utc) - timedelta(days=REUSE_CLOSED_DAYS)
    recent = []
    for i in named:
        try:
            closed_at = datetime.fromisoformat(str(i.get("closedAt") or "").replace("Z", "+00:00"))
        except ValueError:
            continue
        if closed_at >= cutoff:
            recent.append((closed_at, int(i["number"])))
    from consumer import waiting
    from consumer.extensions.biffo import core_wait

    for _, number in sorted(recent, reverse=True):
        info = waiting.read_target((TEMPLATE_REPO, number))
        shas = core_wait._template_commits((TEMPLATE_REPO, number), info) if isinstance(info, dict) else None
        if shas and all(core_wait._first_release_containing(TEMPLATE_REPO, sha) for sha in shas):
            return number
    return None


def _owner_choice(target: tuple[str, int]):
    """(option, decision) when the owner's choice is recorded on the template issue, None when none is; COULD_NOT_READ
    when the record could not be read (never "no choice": the closed issue would be waited on or escalated over a
    decision that may be recorded). Never raises."""
    try:
        from consumer import waiting
        from consumer.transition import Item

        _, rec = waiting.find_record(Item(target[0], target[1], "issue"))
        if rec is COULD_NOT_READ:
            return COULD_NOT_READ
        choice = (waiting.as_unknown(rec) or {}).get("choice")
        if isinstance(choice, dict) and choice.get("option"):
            return str(choice["option"]), str(choice.get("decision") or "")
    except Exception:  # noqa: BLE001
        return COULD_NOT_READ
    return None


def _dispatch_decided(item, repo: str, number: int) -> None:
    """Hands the recorded choice to the implementer: an issue goes to `ready` (dispatched); a PR is re-prosecuted
    (a held lease records a re-check that runs when the current run finishes). owner_input() carries the choice."""
    try:
        if item.kind == "pr":
            from consumer.poll import dispatch_pr, fetch_pr

            pr = fetch_pr(repo, number)
            if pr and pr.get("state", "OPEN") == "OPEN":
                dispatch_pr(repo, number, pr["headRefOid"], pr.get("headRefName"), pr["title"], pr.get("body"),
                            pr.get("baseRefName"), context="owner decision", force_prosecute=True)
        else:
            from consumer import transition as _transition

            _transition.transition(item, "ready")
    except Exception as e:  # noqa: BLE001 -- the choice is already recorded
        print(f"template_routing: could not dispatch {repo}#{number} after the owner decision: {e!r}", flush=True)


def link_dependency(source_repo: str, source_issue_number: int, template_issue: int, kind: str = "issue",
                    step: str = "") -> bool:
    """Records a wait of the instance issue on the upstream template issue, plus (once that change has landed)
    on the repo's open core-staleness issue, whose upgrade delivers it."""
    from consumer import waiting
    from consumer.extensions.biffo import core_upgrade
    from consumer.transition import Item

    env, item, targets = env_for(source_repo), Item(source_repo, source_issue_number, kind), [f"{TEMPLATE_REPO}#{template_issue}"]
    if waiting.is_met((TEMPLATE_REPO, template_issue)):
        decided = _owner_choice((TEMPLATE_REPO, template_issue))
        if decided is COULD_NOT_READ:  # not "no choice": nothing is waited on, escalated or released over it
            pool.defer(f"{source_repo}#{source_issue_number}: the owner's choice on {TEMPLATE_REPO}#{template_issue} "
                       "could not be read", pool.RecordUnread)
        if decided is not None:
            # Closed after an owner decision, not a merged change: the decision is the instance item's scope.
            # Carry it out in the instance; never wait on or re-route to the template.
            option, decision = decided
            if not waiting.clear_waits(item):  # carried out beside the old wait, the item would still wait on it
                pool.defer(f"{source_repo}#{source_issue_number}: its template wait could not be cleared",
                           pool.RecordUnread)
            waiting.record_choice(item, option, decision)
            _run(["gh", "issue", "comment", str(source_issue_number), "--repo", source_repo, "--body",
                  f"{TEMPLATE_REPO}#{template_issue} was closed after an owner decision, not a template change: "
                  f"**{option}**. Carry that decision out in this repo as this item's scope (for example by "
                  "moving the file to an instance-owned path). Make no template change and do not wait on or "
                  f"re-route to the template.\n\n{decision}\n\n(via {PRODUCT_NAME})"], env=env)
            _dispatch_decided(item, source_repo, source_issue_number)
            return True
        stale = core_upgrade.open_staleness_issue(source_repo)
        if stale is COULD_NOT_READ:  # not "none": the item would go to needs-human over a current instance it may not be
            pool.defer(f"{source_repo}#{source_issue_number}: its open core-staleness issues could not be read",
                       pool.RecordUnread)
        if stale is None:
            # Current instance: the closed change did not deliver; waiting would re-route every sweep.
            # bounce() relies on this branch. The fleet's routing failed: needs-human.
            from consumer.escalate import fail

            return fail(item, "implementer", "TEMPLATE_ROUTED",
                        "the closed template change did not deliver to this current instance",
                        f"Part of this fix touches template-owned paths. {TEMPLATE_REPO}#{template_issue} is already "
                        "closed and this repo is current with the template, so the change did not deliver and is "
                        "not re-routed.")
        targets.append(f"#{stale}")
    if not waiting.wait_or_keep(item, targets, "Waiting on an upstream template change"):
        return False
    _run(["gh", "issue", "comment", str(source_issue_number), "--repo", source_repo, "--body",
          f"Part of this fix touches template-owned paths, which an instance must not edit. Routed upstream as "
          f"{TEMPLATE_REPO}#{template_issue}; the fleet records a wait on {', '.join(targets)}. The remainder "
          "waits for the change to reach this repo through a core upgrade."
          + (f" The {step} runs again when it does." if step else "") + f"\n\n(via {PRODUCT_NAME})"], env=env)
    return True


@dataclass
class RoutingResult:
    routed: bool = False  # template-owned hunks were found and handled
    template_issue: int | None = None
    template_paths: list[str] = field(default_factory=list)
    user_paths: list[str] = field(default_factory=list)
    error: str = ""  # non-empty: routing was needed but failed; do not commit
    step_failed: bool = False  # `error` is a git or filing step of the fleet's own, not a problem with the change
    target_repo: str = TEMPLATE_REPO  # where the template-owned hunks were filed


def _changed_paths(workdir: Path, env: dict | None) -> list[str] | None:
    if _run(["git", "add", "-A"], cwd=workdir, env=env).returncode != 0:
        return None
    r = _run(["git", "diff", "--cached", "--no-renames", "--name-only", "-z", "HEAD"], cwd=workdir, env=env)
    if r.returncode != 0:
        return None
    return [p for p in r.stdout.split("\0") if p]


def _revert_paths(workdir: Path, paths: list[str], env: dict | None) -> None:
    for p in paths:
        in_head = _run(["git", "cat-file", "-e", f"HEAD:{p}"], cwd=workdir, env=env).returncode == 0
        if in_head:
            _run(["git", "restore", "--source=HEAD", "--staged", "--worktree", "--", p], cwd=workdir, env=env)
        else:
            _run(["git", "rm", "-f", "-q", "--cached", "--", p], cwd=workdir, env=env)
            target = Path(workdir) / p
            if target.is_file() or target.is_symlink():
                target.unlink()


def _fetch_template_head(workdir: Path, env: dict | None) -> bool:
    """Fetches biffo-template `dev` (depth 1) into FETCH_HEAD, as the CLI's fetchTemplateShippedPaths does."""
    try:
        token = (env or {}).get("GH_TOKEN", "")
        url = f"https://github.com/{TEMPLATE_REPO}.git"
        git_env = dict(env or os.environ)
        args = ["git"]
        if token:
            args += ["-c", f"http.extraheader=Authorization: Basic "
                     + base64.b64encode(f"x-access-token:{token}".encode()).decode()]
        args += ["fetch", "--depth", "1", url, TEMPLATE_BRANCH]
        return _run(args, cwd=workdir, env=git_env).returncode == 0
    except (OSError, ValueError):
        return False


def _template_problems(workdir: Path, template_paths: list[str], env: dict | None) -> list[str] | None:
    """None when the template could not be fetched or read (the change is then unchecked: the caller routes it and
    says so in the filed text); else one message per problem."""
    if not _fetch_template_head(workdir, env):
        return None
    problems: list[str] = []
    shipped = []
    for p in template_paths:
        if _run(["git", "cat-file", "-e", f"FETCH_HEAD:{p}"], cwd=workdir, env=env).returncode == 0:
            shipped.append(p)
        else:
            problems.append(
                f"`{p}` is under a template-owned prefix but {TEMPLATE_REPO} does not ship it, so it cannot be "
                f"routed upstream; put a new file under a `userOwned` prefix (e.g. `{USER_OWNED_HINT}`)")
    if shipped:
        patch = _run(["git", "diff", "--cached", "--no-renames", "HEAD", "--", *shipped], cwd=workdir, env=env).stdout
        fd, index = tempfile.mkstemp(prefix="template-index-")
        os.close(fd)
        os.unlink(index)
        try:
            idx_env = dict(env or os.environ)
            idx_env["GIT_INDEX_FILE"] = index
            if _run(["git", "read-tree", "FETCH_HEAD"], cwd=workdir, env=idx_env).returncode != 0:
                return problems or None
            r = subprocess.run(["git", "apply", "--cached", "--check", "-"], cwd=workdir, env=idx_env,
                               input=patch, capture_output=True, text=True)
            if r.returncode != 0:
                detail = (r.stderr or "").strip().replace("\n", "; ")[:500]
                problems.append(
                    f"the change to {', '.join(f'`{p}`' for p in shipped)} does not apply to the {TEMPLATE_REPO} "
                    f"`{TEMPLATE_BRANCH}` tree ({detail}); edit against the template's current content")
        finally:
            if os.path.exists(index):
                os.unlink(index)
    return problems


def _entry(workdir: Path, env: dict | None, *args: str) -> str | None:
    """`<mode> <blob>` of one path from `git ls-tree`/`git ls-files -s`, "" when it is absent there; None when git
    fails or answers something else."""
    r = _run(["git", *args], cwd=workdir, env=env)
    if r.returncode != 0:
        return None
    fields = r.stdout.split("\t", 1)[0].split()
    if len(fields) != 3:  # ls-tree: mode type blob; ls-files -s: mode blob stage
        return None if fields else ""
    return f"{fields[0]} {fields[2] if args[0] == 'ls-tree' else fields[1]}"


def _already_in_template(workdir: Path, template_paths: list[str], env: dict | None) -> list[str]:
    """The changed paths whose new content (or removal) is exactly what the fetched template tree (FETCH_HEAD) has:
    there is nothing to ask the template for, a core upgrade delivers them."""
    same = []
    for p in template_paths:
        ours = _entry(workdir, env, "ls-files", "-s", "--", f":(literal){p}")
        theirs = _entry(workdir, env, "ls-tree", "FETCH_HEAD", "--", f":(literal){p}")
        if ours is not None and ours == theirs:
            same.append(p)
    return same


UPGRADE_WAIT_REASON = "Waiting on the core upgrade that delivers its template-owned changes"


def _wait_for_core_upgrade(workdir: Path, source_repo: str, number: int, result: RoutingResult, revert: list[str],
                           env: dict | None) -> RoutingResult:
    """The change is (part of) a core upgrade. The instance's ownership guard accepts one only from
    `biffo core upgrade`, which the fleet runs for the repo's core-staleness issue: the item waits on that issue
    (or the upgrade PR already open), filed if there is none, and runs again once it closes. When this repo already
    has the newest release no upgrade can deliver the change, so that is an error, never another wait."""
    from consumer import waiting
    from consumer.extensions.biffo import core_upgrade, core_wait
    from consumer.transition import Item

    ref = f"{source_repo}#{number}"
    try:
        head = _run(["git", "show", f"HEAD:{core_wait.BIFFO_CORE_FILE}"], cwd=workdir, env=env)
        current = str(json.loads(head.stdout)["version"]).strip().lstrip("v")
        current_key = core_upgrade._version_key(current)
    except (ValueError, KeyError, TypeError):
        result.error = f"could not read this repo's core version ({core_wait.BIFFO_CORE_FILE})"
        result.step_failed = True
        return result
    latest = core_upgrade.latest_core_release()
    if latest is None:  # not "up to date"
        pool.defer(f"{ref}: the newest core release could not be read", pool.RecordUnread)
    if current_key >= core_upgrade._version_key(latest):
        result.error = (f"{', '.join(f'`{p}`' for p in result.template_paths)} match {TEMPLATE_REPO} `{TEMPLATE_BRANCH}`, "
                        f"but this repo already has the newest core release ({latest}), so no core upgrade delivers "
                        "them: either no release contains them yet, or this repo's copy diverged from its release")
        return result
    target = core_wait._core_upgrade_target(source_repo)
    if target is None:
        stale = core_wait._file_staleness_issue(source_repo)
        target = stale if stale is COULD_NOT_READ or stale is None else (source_repo, stale)
    if target is COULD_NOT_READ:
        pool.defer(f"{ref}: its repo's open core upgrades could not be read", pool.RecordUnread)
    if target is None:
        result.error = f"the core-staleness issue of {source_repo} could not be filed"
        result.step_failed = True
        return result
    if not waiting.wait_or_keep(Item(source_repo, number), [target], UPGRADE_WAIT_REASON):
        result.error = f"the wait on the core upgrade {target[0]}#{target[1]} cannot be recorded"
        result.step_failed = True
        return result
    _run(["gh", "issue", "comment", str(number), "--repo", source_repo, "--body",
          f"This needs a core upgrade ({current} to {latest}), which is delivered by #{target[1]}: the fleet runs "
          f"`biffo core upgrade` there. This issue waits on it and runs again when it closes.\n\n(via {PRODUCT_NAME})"],
         env=env)
    _revert_paths(workdir, revert, env)
    result.routed = True
    result.target_repo, result.template_issue = target
    return result


def _is_core_upgrade(workdir: Path, paths: list[str], env: dict | None) -> bool:
    """Whether the diff moves the repo to another core version: the implementer ran the upgrade itself."""
    from consumer.extensions.biffo.core_wait import BIFFO_CORE_FILE

    if BIFFO_CORE_FILE not in paths:
        return False
    versions = []
    for rev in ("HEAD", ""):
        shown = _run(["git", "show", f"{rev}:{BIFFO_CORE_FILE}"], cwd=workdir, env=env)
        try:
            versions.append(json.loads(shown.stdout)["version"])
        except (ValueError, KeyError, TypeError):
            return False
    return versions[0] != versions[1]


def route_template_owned(workdir: Path, source_repo: str, source_issue_number: int, issue_title: str) -> RoutingResult:
    """No-op (routed=False) when the repo has no core-manifest.json or the diff has no
    template-owned path. Otherwise files/finds the upstream issue, links it, and removes
    the template-owned hunks from the working tree so only user-owned changes get committed.

    A change the template already has is not filed there: it reaches the repo by a core upgrade, which the issue
    waits on (_wait_for_core_upgrade()).
    """
    result = RoutingResult()
    if source_repo == TEMPLATE_REPO:
        return result
    from consumer.extensions.biffo import core_upgrade

    if core_upgrade.is_staleness_issue(source_repo, issue_title):
        # A core upgrade's template-owned hunks ARE the template's content; routing them upstream is circular.
        return result
    manifest = load_manifest(workdir)
    if manifest is None:
        return result
    env = env_for(source_repo)
    paths = _changed_paths(workdir, env)
    if paths is None:
        result.error = "could not list changed paths to check template ownership"
        result.step_failed = True
        return result
    template_paths, user_paths = split_paths(paths, manifest)
    warn = warn_only_prefixes(workdir)
    if warn:
        # The instance's own guard allows these (longest prefix, startswith), so they are committed here.
        moved = [p for p in template_paths if _is_warn_only(p, warn)]
        template_paths = [p for p in template_paths if p not in moved]
        user_paths = user_paths + moved
    result.user_paths = user_paths
    if not template_paths:
        return result
    if _is_core_upgrade(workdir, paths, env):
        # The whole diff is dropped: anything of the item's own is built on the upgraded tree when it runs again.
        result.template_paths, result.user_paths = template_paths, []
        return _wait_for_core_upgrade(workdir, source_repo, source_issue_number, result, paths, env)
    problems = _template_problems(workdir, template_paths, env)
    if problems is not None:
        have = _already_in_template(workdir, template_paths, env)
        if have and len(have) == len(template_paths):
            result.template_paths = template_paths
            return _wait_for_core_upgrade(workdir, source_repo, source_issue_number, result, template_paths, env)
        if have:
            # The release that carries the rest carries these too.
            _revert_paths(workdir, have, env)
            template_paths = [p for p in template_paths if p not in have]
            problems = _template_problems(workdir, template_paths, env)
    unchecked = problems is None  # not "no problems": the filed text says it could not be checked
    if problems:
        result.error = "; ".join(problems)
        return result

    patch = _run(["git", "diff", "--cached", "--no-renames", "HEAD", "--", *template_paths], cwd=workdir, env=env).stdout
    key = f"template-source:{marker(source_repo, source_issue_number)}"
    with just_filed.hold(TEMPLATE_FILING):
        number = find_existing_issue(source_repo, source_issue_number)
        if number is None:
            number = _filed_unlisted(key)
        if number is COULD_NOT_READ:  # not "none": nothing is filed, a duplicate may be (left for redelivery)
            pool.defer(f"{source_repo}#{source_issue_number}: the template issues it routed to could not be read",
                       pool.RecordUnread)
        if number is None:
            number = file_cross_repo_issue(
                source_repo, source_issue_number, TEMPLATE_REPO,
                f"{issue_title} (template-owned change needed by {source_repo}#{source_issue_number})",
                format_template_issue_body(source_repo, source_issue_number, template_paths, patch,
                                           unchecked=unchecked),
            )
            if number is not None:
                _record_filed(number, key, template_paths)
    if number is None:
        result.error = f"template-owned paths changed ({', '.join(template_paths)}) but filing in {TEMPLATE_REPO} failed"
        result.step_failed = True
        return result
    link_dependency(source_repo, source_issue_number, number)
    _revert_paths(workdir, template_paths, env)
    result.routed = True
    result.template_issue = number
    result.template_paths = template_paths
    return result


REFUSAL_WORD = "template-owned"


def route_refused_pr(workdir: Path, source_repo: str, pr_number: int, pr_title: str, step: str, refusal: str,
                     head_ref: str, context: str = "") -> str | None:
    """A builder's or rebaser's commit/push was refused. When the refusal is the template-ownership guard's and
    the change has template-owned paths (core-manifest.json, minus the divergence file's warn-only prefixes), file
    them in biffo-template (or link the existing issue) with the patch and `context` (the failing check's log), and
    make the PR wait on that issue; `step` ("builder"/"rebaser") runs again when the PR is re-dispatched.

    Returns a one-line outcome when routed, None when this is not a template-ownership refusal (the caller escalates as
    before) or when routing itself failed (filing or recording the wait failed: the caller escalates to needs-human).
    A read it rests on that failed (the template's issues, the owner's choice, the staleness issues) defers the step
    (pool.RecordUnread), neither routed nor escalated. Never raises, except pool.AgentDeferred."""
    try:
        if source_repo == TEMPLATE_REPO or REFUSAL_WORD not in (refusal or "").lower():
            return None
        manifest = load_manifest(workdir)
        if manifest is None:
            return None
        env = env_for(source_repo)
        if _run(["git", "add", "-A"], cwd=workdir, env=env).returncode != 0:
            return None
        base = f"origin/{head_ref}"
        r = _run(["git", "diff", "--cached", "--no-renames", "--name-only", "-z", base], cwd=workdir, env=env)
        if r.returncode != 0:
            return None
        paths = [p for p in r.stdout.split("\0") if p]
        template_paths, _user = split_paths(paths, manifest)
        warn = warn_only_prefixes(workdir)
        template_paths = [p for p in template_paths if not _is_warn_only(p, warn)]
        if not template_paths:
            return None
        named = [p for p in template_paths if p in refusal]
        template_paths = named or template_paths
        patch = _run(["git", "diff", "--cached", "--no-renames", base, "--", *template_paths],
                     cwd=workdir, env=env).stdout
        key = f"template-source:{marker(source_repo, pr_number, True)}"
        with just_filed.hold(TEMPLATE_FILING):
            number = find_existing_issue(source_repo, pr_number, pr=True)
            if number is None:
                number = _filed_unlisted(key)
            if number is None:
                number = find_issue_naming_paths(template_paths)  # the same change is already asked for: link it
            if number is None:
                number = _filed_unlisted(_paths_key(template_paths))
            if number is COULD_NOT_READ:  # not "none": nothing is filed, and the caller does not escalate over it
                pool.defer(f"{source_repo}#{pr_number}: the template issues it routed to could not be read",
                           pool.RecordUnread)
            if number is None:
                number = file_cross_repo_issue(
                    source_repo, pr_number, TEMPLATE_REPO,
                    f"{pr_title} (template-owned change needed by {source_repo}#{pr_number})",
                    format_template_issue_body(source_repo, pr_number, template_paths, patch, pr=True,
                                               context=f"{refusal.strip()}\n\n{context.strip()}"),
                )
                if number is not None:
                    _record_filed(number, key, template_paths)
        if number is None:
            return None
        from consumer.extensions.biffo import core_upgrade

        if core_upgrade.is_upgrade_branch(head_ref):
            # A stuck upgrade is superseded, never repaired: the staleness issue waits for a core release containing
            # the fix, and the PR waits on nothing (a wait on the staleness issue would close a wait cycle).
            stale = core_upgrade.wait_staleness_on_template_fix(source_repo, number)
            if stale is COULD_NOT_READ:
                pool.defer(f"{source_repo}#{pr_number}: its open core-staleness issues could not be read",
                           pool.RecordUnread)
            if stale is None:
                return None
            from consumer.escalate import fail
            from consumer.transition import Item

            fail(Item(source_repo, pr_number, "pr"), step, "TEMPLATE_ROUTED",
                 "a core upgrade fails on a template-owned change; a newer release supersedes it",
                 f"The upgrade's failure needs a change to {', '.join(template_paths)}, routed to "
                 f"{TEMPLATE_REPO}#{number}. Staleness issue {source_repo}#{stale} waits for a core release containing "
                 "it, then runs the upgrade again to the latest release, which supersedes this PR.")
            return (f"template-owned paths ({', '.join(template_paths)}) routed to {TEMPLATE_REPO}#{number}; "
                    f"staleness issue #{stale} waits for a core release containing the fix and supersedes this upgrade PR")
        if not link_dependency(source_repo, pr_number, number, kind="pr", step=step):
            return None
        return (f"template-owned paths ({', '.join(template_paths)}) routed to {TEMPLATE_REPO}#{number}; "
                f"the PR waits on it, then the {step} runs again")
    except pool.AgentDeferred:  # a read that failed: the step is redelivered, not escalated
        raise
    except Exception:  # noqa: BLE001 -- routing failing means the caller's own escalation
        return None


_MARKER_RE = re.compile(r"<!-- fleet-template-routing: ([\w.-]+/[\w.-]+)#(\d+) -->")


def routing_source(body: str) -> tuple[str, int] | None:
    """(source_repo, source_issue_number) from the `fleet-template-routing` marker in a template issue body."""
    m = _MARKER_RE.search(body or "")
    return (m.group(1), int(m.group(2))) if m else None


def bounce(template_issue: int, body: str, ask: str, reasoning: str) -> str:
    """Sends a routed template issue that triage cannot use back to the instance: the source's wait record is
    cleared and the source (if open, whatever its state) goes to `ready` BEFORE the template issue closes, so
    waiting.recheck never re-parks it. The triage ask goes to the source; the template issue is closed with the
    reasoning. A re-route finds the closed issue: with no open core-staleness issue link_dependency parks it, so no loop."""
    from consumer import waiting
    from consumer.issue_state import STATE_READY, current_issue_view
    from consumer.transition import Item, transition

    src = routing_source(body)
    if src is None:
        return "no routing marker"
    source_repo, source_number = src
    notes = []
    view = current_issue_view(source_repo, source_number)
    if view is None:  # not "closed, not released": the template issue is closed over a source it never saw
        pool.defer(f"{source_repo}#{source_number}: the source of the routed issue {TEMPLATE_REPO}#{template_issue} "
                   "could not be read", pool.RecordUnread)
    if not view[0]:
        item = Item(source_repo, source_number)
        waiting._clear(item)
        released = transition(item, STATE_READY)
        notes.append(f"{source_repo}#{source_number} {'released to ready' if released else 'release FAILED'}")
        _run(["gh", "issue", "comment", str(source_number), "--repo", source_repo, "--body",
              f"The upstream template issue {TEMPLATE_REPO}#{template_issue}, routed from this issue, could not be "
              f"implemented as filed, so it was sent back here. Triage asks:\n\n{ask}\n\n"
              "Change this issue's implementation so it applies within this repo (a new file belongs under a "
              f"`userOwned` prefix).\n\n(via {PRODUCT_NAME})"], env=env_for(source_repo))
    else:
        notes.append(f"{source_repo}#{source_number} closed, not released")
    reason = (f"Closed by the fleet: triage cannot use this routed issue, and the source "
              f"{source_repo}#{source_number} was sent back to the instance.\n\n{reasoning}\n\n(via {PRODUCT_NAME})")
    return "; ".join(notes + [_close_template_issue(template_issue, reason)])


def _close_template_issue(number: int, comment: str) -> str:
    """Comment, then close through transition() so the issue's state labels (e.g. needs-human) clear."""
    from consumer.transition import CLOSED, Item, transition

    _run(["gh", "issue", "comment", str(number), "--repo", TEMPLATE_REPO, "--body", comment],
         env=env_for(TEMPLATE_REPO))
    return "template issue closed" if transition(Item(TEMPLATE_REPO, number), CLOSED) else "closing template issue FAILED"
