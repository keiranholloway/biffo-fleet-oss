"""The biffo extension's wait logic: a change merged in the upstream template reaches an instance only through
a core release, so an instance's item waiting on one is not released until the instance's `biffo.core.json`
names a core that contains it. Wait-reason, staleness-issue and core-upgrade-target logic moved here from
consumer/waiting.py; it reaches the generic wait engine through `consumer.waiting` at call time.
"""
from __future__ import annotations

import json
import re

from consumer import config as _config
from consumer import intake, just_filed
from consumer.branding import PRODUCT_NAME
from consumer import waiting as w
from consumer.reads import COULD_NOT_READ

TEMPLATE_REPO_NAME = _config.get().template_repo_name  # [repos] template, without its owner
RELEASE_TAG_PREFIX = "core-v"
BIFFO_CORE_FILE = "biffo.core.json"  # the instance's record of its core version (core-manifest.json is path ownership)
UPSTREAM_WAIT_REASON = w.UPSTREAM_WAIT_REASON
NOT_FOUND = w.NOT_FOUND
Target = w.Target
STALENESS_BODY = ("The fleet opened this because an item in this repo waits on a biffo-template change that "
                  "a core release now contains but this repo's core does not. `biffo core upgrade` delivers it.")


def _version_key(tag: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", tag))


def _in_published_release(repo: str, sha: str) -> bool:
    """True when `sha` is contained in the newest published core-v* tag (release history is linear)."""
    refs = w._gh_json(repo, ["api", "--paginate", f"repos/{repo}/git/matching-refs/tags/{RELEASE_TAG_PREFIX}"])
    if not isinstance(refs, list):
        return False
    tags = [r.get("ref", "")[len("refs/tags/"):] for r in refs if r.get("ref", "").startswith("refs/tags/")]
    tags = [t for t in tags if re.search(r"\d", t)]
    if not tags:
        return False
    cmp = w._gh_json(repo, ["api", f"repos/{repo}/compare/{sha}...{max(tags, key=_version_key)}"])
    return isinstance(cmp, dict) and cmp.get("status") in ("ahead", "identical")


def _is_template(repo: str) -> bool:
    return repo.split("/", 1)[-1].lower() == TEMPLATE_REPO_NAME


def _core_version(repo: str):
    """The `version` field of the instance's biffo.core.json on its default branch. NOT_FOUND only on a real HTTP 404:
    the repo has no such file (it is not an instance). None when it cannot be read."""
    result = w._gh(repo, ["api", f"repos/{repo}/contents/{BIFFO_CORE_FILE}"])
    if result is None:
        return None
    if result.returncode != 0:
        return NOT_FOUND if w._HTTP_404_RE.search(result.stderr or "") else None
    try:
        import base64

        data = json.loads(result.stdout)
        doc = json.loads(base64.b64decode(data["content"]).decode())
        version = str(doc["version"]).strip().lstrip("v")
    except (ValueError, KeyError, TypeError):
        return None
    return version or None


def _open_post_merge(target: Target, info: dict) -> bool:
    """True for an open issue in the post-merge wait: its fix is merged and it stays open until that is released."""
    return (not info["is_pr"] and info["state"] != "closed" and w.STATE_WAITING in info["labels"]
            and (w.as_unknown(w.find_record(w.Item(*target))[1]) or {}).get("reason") == w.POST_MERGE_REASON)


def _template_commits(target: Target, info: dict) -> list[str] | None:
    """The merge commit(s) a closed template issue or PR delivered: [] when it delivered nothing (a PR closed
    unmerged, an issue closed with no merged PR); None when unreadable. For an open post-merge issue, its merged
    referencing-PR commits (None when there are none: the fix is not merged, so it is not met)."""
    repo, number = target
    if info["state"] != "closed" and not info["is_pr"]:
        merged = w._merged_referencing_pr_commits(repo, number)
        return None if merged is w.COULD_NOT_READ else merged or None  # unread: not met, never "delivered nothing"
    if info["is_pr"]:
        pr = w._gh_json(repo, ["api", f"repos/{repo}/pulls/{number}"])
        if not isinstance(pr, dict):
            return None
        return [str(pr["merge_commit_sha"])] if pr.get("merged_at") and pr.get("merge_commit_sha") else []
    shas = w._merged_referencing_pr_commits(repo, number)
    if shas is w.COULD_NOT_READ:
        return None
    if shas:
        return shas
    events = w._gh_json(repo, ["api", f"repos/{repo}/issues/{number}/events"])
    if not isinstance(events, list):
        return None
    closed = [e.get("commit_id") for e in events if isinstance(e, dict) and e.get("event") == "closed"
              and e.get("commit_id")]
    return [str(closed[-1])] if closed else []


def _tag_contains(repo: str, sha: str, tag: str) -> bool:
    cmp = w._gh_json(repo, ["api", f"repos/{repo}/compare/{sha}...{tag}"])
    return isinstance(cmp, dict) and cmp.get("status") in ("ahead", "identical")


def _first_release_containing(repo: str, sha: str) -> str | None:
    """The oldest published core-v* tag that contains `sha` (release history is linear), None when none does."""
    refs = w._gh_json(repo, ["api", "--paginate", f"repos/{repo}/git/matching-refs/tags/{RELEASE_TAG_PREFIX}"])
    if not isinstance(refs, list):
        return None
    tags = sorted({r.get("ref", "")[len("refs/tags/"):] for r in refs if r.get("ref", "").startswith("refs/tags/")
                   and re.search(r"\d", r.get("ref", ""))}, key=_version_key)
    if not tags or not _tag_contains(repo, sha, tags[-1]):
        return None
    lo, hi = 0, len(tags) - 1
    while lo < hi:
        mid = (lo + hi) // 2
        if _tag_contains(repo, sha, tags[mid]):
            hi = mid
        else:
            lo = mid + 1
    return tags[lo]


def core_wait_reason(waiter_repo: str, target: Target, info: dict | None = None) -> tuple[str, str] | None:
    """(reason, needed core tag or "") when `target`, a closed (or open post-merge) biffo-template issue or PR, has not reached the
    core of `waiter_repo`, an instance: the template merge commit is not an ancestor of the tag `core-v<version>`
    named by the instance's biffo.core.json. None when the change is in its core, when it delivered nothing, or
    when the waiter is not an instance. Fails closed: an unreadable core version or commit is not met."""
    if not waiter_repo or not _is_template(target[0]) or waiter_repo.lower() == target[0].lower():
        return None
    version = _core_version(waiter_repo)
    if version is NOT_FOUND:
        return None
    ref = f"{target[0]}#{target[1]}"
    if version is None:
        return f"could not read the core version of {waiter_repo} ({BIFFO_CORE_FILE}) to check that it contains {ref}", ""
    info = info or w.read_target(target)
    if not isinstance(info, dict):
        return f"could not read {ref}", ""
    shas = _template_commits(target, info)
    if shas is None:
        return f"could not read the merge commit of {ref}", ""
    tag = f"{RELEASE_TAG_PREFIX}{version}"
    missing = [s for s in shas if not _tag_contains(target[0], s, tag)]
    if not missing:
        return None
    needed = [_first_release_containing(target[0], s) for s in missing]
    if any(n is None for n in needed):
        return (f"{ref} is merged but no core release contains it yet ({waiter_repo} is on {tag})", "")
    newest = max(needed, key=_version_key)
    return f"{ref} needs core release {newest} ({waiter_repo} is on {tag})", newest


def post_merge_met(waiter: str | None, target: Target, info: dict, shas: list[str]) -> bool | None:
    """An open post-merge template issue: met once the instance has taken the release (an instance), else once a
    published release contains its merge. None for any other repo."""
    if target[0].split("/", 1)[-1] != TEMPLATE_REPO_NAME:
        return None
    if waiter and waiter.lower() != target[0].lower() and _core_version(waiter) is not NOT_FOUND:
        return core_wait_reason(waiter, target, info) is None
    return any(_in_published_release(target[0], sha) for sha in shas)


def _core_upgrade_target(repo: str):
    """The instance's open core-staleness issue, else its open core-upgrade PR: the upgrade that is open or queued.
    None when there is none. COULD_NOT_READ when the open PRs could not be read: never "none", which files a
    staleness issue beside an upgrade that may be open."""
    from consumer.extensions.biffo import core_upgrade

    stale = core_upgrade.open_staleness_issue(repo)
    if stale is COULD_NOT_READ:  # not "none": no staleness issue is filed beside one that may be open
        w.log(f"waiting: could not read the open staleness issues of {repo}: no core upgrade filed")
        return COULD_NOT_READ
    if stale is not None:
        return repo, stale
    from consumer.open_pr_dependency import list_open_prs

    listing = list_open_prs(repo)
    if listing is COULD_NOT_READ:
        w.log(f"waiting: could not read the open PRs of {repo}: no core upgrade filed")
        return COULD_NOT_READ
    pr = next((p["number"] for p in listing if core_upgrade.is_upgrade_branch(p.get("headRefName"))), None)
    if pr is not None and core_upgrade.supersede_stuck_upgrade(repo, {int(pr)}) is not None:
        stale = core_upgrade.open_staleness_issue(repo)  # superseded: the staleness issue (opened if need be) is the upgrade
        if stale is COULD_NOT_READ:
            w.log(f"waiting: could not read the open staleness issues of {repo}: no core upgrade filed")
            return COULD_NOT_READ
        return (repo, stale) if stale is not None else None
    return (repo, int(pr)) if pr is not None else None


def _file_staleness_issue(repo: str):
    """The repo's open core-staleness issue, filed when it has none: one per repo. The lookup and the create are one
    step under a per-repo lease, so callers that each saw none do not each file one. None when the create failed;
    COULD_NOT_READ when the lookup failed (nothing is filed)."""
    from consumer.extensions.biffo import core_upgrade

    key = core_upgrade.staleness_key(repo)
    with just_filed.hold(key):
        stale = core_upgrade.open_staleness_issue(repo)
        if stale is not None:  # one is open, or COULD_NOT_READ
            return stale
        number = _create_staleness_issue(repo)
        if number is not None:
            just_filed.record(key, number)
            w.log(f"waiting: {repo} opened core-staleness issue #{number}")
        return number


def _create_staleness_issue(repo: str) -> int | None:
    result = w._gh(repo, intake.create_args(repo, [
        "issue", "create", "--repo", repo, "--title",
        f"core staleness: {repo.split('/')[-1]} is behind biffo-template", "--body",
        f"{STALENESS_BODY}\n\n(via {PRODUCT_NAME})"]))
    if result is None or result.returncode != 0:
        return None
    m = re.search(r"/issues/(\d+)", result.stdout or "")
    return int(m.group(1)) if m else None


def _staleness_unmet(item, unmet: list[Target]) -> list[Target]:
    """`unmet` for a core-staleness issue: an open upgrade PR it waits on that is stuck and behind the newest release
    is superseded (closed; the issue is then released), and a closed template change a core release now contains is
    met, since the upgrade this issue runs delivers it. Other items' `unmet` is returned as is. Never raises."""
    if not unmet:
        return unmet
    try:
        from consumer.extensions.biffo import core_upgrade

        same = {n for r, n in unmet if r.lower() == item.repo.lower()}
        template = [t for t in unmet if _is_template(t[0]) and t[0].lower() != item.repo.lower()]
        if not same and not template:
            return unmet
        view = w._gh_json(item.repo, ["issue", "view", str(item.number), "--repo", item.repo, "--json", "title"])
        if not isinstance(view, dict) or not core_upgrade.is_staleness_issue(item.repo, view.get("title") or ""):
            return unmet
        if same:
            closed = core_upgrade.supersede_stuck_upgrade(item.repo, same)
            if closed is not None:
                unmet = [t for t in unmet if t != (item.repo, closed) and not (t[0].lower() == item.repo.lower() and t[1] == closed)]
        out = []
        for t in unmet:
            if t in template:
                info = w.read_target(t)
                found = core_wait_reason(item.repo, t, info) if isinstance(info, dict) and (
                    info["state"] == "closed" or _open_post_merge(t, info)) else ("", "")
                if found is not None and found[1]:
                    continue  # a published release contains it: the upgrade this issue runs delivers it
            out.append(t)
        return out
    except Exception as e:  # noqa: BLE001 -- a re-check must never fail over this
        w.log(f"waiting: {item.repo}#{item.number} staleness wait check failed: {e!r}")
        return unmet


def _core_wait(item, rec: dict, unmet: list[Target]) -> str:
    """For the closed biffo-template targets still unmet because the instance's core lacks them: records the reason
    (naming the core release it needs, or that none exists yet) on the item's record, and, when the needed release
    exists and the instance has no core upgrade open or queued, makes sure one is (a core-staleness issue, which
    the fleet runs), with the item waiting on it so its close re-checks the item. "" when no target waits on core.
    Never raises."""
    try:
        notes, needed = [], False
        for target in unmet:
            if not _is_template(target[0]) or item.repo.lower() == target[0].lower():
                continue
            info = w.read_target(target)
            if not isinstance(info, dict) or (info["state"] != "closed" and not _open_post_merge(target, info)):
                continue
            found = core_wait_reason(item.repo, target, info)
            if found is not None:
                notes.append(found[0])
                needed = needed or bool(found[1])
        note = "; ".join(notes)
        if note != (rec.get("core_wait") or ""):
            if note and not w.update_record(item, core_wait=note):
                w.log(f"waiting: {item.repo}#{item.number} could not record its core wait")
            elif not note:
                w.update_record(item, core_wait=None)
        if needed:
            current = _core_upgrade_target(item.repo)
            if current is COULD_NOT_READ:  # nothing is filed over an upgrade that may be open
                current = None
            elif current is None:
                number = _file_staleness_issue(item.repo)
                current = None if number is COULD_NOT_READ or number is None else (item.repo, number)
                if current is not None:
                    w.log(f"waiting: {item.repo}#{item.number} needs core-staleness issue #{number} for {note}")
            if current is not None and current != (item.repo, item.number) and current not in rec.get("targets", []):
                w.wait_on(item, [current], rec.get("reason", ""), keep_state=True)
        return note
    except Exception as e:  # noqa: BLE001 -- a re-check must never fail over this
        w.log(f"waiting: {item.repo}#{item.number} core wait check failed: {e!r}")
        return ""


def on_upstream_wait_met(item, rec: dict) -> str | None:
    """An upstream-template wait whose targets are met: when the repo has a core-staleness issue open, the item
    waits on that (its upgrade delivers the change); else None and the closer re-runs."""
    if rec.get("reason") != UPSTREAM_WAIT_REASON or not any(
            t[0].split("/", 1)[-1] == TEMPLATE_REPO_NAME for t in rec.get("targets", [])):
        return None
    from consumer.extensions.biffo import core_upgrade

    stale = core_upgrade.open_staleness_issue(item.repo)
    if stale is COULD_NOT_READ:  # not "none": the closer would re-run beside an upgrade the change rides on
        from consumer import retry

        retry.failed(item, "its repo's core-staleness issues could not be read")
        return "its core-staleness issues could not be read: left waiting, retried by the check pass"
    if stale is not None and stale != item.number and (item.repo, stale) not in rec["targets"]:
        return (f"waiting on core-staleness issue #{stale}"
                if w.wait_on(item, [f"{item.repo}#{stale}"], UPSTREAM_WAIT_REASON) else "wait FAILED")
    return None


def supersede_stuck_upgrade(repo: str) -> None:
    """The repo's stuck core-upgrade PR, behind the newest release, is superseded (core_upgrade). Never raises."""
    try:
        from consumer.extensions.biffo import core_upgrade

        core_upgrade.supersede_stuck_upgrade(repo)
    except Exception as e:  # noqa: BLE001
        w.log(f"waiting: supersede check of {repo} failed: {e!r}")
