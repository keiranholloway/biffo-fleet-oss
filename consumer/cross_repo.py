"""Cross-repo blocker filing: when triage finds an issue whose real fix belongs entirely
in a different, explicitly-named repo, files it there for real and closes the original --
zero human involvement.

Triage's own NOT_READY verdict could say outright "no
decision is reserved for a human", yet the issue still routed to needs-human, because
NOT_READY had exactly one outcome regardless of WHY. An issue that belongs in a
different repo should be raised in the respective repo and closed with a comment (and no
human involvement). CROSS_REPO (verdict/triage_tokens.py)
is the fourth triage verdict that makes this a real, distinct outcome instead of more
needs-human noise.

The closer uses the same filer for the remaining work of an issue that belongs in another repo
(file_elsewhere): the work is filed where it belongs and the source issue waits on it, so the closer
checks the source again when that work closes.

Mirrors consumer/epic.py's parse-a-structured-block-then-act shape (same "the agent
writes a block in an exact format, a deterministic step parses and acts on it, never
guesses" discipline used for milestones) -- kept separate because filing a cross-repo
issue and closing the source is a genuinely different action from anything epic.py does.
"""
from __future__ import annotations
from consumer.branding import PRODUCT_NAME

import re
import subprocess

from consumer import fences, intake, pool
from consumer.credentials import KNOWN_OWNERS, env_for
from consumer.reads import COULD_NOT_READ
from consumer.filing_failure import preserve_failed_filing
from consumer.routes import apply_route

FILE_IN_HEADER = re.compile(r"^### File in:\s*(\S+/\S+)\s*$", re.MULTILINE)


def _run(args: list[str], env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, env=env, capture_output=True, text=True)


def parse_cross_repo_blocks(text: str) -> list[tuple[str, str, str]]:
    """Parses '### File in: owner/repo' blocks into (target_repo, title, body) triples --
    the exact format triage.md's own brief requires, so this never has to guess. The line
    immediately after the header is the new issue's title; everything after that (up to
    the next block, or a trailing 'VERDICT: ...' line) is its body. A block missing a
    target repo, title, or body is dropped, never turned into a real issue with a blank
    field.
    """
    matches = fences.headers(FILE_IN_HEADER, text)
    blocks: list[tuple[str, str, str]] = []
    for i, match in enumerate(matches):
        target_repo = match.group(1).strip()
        start = match.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        block_text = text[start:end]
        block_text = re.sub(r"\n?VERDICT:\s*\S+\s*$", "", block_text).strip()
        lines = block_text.splitlines()
        if not lines:
            continue
        title = lines[0].strip()
        body = "\n".join(lines[1:]).strip()
        if target_repo and title and body:
            blocks.append((target_repo, title, body))
    return blocks


def is_known_owner(target_repo: str) -> bool:
    """Fail-closed sanity guard: only file into a repo whose owner already has real
    credentials configured (KNOWN_OWNERS -- the same set env_for() itself is limited to),
    never an arbitrary string the agent happened to write. A hallucinated or malformed
    repo name is refused here, loudly, rather than reaching a real `gh issue create` call
    against something unexpected.
    """
    owner = target_repo.split("/", 1)[0] if "/" in target_repo else ""
    return owner in KNOWN_OWNERS


def file_cross_repo_issue(source_repo: str, source_issue_number: int, target_repo: str, title: str, body: str) -> int | None:
    """Opens one real issue in target_repo, body-prefixed with provenance back to the
    source issue -- so a reader of the new issue with no other context still knows where
    it came from and why. Returns None (never raises) on a refused owner or a failed
    `gh issue create` call -- the caller must never count a failed filing as a success.
    """
    if not is_known_owner(target_repo):
        return None
    full_body = f"Filed from {source_repo}#{source_issue_number}\n\n{body}"
    result = _run(
        intake.create_args(target_repo, ["gh", "issue", "create", "--repo", target_repo, "--title", title,
                                         "--body", full_body]),
        env=env_for(target_repo),
    )
    if result.returncode != 0:
        preserve_failed_filing("cross_repo", target_repo, title, full_body, result)
        return None
    match = re.search(r"/issues/(\d+)", result.stdout.strip())
    return int(match.group(1)) if match else None


def post_issue_comment(repo_full_name: str, issue_number: int, body: str) -> bool:
    result = _run(
        ["gh", "issue", "comment", str(issue_number), "--repo", repo_full_name, "--body", body],
        env=env_for(repo_full_name),
    )
    return result.returncode == 0


def format_filed_comment(filed: list[tuple[str, int]]) -> str:
    links = "\n".join(f"- {repo}#{number}" for repo, number in filed)
    return (
        f"The real fix for this belongs elsewhere -- filed {len(filed)} issue(s) there:\n\n"
        f"{links}\n\nClosing this one; follow the link(s) above for the actual work.\n\n"
        f"(via {PRODUCT_NAME}'s triage check)"
    )


_MOVED_LINE = re.compile(r"^- ([\w.-]+/[\w.-]+)#(\d+)$", re.MULTILINE)


def moved_to(repo: str, number: int) -> list[tuple[str, int]]:
    """Where triage moved an issue it closed as CROSS_REPO (its format_filed_comment), else []. Never raises."""
    from consumer.owner_comments import fetch_raw_comments, trusted_comments

    try:
        for c in reversed(trusted_comments(fetch_raw_comments(repo, number))):
            body = c.get("body") or ""
            if body.startswith("The real fix for this belongs elsewhere"):
                return [(r, int(n)) for r, n in _MOVED_LINE.findall(body)]
    except Exception:  # noqa: BLE001
        pass
    return []


def dispatch_cross_repo(source_repo: str, source_issue_number: int, full_text: str) -> str:
    """The whole pipeline: parse the triage agent's own 'File in:' blocks, file each as a
    real issue, comment + close the source only if at least one filing actually
    succeeded. A malformed response (no parseable blocks, or every filing refused/failed)
    leaves the source issue completely untouched -- same "no confirmed action, no
    action taken" principle every other verdict-driven step in this pipeline follows.
    """
    blocks = parse_cross_repo_blocks(full_text)
    if not blocks:
        return "no parseable 'File in:' blocks: left untouched"

    filed: list[tuple[str, int]] = []
    for target_repo, title, body in blocks:
        issue_number = file_cross_repo_issue(source_repo, source_issue_number, target_repo, title, body)
        if issue_number is not None:
            filed.append((target_repo, issue_number))

    if not filed:
        return "filing failed for every target: left untouched"

    post_issue_comment(source_repo, source_issue_number, format_filed_comment(filed))
    closed = apply_route("triage", "CROSS_REPO", source_repo, source_issue_number)
    return f"filed {len(filed)} issue(s) {filed}, {'closed' if closed else 'close FAILED'}"


OOS_HEADER = re.compile(r"^### Out-of-scope blocker\s*$", re.MULTILINE)
# A `VERDICT:` line ends a blocker only as the message's own: nothing but a heading (or a closing fence) follows it.
_OOS_END = re.compile(r"^(?:#{1,6} |VERDICT:[^\n]*(?=\s*(?:\Z|#{1,6} |```|~~~)))", re.MULTILINE)
_REPO_FIELD = re.compile(r"^Repo:\s*(\S+)\s*$")
ELSEWHERE_PREFIX = "Filed the remaining work in the repo it belongs to; this issue waits on it:"


def parse_elsewhere_blocks(text: str) -> list[tuple[str, str, str]]:
    """The closer's `### Out-of-scope blocker` blocks (closer.md) as (repo, title, body): the first line is the title,
    `Repo: owner/repo` names where the work belongs, and the remaining lines (evidence, proposed fix) are the body. A
    block without an `owner/repo`, a title or a body is dropped, never filed with a blank field."""
    blocks: list[tuple[str, str, str]] = []
    for match in fences.headers(OOS_HEADER, text or ""):
        lines = [line.rstrip() for line in fences.block_after(match, _OOS_END).strip().splitlines()]
        repo, kept = "", []
        for line in lines:
            m = _REPO_FIELD.match(line.strip())
            if m and not repo:
                repo = m.group(1).strip("`")
            else:
                kept.append(line)
        kept = [line for line in kept if line.strip()]
        if "/" in repo and len(kept) >= 2:
            blocks.append((repo, kept[0].strip(), "\n".join(kept[1:]).strip()))
    return blocks


def _read_issue_state(repo: str, number: int):
    """`gh issue view --json state` as a dict; None when GitHub says there is no such issue; COULD_NOT_READ for any
    other failure (tried reads.TRIES times)."""
    from consumer import reads
    from consumer.closure import _issue_answer

    def run():
        try:
            env = env_for(repo)
        except RuntimeError:  # no token for the owner: a mint failure can be temporary
            return None
        return _run(["gh", "issue", "view", str(number), "--repo", repo, "--json", "state"], env=env)

    return reads.read("cross_repo.issue", f"{repo}#{number}", run, _issue_answer, lambda: "no credentials for the owner")


def filed_elsewhere(source_repo: str, source_number: int):
    """{target repo (lower case): issue number} of work file_elsewhere() already filed for this source and still open,
    read from its own comments on the source. Never raises. COULD_NOT_READ when the source's comments, or one filed
    issue, could not be read: never "nothing filed" or "not open" (the work would be filed a second time)."""
    from consumer.owner_comments import fetch_raw_comments, trusted_comments

    out: dict[str, int] = {}
    try:
        comments = fetch_raw_comments(source_repo, source_number)
        if comments is None:
            return COULD_NOT_READ
        for c in trusted_comments(comments):
            body = c.get("body") or ""
            if body.startswith(ELSEWHERE_PREFIX):
                out.update({r.lower(): int(n) for r, n in _MOVED_LINE.findall(body)})
    except Exception:  # noqa: BLE001
        return COULD_NOT_READ
    still_open: dict[str, int] = {}
    for repo, number in out.items():
        view = _read_issue_state(repo, number)
        if view is COULD_NOT_READ:
            return COULD_NOT_READ
        if isinstance(view, dict) and view.get("state") == "OPEN":
            allowed = intake.may_reuse(repo, number)
            if allowed is COULD_NOT_READ:
                return COULD_NOT_READ
            if allowed:  # one without the intake label is left alone: the work is filed again, with it
                still_open[repo] = number
    return still_open


FOLLOWUP_PREFIX = "Filed follow-up work in this repo; this issue waits on it:"


def file_followups(source_repo: str, source_number: int, blocks: list[tuple[str, str, str]],
                   found_by: str = "implementer", defer_unread: bool = True) -> tuple[list[str], list[str]]:
    """Files each block as a follow-up issue in the SOURCE's own repo (the
    implementer may be asked for numbered follow-up issues and agents cannot create issues). Deduplicated like the
    prosecutor's remaining-scope forks: an open issue carrying the same remainder hash, or the same title, is reused.
    Returns (`<owner>/<repo>#<n>` refs, titles whose filing failed). A block whose existence check could not be read
    is never filed: the step is left for redelivery (pool.RecordUnread), or with `defer_unread` False (a caller past
    the point of redelivery) its title is returned as failed."""
    from consumer.prosecutor_remaining_scope import find_existing_fork, fork_marker, remainder_hash

    source_url = f"https://github.com/{source_repo}/issues/{source_number}"
    refs, failed, new = [], [], []
    for _, title, body in blocks:
        digest = remainder_hash(title, body)
        number = find_existing_fork(source_repo, title, digest)
        if number is COULD_NOT_READ:
            if defer_unread:
                pool.defer(f"{source_repo}#{source_number}: its open issues could not be read", pool.RecordUnread)
            failed.append(title)
            continue
        if number is None:
            full = (f"{body}\n\nFollow-up the fleet's {found_by} split out while working {source_url}.\n\n"
                    f"{fork_marker(source_number, digest)}")
            number = file_cross_repo_issue(source_repo, source_number, source_repo, title, full)
            if number is None:
                failed.append(title)
                continue
            new.append(f"{source_repo}#{number}")
        ref = f"{source_repo}#{number}"
        if ref not in refs:
            refs.append(ref)
    if new:
        post_issue_comment(source_repo, source_number,
                           FOLLOWUP_PREFIX + "\n\n" + "\n".join(f"- {r}" for r in new) + f"\n\n(via {PRODUCT_NAME}'s {found_by})")
    return refs, failed


def file_elsewhere(source_repo: str, source_number: int, blocks: list[tuple[str, str, str]],
                   evidence: str = "", found_by: str = "closer") -> tuple[list[str], list[str]]:
    """Files each block in its repo (one issue per target repo; an open one filed earlier for this source is reused) and
    comments the list on the source. Returns (`owner/repo#N` refs to wait on, repos whose filing failed)."""
    existing = filed_elsewhere(source_repo, source_number)
    if existing is COULD_NOT_READ:  # nothing is filed on a read that failed: it would be filed twice
        pool.defer(f"{source_repo}#{source_number}: the work it filed elsewhere could not be read", pool.RecordUnread)
    source_url = f"https://github.com/{source_repo}/issues/{source_number}"
    refs, failed, new = [], [], []
    for repo, title, body in blocks:
        if repo.lower() in existing:
            ref = f"{repo}#{existing[repo.lower()]}"
            if ref not in refs:
                refs.append(ref)
            continue
        full = (f"{body}\n\nFound by the fleet's {found_by} while working {source_url}. That issue waits on this one "
                "and is checked again when this one closes.")
        if evidence.strip():
            full += f"\n\n<details><summary>The evidence it had</summary>\n\n{evidence.strip()[:4000]}\n\n</details>"
        number = file_cross_repo_issue(source_repo, source_number, repo, title, full)
        if number is None:
            failed.append(repo)
            continue
        existing[repo.lower()] = number
        refs.append(f"{repo}#{number}")
        new.append(f"{repo}#{number}")
    if new:
        post_issue_comment(source_repo, source_number,
                           ELSEWHERE_PREFIX + "\n\n" + "\n".join(f"- {r}" for r in new) + f"\n\n(via {PRODUCT_NAME}'s {found_by})")
    return refs, failed
