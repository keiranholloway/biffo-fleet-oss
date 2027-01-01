"""A live `[fail]` recorded before the fix reached dev is not evidence against the fix.

The closer's NOT_CLOSE on a verifier record whose `[fail]` entries were written before the merged fix was deployed to
dev says nothing about the fix (the closer could not tell whether it ran before or after the
fix reached dev). predates_deploy() answers that from timestamps; the caller treats the item as unverified, and the
timed re-check (waiting.wait_until) runs the verifier again. A read that failed answers COULD_NOT_READ, never None:
the caller leaves the step for redelivery rather than letting a verdict stand over timestamps it could not read.
"""
from __future__ import annotations

import re

from consumer.live_done_when import RECORD_MARKER
from consumer.reads import COULD_NOT_READ

_FAIL_LINE = re.compile(r"^- \[fail\] ", re.MULTILINE)


def has_live_fail(evidence: str) -> bool:
    return RECORD_MARKER in (evidence or "") and bool(_FAIL_LINE.search(evidence or ""))


def _record_time(repo: str, issue_number: int):
    """createdAt of the newest verifier record comment on the issue that carries a `[fail]`; None when there is
    none. COULD_NOT_READ when the comments could not be read."""
    from consumer.owner_comments import fetch_raw_comments, trusted_comments

    comments = fetch_raw_comments(repo, issue_number)
    if comments is None:
        return COULD_NOT_READ
    newest = None
    for c in trusted_comments(comments):
        body = c.get("body") or ""
        if has_live_fail(body) and (newest is None or (c.get("createdAt") or "") > newest):
            newest = c.get("createdAt") or None
    return newest


def _merged_at(repo: str, issue_number: int):
    """(latest mergedAt, its merge commit or "") of a merged PR that closes the issue; None when none has merged. COULD_NOT_READ when the
    merged PRs could not be read."""
    from consumer import waiting

    prs = waiting._gh_json(repo, ["pr", "list", "--repo", repo, "--state", "merged", "--search", f"#{issue_number}",
                                  "--limit", "50", "--json", "number,title,body,mergedAt,mergeCommit"])
    if not isinstance(prs, list):
        return COULD_NOT_READ
    pattern = re.compile(waiting._CLOSING_REF.format(n=issue_number), re.IGNORECASE)
    times = [(p.get("mergedAt"), str((p.get("mergeCommit") or {}).get("oid") or "")) for p in prs if p.get("mergedAt")
             and pattern.search(f"{p.get('title') or ''}\n{p.get('body') or ''}")]
    return max(times) if times else None


def predates_deploy(repo: str, issue_number: int, default_branch: str):
    """A sentence saying the issue's live `[fail]` record predates the fix's deploy to dev, or None (it does not, or
    there is no record, no merged fix or no deploy workflow to compare). COULD_NOT_READ when any of the reads it
    needs failed (the comments, the merged PRs, the workflow runs): never None, which would let the verdict stand
    over timestamps that could not be read. Never raises."""
    try:
        from consumer import checks, waiting
        from consumer.deploy_gate import deploy_workflows

        recorded = _record_time(repo, issue_number)
        if recorded is COULD_NOT_READ:
            return COULD_NOT_READ
        if not recorded:
            return None
        latest = _merged_at(repo, issue_number)
        if latest is COULD_NOT_READ:
            return COULD_NOT_READ
        if not latest:
            return None
        merged, sha = latest
        workflows = deploy_workflows(repo)
        if workflows is COULD_NOT_READ:
            return COULD_NOT_READ
        if len(workflows) > 1:  # the fix reaches dev through those that run for it
            if not sha:
                return COULD_NOT_READ
            workflows = checks._matching_deploys(repo, sha, workflows)
            if workflows is COULD_NOT_READ:
                return COULD_NOT_READ
        finished = []  # (when its first success since the merge finished, the workflow)
        for workflow in workflows:
            runs = waiting._gh_json(repo, ["api", f"repos/{repo}/actions/workflows/{workflow}/runs"
                                           f"?branch={default_branch}&status=success&per_page=50"])
            runs = (runs or {}).get("workflow_runs") if isinstance(runs, dict) else None
            if runs is None:
                return COULD_NOT_READ
            after = sorted((r.get("updated_at") or "") for r in runs if (r.get("created_at") or "") >= merged)
            if not after:
                return (f"the fix merged at {merged} and no successful {workflow} run has finished since, so the "
                        f"live `[fail]` recorded at {recorded} cannot be about the fix")
            finished.append((after[0], workflow))
        if finished and recorded < max(finished)[0]:
            at, workflow = max(finished)
            return (f"the live `[fail]` was recorded at {recorded}, before the fix reached dev ({workflow} finished "
                    f"at {at})")
        return None
    except Exception:  # noqa: BLE001 -- not "does not predate": the caller leaves the step for redelivery
        return COULD_NOT_READ
