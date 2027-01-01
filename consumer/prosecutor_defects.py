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

import json
import re
import subprocess

from consumer import capability_gap, fences, intake, pool, review_round
from consumer.credentials import env_for
from consumer.filing_failure import preserve_failed_filing
from consumer.owner_comments import fetch_raw_comments, fleet_bodies

DEFECT_HEADER = re.compile(r"^### Unrelated defect found\s*$", re.MULTILINE)
ANY_BLOCK_HEADER = re.compile(
    r"^### (?:Remaining scope|Unrelated defect found|Confidence|Could not run tests)\s*$", re.MULTILINE
)
FILED_MARKER = "<!-- prosecutor-defects:filed -->"
# A finding whose cause an open issue already covers is appended there instead of filed (biffo-fleet#1144).
SAME_CAUSE_LINE = re.compile(r"^Same cause as #(\d+)\s*$", re.MULTILINE)
# At most this many new issues per prosecution; further findings go into that issue's body.
MAX_FILED_PER_REVIEW = 1
MAX_ISSUE_BODY = 60000  # GitHub refuses a body over 65,536 characters
SEVERITY_LINE = re.compile(r"^\**Severity\**:\**[ \t]*(.*?)[ \t\r]*$\n?", re.MULTILINE | re.IGNORECASE)


def _run(args: list[str], env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, env=env, capture_output=True, text=True)


def parse_defect_blocks(text: str) -> list[tuple[str, str]]:
    """Parses '### Unrelated defect found' blocks into (title, body) pairs -- the exact
    format dispatch.build_brief() now asks for. The line immediately after the header is
    the new issue's title; everything after that (up to the next block, or a trailing
    'VERDICT: ...' line) is its body. A block missing a title or body is dropped, never
    turned into a real issue with a blank field.
    """
    matches = fences.headers(DEFECT_HEADER, text)
    all_headers = [m.start() for m in fences.headers(ANY_BLOCK_HEADER, text)]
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
    Comments that cannot be read count as filed: a failed read is not "nothing filed yet", and
    refiling is worse than not filing (the findings stay in the PR's verdict comment).
    """
    comments = fetch_raw_comments(repo_full_name, pr_number)
    if comments is None:
        print(f"prosecutor_defects: comments of {repo_full_name}#{pr_number} could not be read, filing nothing",
              flush=True)
        return True
    return any(FILED_MARKER in body for body in fleet_bodies(comments))


def same_cause(body: str) -> tuple[int | None, str]:
    """The open issue a block names with a `Same cause as #N` line, and the body without that line."""
    match = SAME_CAUSE_LINE.search(body)
    if not match:
        return None, body
    return int(match.group(1)), (body[:match.start()] + body[match.end():]).strip()


def severity(body: str) -> tuple[str, str]:
    """The ADR-0021 severity a block's `Severity:` line gives (Standard when missing or invalid), and the body
    without that line."""
    match = SEVERITY_LINE.search(body)
    if not match:
        return "Standard", body
    named = match.group(1).strip(" *`.").capitalize()
    return capability_gap.highest_severity([named]), (body[:match.start()] + body[match.end():]).strip()


def _open_target(repo_full_name: str, issue_number: int) -> dict | None:
    """The open issue a finding may be added to; None when it is closed, gone, a PR, lacks the intake label or (with
    no label set) cannot be read. With a label set, one that cannot be read defers the delivery: never "labelled",
    and never "not labelled"."""
    read = _run(["gh", "api", f"repos/{repo_full_name}/issues/{issue_number}",
                 "--jq", "{state, title, body, pr: (.pull_request != null), labels: [.labels[].name]}"],
                env=env_for(repo_full_name))
    issue = None
    if read.returncode == 0:
        try:
            issue = json.loads(read.stdout)
        except (json.JSONDecodeError, TypeError):
            pass
    if not isinstance(issue, dict):
        if intake.label() and not re.search(r"\bHTTP (404|410)\b", read.stderr or ""):
            pool.defer(f"{repo_full_name}#{issue_number}: its labels could not be read, so a finding cannot be added "
                       "to it or filed", pool.RecordUnread)
        return None
    if issue.get("state") != "open" or issue.get("pr"):
        return None
    return issue if intake.may_work_issue(repo_full_name, issue_number, issue.get("labels") or []) is True else None


def append_to_issue(repo_full_name: str, issue_number: int, pr_number: int, title: str, body: str,
                    held_round: bool = False) -> bool:
    """Appends a finding to an OPEN issue's body (the implementer and closer read the body, not the fleet's
    comments). False, writing nothing, when _open_target() refuses the issue or it would grow past
    MAX_ISSUE_BODY: the caller then files the finding as before. In the fleet repo, and for a second-round finding
    (`held_round`) anywhere, also False unless the issue is held for the owner: adding to one that is free to be built would build the finding without approval."""
    issue = _open_target(repo_full_name, issue_number)
    if issue is None:
        return False
    old_body = issue.get("body") or ""
    if held_round or repo_full_name == capability_gap.FLEET_REPO:
        if not capability_gap.is_fault_row(repo_full_name, issue):
            return False
        level, body = severity(body)
        title_line = f"{title} (Severity: {level})"
        old_body = capability_gap.raised_severity(old_body, level)
    else:
        title_line = title
    new_body = (f"{old_body.rstrip()}\n\n"
                f"{review_round.APPENDED_HEADING}{pr_number}\n**{title_line}**\n\n{body}\n")
    if len(new_body) > MAX_ISSUE_BODY:
        return False
    wrote = _run(["gh", "api", "-X", "PATCH", f"repos/{repo_full_name}/issues/{issue_number}",
                  "-f", f"body={new_body}"], env=env_for(repo_full_name))
    return wrote.returncode == 0


def file_defect_issue(repo_full_name: str, pr_number: int, title: str, body: str,
                      held: str | None = None, held_round: bool = False) -> int | None:
    """Opens one real issue in repo_full_name, body-prefixed with provenance back to the
    PR that surfaced it. Returns None (never raises) on a failed `gh issue create` call --
    the caller must never count a failed filing as a success. `held` is the severity of a finding held for the owner:
    the body says so as created, so its own `opened` event dispatches nothing whether or not the label lands.
    `held_round` says the reviewed work was itself review-filed.
    """
    round_line = review_round.LATER_ROUND if held_round else review_round.FIRST_ROUND
    full_body = (f"{review_round.UNRELATED_SENTENCE}{pr_number}, unrelated to that PR's own claim.\n"
                 f"{round_line}\n\n{body}")
    if held:
        line = capability_gap.HELD_ROUND if held_round else capability_gap.HELD_FINDING
        full_body = f"{line}{held}\n\n{capability_gap.HOW_TO_APPROVE}\n\n{full_body}"
        title = capability_gap.fault_text(title)  # a `FLEET FAULT (...)` title could never be approved
    result = _run(
        intake.create_args(repo_full_name, ["gh", "issue", "create", "--repo", repo_full_name, "--title", title,
                                            "--body", full_body]),
        env=env_for(repo_full_name),
    )
    if result.returncode != 0:
        preserve_failed_filing("prosecutor_defects", repo_full_name, title, full_body, result)
        return None
    match = re.search(r"/issues/(\d+)", result.stdout.strip())
    return int(match.group(1)) if match else None


def post_filed_comment(repo_full_name: str, pr_number: int, filed: list[tuple[str, int]],
                       appended: list[tuple[str, int]] | None = None) -> bool:
    lines = [f"- #{number}: {title}" for title, number in filed]
    lines += [f"- added to #{number} (same cause): {title}" for title, number in appended or []]
    body = (
        f"{FILED_MARKER}\n\n"
        f"The prosecutor found {len(lines)} unrelated defect(s) while reviewing this PR -- "
        f"recorded separately, not blocking this PR's own verdict:\n\n" + "\n".join(lines) + "\n\n"
        f"(via {PRODUCT_NAME}'s webhook-triggered pipeline)"
    )
    result = _run(
        ["gh", "pr", "comment", str(pr_number), "--repo", repo_full_name, "--body", body],
        env=env_for(repo_full_name),
    )
    return result.returncode == 0


def dispatch_prosecutor_defects(repo_full_name: str, pr_number: int, full_text: str,
                                sources: tuple[int, ...] = ()) -> str:
    """The whole pipeline: parse the prosecutor's own 'Unrelated defect found' blocks and record
    each one, then comment once on the PR. Bounded (biffo-fleet#1144): a block naming an open issue
    with the same cause (`Same cause as #N`) is appended to that issue, and at most
    MAX_FILED_PER_REVIEW new issues are filed; further new-cause blocks go into the first one's body.
    Deliberately runs regardless of the PR's own verdict/merge decision -- a real
    unrelated defect is worth recording whether the claim itself was SURVIVES, BROKEN, or
    anything else; this module never reads or acts on the verdict token at all. `sources` are the issues the reviewed
    PR is for: when one is itself review-filed, what is filed here is held (consumer/review_round.py).
    """
    blocks = parse_defect_blocks(full_text)
    if not blocks:
        return "no parseable 'Unrelated defect found' blocks: nothing to file"

    if already_filed(repo_full_name, pr_number):
        return "already filed on an earlier prosecution of this PR (or its comments could not be read): skipped"

    if intake.label():  # every target is read before any write: a deferral partway would append twice on redelivery
        for target in {same_cause(body)[0] for _, body in blocks} - {None}:
            _open_target(repo_full_name, target)

    held_round = review_round.next_is_held(repo_full_name, sources)
    appended: list[tuple[str, int]] = []
    new: list[tuple[str, str]] = []
    for title, body in blocks:
        target, rest = same_cause(body)
        if target is not None and append_to_issue(repo_full_name, target, pr_number, title, rest, held_round):
            appended.append((title, target))
        else:
            new.append((title, rest))

    filed: list[tuple[str, int]] = []
    if new:
        kept, extra = new[:MAX_FILED_PER_REVIEW], new[MAX_FILED_PER_REVIEW:]
        for index, (title, body) in enumerate(kept):
            more = extra if index == len(kept) - 1 else []
            held = None
            if held_round or repo_full_name == capability_gap.FLEET_REPO:  # held, each finding with its severity
                graded = [(t, *severity(b)) for t, b in [(title, body), *more]]
                held = capability_gap.highest_severity([level for _, level, _ in graded])
                body = f"Severity of this finding: {graded[0][1]}\n\n{graded[0][2]}"
                more = [(f"{t} (Severity: {level})", b) for t, level, b in graded[1:]]
            body += "".join(f"\n\n### Also found while reviewing PR #{pr_number}\n**{t}**\n\n{b}" for t, b in more)
            extras = {name: value for name, value in (("held", held), ("held_round", held_round)) if value}
            issue_number = file_defect_issue(repo_full_name, pr_number, title, body, **extras)
            if issue_number is not None:
                if held:
                    capability_gap.hold_fault(issue_number, repo_full_name)
                filed.append((title, issue_number))

    if not filed and not appended:
        return "filing failed for every defect: left unrecorded"

    commented = post_filed_comment(repo_full_name, pr_number, filed, appended)
    return (f"filed {len(filed)} defect(s) {filed}, added {len(appended)} to open issues {appended}, "
            f"{'commented' if commented else 'comment FAILED'}")
