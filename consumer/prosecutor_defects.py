"""Unrelated-defect filing: when the prosecutor finds a real defect that has nothing to
do with the claim it was actually asked to verify, file it as its own issue in the same
repo -- decoupled entirely from the merge decision, zero human involvement to get it
recorded.

Seen on real prosecutions (a stray committed
coverage.xml, wrong `gh run rerun --failed` recovery advice): an
unrelated finding was only ever recorded as free text inside a PR comment, easy to miss
and never actually tracked anywhere. Worse, in both cases the prosecutor let the
unrelated finding downgrade the verdict away from a clean SURVIVES to
SURVIVES-INCOMPLETE, even though prosecutor.md's own Scope section already says an
unrelated defect "does not by itself make the claim BROKEN" -- the same rule was never
made explicit for SURVIVES-INCOMPLETE, so the agent read the gap as license to hedge.
That's fixed at the source in prosecutor.md and dispatch.build_brief(); this module is
the deterministic half: parse the structured block the fixed brief now asks for, file it
for real, and never let it touch the merge/label decision at all.

Mirrors consumer/cross_repo.py's parse-a-structured-block-then-act shape, simplified for
the same-repo case (no owner/repo to validate, no need for per-owner credential lookup
beyond the PR's own repo).
"""
from __future__ import annotations
from consumer.branding import PRODUCT_NAME

import re
import subprocess

from consumer.credentials import env_for
from consumer.filing_failure import preserve_failed_filing
from consumer.owner_comments import fetch_raw_comments, fleet_bodies

DEFECT_HEADER = re.compile(r"^### Unrelated defect found\s*$", re.MULTILINE)
ANY_BLOCK_HEADER = re.compile(
    r"^### (?:Remaining scope|Unrelated defect found|Confidence)\s*$", re.MULTILINE
)
FILED_MARKER = "<!-- prosecutor-defects:filed -->"


def _run(args: list[str], env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, env=env, capture_output=True, text=True)


def parse_defect_blocks(text: str) -> list[tuple[str, str]]:
    """Parses '### Unrelated defect found' blocks into (title, body) pairs -- the exact
    format dispatch.build_brief() now asks for. The line immediately after the header is
    the new issue's title; everything after that (up to the next block, or a trailing
    'VERDICT: ...' line) is its body. A block missing a title or body is dropped, never
    turned into a real issue with a blank field.
    """
    matches = list(DEFECT_HEADER.finditer(text))
    all_headers = [m.start() for m in ANY_BLOCK_HEADER.finditer(text)]
    blocks: list[tuple[str, str]] = []
    for match in matches:
        start = match.end()
        # A block ends at the next header of EITHER kind, not just its own.
        end = next((p for p in all_headers if p >= start), len(text))
        block_text = text[start:end]
        block_text = re.sub(r"\n?VERDICT:\s*\S+\s*$", "", block_text).strip()
        lines = block_text.splitlines()
        if not lines:
            continue
        title = lines[0].strip()
        body = "\n".join(lines[1:]).strip()
        if title and body:
            blocks.append((title, body))
    return blocks


def already_filed(repo_full_name: str, pr_number: int) -> bool:
    """Dedup guard: a PR re-prosecuted after a push (rebase, a fresh commit) would
    otherwise refile the same unrelated defect every single time. Checks the PR's own
    comments for this module's own marker, posted by post_filed_comment() below. Named
    limitation, not silently assumed away: a genuinely NEW unrelated defect found on a
    later prosecution of the same PR won't get filed once the marker exists -- acceptable
    for this scope, the same trade-off closure.py's own once-per-issue markers make.
    """
    comments = fetch_raw_comments(repo_full_name, pr_number)
    return any(FILED_MARKER in body for body in fleet_bodies(comments))


def file_defect_issue(repo_full_name: str, pr_number: int, title: str, body: str) -> int | None:
    """Opens one real issue in repo_full_name, body-prefixed with provenance back to the
    PR that surfaced it. Returns None (never raises) on a failed `gh issue create` call --
    the caller must never count a failed filing as a success.
    """
    full_body = f"Found by the prosecutor while reviewing PR #{pr_number}, unrelated to that PR's own claim.\n\n{body}"
    result = _run(
        ["gh", "issue", "create", "--repo", repo_full_name, "--title", title, "--body", full_body],
        env=env_for(repo_full_name),
    )
    if result.returncode != 0:
        preserve_failed_filing("prosecutor_defects", repo_full_name, title, full_body, result)
        return None
    match = re.search(r"/issues/(\d+)", result.stdout.strip())
    return int(match.group(1)) if match else None


def post_filed_comment(repo_full_name: str, pr_number: int, filed: list[tuple[str, int]]) -> bool:
    links = "\n".join(f"- #{number}: {title}" for title, number in filed)
    body = (
        f"{FILED_MARKER}\n\n"
        f"The prosecutor found {len(filed)} unrelated defect(s) while reviewing this PR -- "
        f"filed separately, not blocking this PR's own verdict:\n\n{links}\n\n"
        f"(via {PRODUCT_NAME}'s webhook-triggered pipeline)"
    )
    result = _run(
        ["gh", "pr", "comment", str(pr_number), "--repo", repo_full_name, "--body", body],
        env=env_for(repo_full_name),
    )
    return result.returncode == 0


def dispatch_prosecutor_defects(repo_full_name: str, pr_number: int, full_text: str) -> str:
    """The whole pipeline: parse the prosecutor's own 'Unrelated defect found' blocks,
    file each as a real issue, comment once with links if at least one filing succeeded.
    Deliberately runs regardless of the PR's own verdict/merge decision -- a real
    unrelated defect is worth recording whether the claim itself was SURVIVES, BROKEN, or
    anything else; this module never reads or acts on the verdict token at all.
    """
    blocks = parse_defect_blocks(full_text)
    if not blocks:
        return "no parseable 'Unrelated defect found' blocks: nothing to file"

    if already_filed(repo_full_name, pr_number):
        return "already filed on an earlier prosecution of this PR: skipped"

    filed: list[tuple[str, int]] = []
    for title, body in blocks:
        issue_number = file_defect_issue(repo_full_name, pr_number, title, body)
        if issue_number is not None:
            filed.append((title, issue_number))

    if not filed:
        return "filing failed for every defect: left unrecorded"

    commented = post_filed_comment(repo_full_name, pr_number, filed)
    return f"filed {len(filed)} defect(s) {filed}, {'commented' if commented else 'comment FAILED'}"
