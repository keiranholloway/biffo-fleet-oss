"""How a merged biffo-template change reaches a dev deploy: core release, then an instance's core upgrade PR (whose
body lists the template PRs it carries), then that instance's deploy. The template's own deploy
workflow never runs (BIFFO_DEPLOY_ENABLED is unset), so live verification of a template change waits for the
instance's deploy of the upgrade that carries it, never for the template's deploy (biffo-template#2546)."""
from __future__ import annotations

import re

from consumer import waiting as w
from consumer.extensions.biffo import core_wait
from consumer.reads import COULD_NOT_READ

# Written by the `biffo core upgrade` CLI into the upgrade PR's body, read here and never written by the fleet.
_MARKER = re.compile(r"biffo:carries-template-prs:([\d,\s]*)")
_UPGRADE_PREFIX = "biffo/core-upgrade-"


def carries(body: str | None, pr_number: int) -> bool:
    """True when an upgrade PR body's carries-template-prs marker names template PR `pr_number`."""
    return any(str(pr_number) in {n.strip() for n in m.group(1).split(",")} for m in _MARKER.finditer(body or ""))


def _carrying_merge(instance: str, pr_number: int) -> str | None:
    """Merge commit of the instance's merged core-upgrade PR that carries template PR `pr_number`; None when no such
    PR has merged (or the list cannot be read)."""
    prs = w._gh_json(instance, ["api", f"repos/{instance}/pulls?state=closed&per_page=100"])
    if not isinstance(prs, list):
        return None
    found = [p for p in prs if isinstance(p, dict) and p.get("merged_at") and p.get("merge_commit_sha")
             and str((p.get("head") or {}).get("ref") or "").startswith(_UPGRADE_PREFIX)
             and carries(p.get("body"), pr_number)]
    return str(min(found, key=lambda p: p["merged_at"])["merge_commit_sha"]) if found else None


def delivery_route(repo: str, pr_number: int, sha: str):
    """The route a merged template PR takes to a dev deploy: {"repo", "workflow", "sha"} naming the deploying
    instance, its deploy workflow and the merge commit of the core upgrade carrying the PR ("" while that upgrade has
    not merged). None when `repo` is not the template or no enabled instance has a deploy workflow, so there is
    nothing to wait for. COULD_NOT_READ when an instance's workflows could not be read: never "no route" (callers
    defer or keep their wait, and never verify now)."""
    from consumer import deploy_gate
    from consumer.repos import load_enabled_repos

    if not core_wait._is_template(repo):
        return None
    pending = None
    for instance in sorted(load_enabled_repos()):
        if core_wait._is_template(instance) or core_wait._core_version(instance) in (core_wait.NOT_FOUND, None):
            continue
        workflow = deploy_gate.deploy_workflow(instance)
        if workflow is COULD_NOT_READ:
            return COULD_NOT_READ
        if workflow is None:
            continue
        merged = _carrying_merge(instance, pr_number)
        if merged:
            return {"repo": instance, "workflow": workflow, "sha": merged}
        pending = pending or {"repo": instance, "workflow": workflow, "sha": ""}
    return pending
