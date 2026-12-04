"""A live `[fail]` recorded before the fix reached dev is not evidence against the fix.

The closer's NOT_CLOSE on a verifier record whose `[fail]` entries were written before the merged fix was deployed to
dev says nothing about the fix (the closer could not tell whether it ran before or after the
fix reached dev). predates_deploy() answers that from timestamps; the caller treats the item as unverified, and the
timed re-check (waiting.wait_until) runs the verifier again. Every read failure answers None: the verdict stands.
"""
from __future__ import annotations

import re

from consumer.live_done_when import RECORD_MARKER

_FAIL_LINE = re.compile(r"^- \[fail\] ", re.MULTILINE)


def has_live_fail(evidence: str) -> bool:
    return RECORD_MARKER in (evidence or "") and bool(_FAIL_LINE.search(evidence or ""))


def _record_time(repo: str, issue_number: int) -> str | None:
    """createdAt of the newest verifier record comment on the issue that carries a `[fail]`."""
    from consumer.owner_comments import fetch_raw_comments, trusted_comments

    newest = None
    for c in trusted_comments(fetch_raw_comments(repo, issue_number)):
        body = c.get("body") or ""
        if has_live_fail(body) and (newest is None or (c.get("createdAt") or "") > newest):
            newest = c.get("createdAt") or None
    return newest


def _merged_at(repo: str, issue_number: int) -> str | None:
    """Latest mergedAt of a merged PR that closes the issue."""
    from consumer import waiting

    prs = waiting._gh_json(repo, ["pr", "list", "--repo", repo, "--state", "merged", "--search", f"#{issue_number}",
                                  "--limit", "50", "--json", "number,title,body,mergedAt"])
    if not isinstance(prs, list):
        return None
    pattern = re.compile(waiting._CLOSING_REF.format(n=issue_number), re.IGNORECASE)
    times = [p.get("mergedAt") for p in prs if p.get("mergedAt")
             and pattern.search(f"{p.get('title') or ''}\n{p.get('body') or ''}")]
    return max(times) if times else None


def predates_deploy(repo: str, issue_number: int, default_branch: str) -> str | None:
    """A sentence saying the issue's live `[fail]` record predates the fix's deploy to dev, or None (it does not, or
    it cannot be told). Never raises."""
    try:
        from consumer import waiting
        from consumer.deploy_gate import deploy_workflow

        recorded = _record_time(repo, issue_number)
        merged = _merged_at(repo, issue_number)
        workflow = deploy_workflow(repo) if recorded and merged else None
        if not (recorded and merged and workflow):
            return None
        runs = waiting._gh_json(repo, ["api", f"repos/{repo}/actions/workflows/{workflow}/runs"
                                       f"?branch={default_branch}&status=success&per_page=50"])
        runs = (runs or {}).get("workflow_runs") if isinstance(runs, dict) else None
        if runs is None:
            return None
        after = sorted((r.get("updated_at") or "") for r in runs if (r.get("created_at") or "") >= merged)
        if not after:
            return (f"the fix merged at {merged} and no successful {workflow} run has finished since, so the live "
                    f"`[fail]` recorded at {recorded} cannot be about the fix")
        if recorded < after[0]:
            return (f"the live `[fail]` was recorded at {recorded}, before the fix reached dev ({workflow} finished "
                    f"at {after[0]})")
        return None
    except Exception:  # noqa: BLE001
        return None
