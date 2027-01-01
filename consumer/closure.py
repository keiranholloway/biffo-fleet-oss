"""Given an issue that a merged PR claims to address, independently verify whether the
issue's own stated need actually holds in the repo's current state, and close it only on
a clean CLOSE verdict. This is a DIFFERENT question from prosecute_pr()'s: that asks "does
this PR's specific claim hold", checked before merge; this asks "is the issue actually
done", checked after -- see docs/ADR/0018 (old estate) for why the two are not the same
question and a PR-level pass does not, by itself, answer the issue-level one.

Mirrors consumer/dispatch.py's shape closely (checkout, run agent, extract, always
comment) -- kept as a separate module because the two are genuinely different lifecycle
stages (verify-before-merge vs. verify-after-merge-then-maybe-close), not because the
code needs to differ much.
"""
from __future__ import annotations
from consumer.branding import PRODUCT_NAME

import contextlib
import sys
import json
import re
import subprocess
from contextvars import ContextVar
from pathlib import Path

from consumer import config, intake, no_verdict, reports, run_journal
from consumer.plan_preamble import without_shared_preamble
from consumer.reads import COULD_NOT_READ
from consumer.environment_brief import with_safety_rule
from consumer.live_done_when import FAIL, OWN_EVIDENCE_HEADING, RECORD_MARKER, UNJUDGEABLE, UNVERIFIABLE, record_in, unquoted_items
from consumer.credentials import agent_env_for, env_for
from consumer import run_item
from consumer.dispatch import AGENT_TIMEOUT_SECONDS, agent_timeout_for, ORCHESTRATOR_HOME, run_bounded, killed, kill_reason, agent_output_path, checkout_pr, cleanup, install_dependencies, read_result_text, write_dispatch_status
from consumer.issue_ref import find_referenced_issue
from consumer.closure_gaps import extract_gaps, format_marker, is_verification_limit
from consumer.issue_state import current_issue_view
from consumer.routes import apply_route
from consumer.labels import apply_label
from consumer.transition import Item
from consumer.owner_comments import fetch_raw_comments, owner_input, trusted_comments, trusted_issues

from consumer.live_instances import CLOSES
from verdict.closure_tokens import BASIS_HEADING, basis_item, extract_in_repo_work, extract_owner_choices, extract_pending, extract_pending_unparsed, extract_unproven, has_basis, item_key, pending_issue_target


from consumer.ci_evidence import default_branch_ci_evidence  # noqa: E402
from consumer.checks import full_sha as _full_sha  # noqa: E402


def fleet_evidence_for(issue_title: str, issue_body: str) -> str:
    """The 'Evidence (verified by the fleet)' section from the issue's `Fleet-Check:` lines (R2). Never raises."""
    try:
        from consumer.checks import evidence_for_text  # noqa: PLC0415

        return evidence_for_text(f"{issue_title}\n{issue_body}")
    except Exception as e:  # noqa: BLE001
        log(f"closure: fleet evidence unavailable: {e}")
        return ""


def log(msg: str) -> None:
    print(msg, flush=True)


def _run(args: list[str], cwd: Path | None = None, env: dict | None = None, timeout: int | None = None) -> subprocess.CompletedProcess:
    return run_bounded(args, cwd=cwd, env=env, timeout=timeout)


@with_safety_rule
def build_closure_brief(
    issue_title: str, issue_body: str, workdir: Path, install_status: str = "", extra_evidence: str = "", owner_comments_text: str = "", fleet_evidence: str = "",
    repo_full_name: str = "", wait_refusal: str = "", open_milestones: list[tuple[str, str, str]] | None = None,
) -> str:
    """States the issue's full stated need (title + body, not trimmed) and the absolute
    path to the checked-out subject repo at its current default branch -- there is no PR
    or diff to hand over here at all, unlike build_brief() in dispatch.py; the whole point
    is to check the codebase as it stands now, not any one change to it.

    extra_evidence carries a separate check's own specific findings (see triage.py's
    LOOKS_DONE branch) -- verified independently here, never trusted at face value -- except the
    live verifier's own record (RECORD_MARKER): its `[pass]` entries are accepted for the live items
    it ran, which this checkout cannot.

    owner_comments_text (see consumer/owner_comments.py) carries any comments a human repo
    owner/maintainer actually posted on the issue -- never the fleet's own comments -- as a
    separate, clearly labelled section: a real correction posted as a comment must not be
    invisible to the closer just because it landed after the body was written. Empty string
    (the default) omits the section entirely, exactly as before this existed.

    `wait_refusal` is why the fleet could not record the pending wait this closer named on its previous run: it
    goes back to the closer once, never to the owner.

    The checkout's workflows are listed with their `name:` so a CI or deploy wait names a file the repo has
    (a closer can name `deploy.yml` where the deploy is `deploy-app.yml`, "Deploy Application").
    """
    from consumer.abilities import brief_section

    status_line = f"\n\nDependency install status: {install_status}" if install_status else ""
    if wait_refusal:
        status_line += (f"\n\nYour previous run named a pending wait the fleet could not record: {wait_refusal}. "
                        "Name it so it can be recorded (the repo the commit and workflow belong to, a workflow file "
                        "or display name that exists there, a real sha or issue), or report what you found instead.")
    this_repo = f" (this checkout is {repo_full_name})" if repo_full_name else ""
    if open_milestones:
        listed = "\n\n".join(f"- {ref}: {t}\n{b}" for ref, t, b in open_milestones)
        status_line += ("\n\nThis epic's open milestones already cover their own scope. Never report a gap that one "
                        f"of them covers:\n\n{listed}")
    evidence_line = f"\n\nA separate check found specific evidence this may already be done:\n\n{extra_evidence}\n\nVerify this yourself against the current checkout -- do not take it on trust." if extra_evidence else ""
    if extra_evidence and RECORD_MARKER in extra_evidence:
        # The verifier ran the live items against the deployed system, which this checkout cannot: discarding its
        # passes left verified issues UNVERIFIED (the verifier passed a dev read, and a minute later
        # the closer "could not check" that same item).
        evidence_line += ("\n\nThe `### Verification record` above is the fleet's live verifier's own result: it ran each "
                          "live item against the deployed system (browser, dev test personas, live credentials), which "
                          "you cannot do from this checkout. Accept each `[pass]` entry as that live item's evidence, "
                          "never call it unverified because you could not repeat it. A `[fail]` entry is a confirmed gap: report "
                          "NOT_CLOSE with that defect, and its evidence, as a gap (implementer work); an "
                          "`[unverifiable]` entry leaves the item UNVERIFIED (it was tried and not observed yet). An "
                          "`[unjudgeable]` entry means the verifier has no way to judge that item: check it yourself, "
                          "and to count it as met quote your direct evidence (command output, a log line, an API "
                          f"response) in a `{OWN_EVIDENCE_HEADING}` block, one `- <the item's text, as in the record> "
                          "-- evidence: <quotation in backticks, quotes or a fenced block>` bullet each; without that "
                          "it stays UNVERIFIED. Verify every code and repo item "
                          "yourself as usual, and close if everything else is met.")
    return (
        f'The repository to verify is checked out at: {workdir}\n\n'
        f'Verify whether this issue is now actually done:\n\n'
        f'Title: {issue_title}\n\n'
        f'Body:\n{issue_body}'
        f'{owner_comments_text}{fleet_evidence}\n\n'
        "Check every item this issue asks for against the current checkout. A gap the "
        "delivering PR itself admitted was never verified is still a real gap unless you "
        "personally verify it yourself now.\n\n"
        f"Record how each item was checked under `{BASIS_HEADING}`, one line each: `- <item> -- verified: <citation>`, "
        "`- <item> -- pr-claim: <claim>` or `- <item> -- unobserved: <cause>`. Only an all-`verified` list can CLOSE; "
        "state you could not read (e.g. a 403) is `unobserved` and the verdict is UNVERIFIED.\n\n"
        "If the ONLY unmet items are waiting on an external event or a post-merge/live run "
        "(a named issue or PR closing or merging, a release, a deploy, or the fleet's own "
        "next real dispatch) and there is no real defect, add a block listing each one as "
        "`- <item> -- waits on: <target>` under a `### Pending` heading, where <target> is "
        "the repo-qualified reference (`owner/repo#N`) for an issue or PR in any repo, only when "
        "the item is about that issue or PR (never as a stand-in for an event), "
        "`workflow_succeeded(<owner/repo>, <workflow file>, <sha>)` for a CI run or deploy, where <owner/repo> is "
        f"the repo that commit and workflow belong to{this_repo}, or "
        "`release_published(<owner/repo>, <tag>)` for a release, or "
        f"`agent_ran(<agent>, <sha>)` for a run of a fleet agent ({', '.join(run_journal.KINDS)}) on fleet code at or "
        f"after `<sha>`, a commit of {config.get().fleet_repo}. Plain text means nothing observes the "
        "wait, and the fleet cannot act on it; when no target names the event, say that it cannot be named. Work that "
        "still has to be done IN THIS REPO (e.g. a new resync PR, a code change) is NOT "
        "waiting -- nobody is dispatched to it unless the issue is re-queued; list it "
        "instead as `- <item> -- needs work in this repo: <what remains>` in the same block.\n\n"
        "Work that still has to be done in ANOTHER repo is filed there for you: end your message with one "
        "block per piece of work, `### Out-of-scope blocker`, then a short title line, `Repo: <owner/repo>`, "
        "`Evidence: <what you observed>` and `Proposed fix: <what should change>`. This issue then waits on it."
        "\n\nIf a live item needs a workflow run on dev that has not happened, the fleet runs it for you (dev only): end "
        "with `### Dev workflow dispatch`, then `Repo: <owner/repo>`, `Workflow: <file>.yml` and one "
        "`Input: <name>=<value>` line per input it needs. A change to this issue's own wording (its Done-when or "
        "body text) is never a gap: judge the issue on its substance."
        f"{workflows_section(workdir)}"
        f"{brief_section('closer', {'verifier': 'name it and the fleet hands the item to the live verifier'})}"
        f"{status_line}{evidence_line}"
    )


_NAME_LINE = re.compile(r"^name:\s*(.+?)\s*$")


def workflows_section(workdir: Path) -> str:
    """The checkout's workflow files with their `name:`, for a `workflow_succeeded` wait. "" when it has none."""
    try:
        files = sorted(p for p in (Path(workdir) / ".github" / "workflows").iterdir() if p.suffix in (".yml", ".yaml"))
    except OSError:
        return ""
    lines = []
    for path in files:
        name = ""
        try:
            name = next((m.group(1).strip("'\"") for m in map(_NAME_LINE.match, path.read_text(errors="replace").splitlines())
                         if m), "")
        except OSError:
            pass
        lines.append(f"- `{path.name}`" + (f": {name}" if name else ""))
    if not lines:
        return ""
    return ("\n\nThis repo's workflow files, with their `name:` (a `workflow_succeeded` wait names one of these files, "
            "or a file of the repo the commit belongs to):\n" + "\n".join(lines))


class CloserRun:
    """What watching_closer() passes to the closer run inside it, and learns from it."""

    def __init__(self, timeout: int):
        self.timeout = timeout  # the run's wall-clock cap
        self.cause: str | None = None  # why the run ended without a verdict (no_verdict.CAUSES), None if it had one
        self.item: tuple[str, int] | None = None  # the item whose runs these are: the first one checked in the block


_WATCHED: ContextVar[CloserRun | None] = ContextVar("closer_run", default=None)


@contextlib.contextmanager
def watching_closer(timeout: int):
    """Yields the CloserRun of the closer run(s) made inside the block; the last one's end is what it holds."""
    watched = CloserRun(timeout)
    token = _WATCHED.set(watched)
    try:
        yield watched
    finally:
        _WATCHED.reset(token)


@contextlib.contextmanager
def _counted_by_watcher(repo_full_name: str, issue_number: int):
    """Yields the wall-clock cap of a closer run on this item that the enclosing watching_closer() block's caller
    counts and routes itself, else None. A run on another item made inside the block is not the caller's: it is
    hidden from the block."""
    watched = _WATCHED.get()
    me = (repo_full_name.lower(), issue_number)
    if watched is not None and watched.item in (None, me):
        watched.item = me
        yield watched.timeout
        return
    token = _WATCHED.set(None)
    try:
        yield None
    finally:
        _WATCHED.reset(token)


def run_closure_check(workdir: Path, brief: str, repo_full_name: str, timeout: int | None = None,
                      result: dict | None = None) -> tuple[str | None, str]:
    """Runs consumer/runner/ (closer) and bin/extract_verdict.py closure from ORCHESTRATOR_HOME,
    exactly as run_prosecution() in dispatch.py does for the prosecutor -- with the
    correct GH_TOKEN for repo_full_name's owner in its environment, plus read-only
    CloudWatch Logs/Metrics access when configured (agent_env_for) -- the closer's own
    bar is "you personally verified every item... not merely present", and some issues'
    own acceptance criteria live in a deployed instance's logs, not the checkout alone.
    Returns (token, full_text); `full_text` is always returned so a closure decision is
    never reduced to a bare token nobody can audit. `timeout` overrides the wall-clock cap (the
    repo's, or the watching_closer() block's); with no token, result["cause"] names why (one of
    no_verdict.CAUSES), and so does that block's CloserRun.
    """
    result = {} if result is None else result
    watched = _WATCHED.get() or CloserRun(agent_timeout_for(repo_full_name))
    watched.cause = None
    timeout = timeout or watched.timeout
    output_path = agent_output_path("closer")
    try:
        try:
            run = _run(
                [sys.executable, "-m", "consumer.runner", "closer", brief, str(output_path), str(workdir)],
                cwd=ORCHESTRATOR_HOME,
                env=agent_env_for(repo_full_name),
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as e:
            log(f"closure: closer {kill_reason(e, timeout)}")
            watched.cause = result["cause"] = no_verdict.cause_of_kill(e)
            return None, killed("closer", e)
        if run.returncode != 0 or not output_path.exists():
            watched.cause = result["cause"] = no_verdict.NO_OUTPUT
            return None, "(the closer produced no output at all)"

        full_text = read_result_text(output_path)

        extract = _run(
            ["python3", str(ORCHESTRATOR_HOME / "bin" / "extract_verdict.py"), "closure", str(output_path)],
            cwd=ORCHESTRATOR_HOME,
        )
        if extract.returncode != 0:
            watched.cause = result["cause"] = no_verdict.NO_VERDICT_LINE
            return None, full_text
        token = extract.stdout.strip()
        if token == "CLOSE" and not has_basis(full_text):  # refused by basis_gate(): nothing says what was observed
            full_text = f"{full_text}\n\n{BASIS_HEADING}\n- {NO_BASIS}"
        return token, full_text
    finally:
        cleanup(output_path.parent)


def post_issue_comment(repo_full_name: str, issue_number: int, body: str) -> bool:
    result = _run(
        ["gh", "issue", "comment", str(issue_number), "--repo", repo_full_name, "--body", body],
        env=env_for(repo_full_name),
    )
    return result.returncode == 0


def format_comment(token: str | None, full_text: str, note: str = "") -> str:
    """The closure verdict comment, always with the closer's full reasoning. `note` says what the fleet did with a
    verdict that is not CLOSE."""
    if token == "CLOSE":
        verdict_line = "Closure check: **CLOSE** -- closing this issue."
    elif token is not None:
        verdict_line = f"Closure check: **{token}** -- {note or 'left open.'}"
    else:
        verdict_line = "Closure check: **NONE** (no progress -- see reasoning below) -- staying open."
    return f"{verdict_line}\n\n{_details(full_text)}"


def _details(full_text: str) -> str:
    return (
        f"<details><summary>Full reasoning</summary>\n\n{full_text}\n\n</details>\n\n"
        f"(via {PRODUCT_NAME}'s closure check, ADR-0018 style: a fresh, independent read "
        "of the current checkout, not a review of any one PR's diff)"
    )


def format_requeue_comment(gaps: list[str], full_text: str, marker: str) -> str:
    items = "\n".join(f"- {g}" for g in gaps)
    return (
        f"Closure check: **NOT_CLOSE** -- confirmed gap(s), to be re-queued as work (`ready`). The gap list below is "
        f"handed to the implementer with its brief:\n\n{items}\n\n{marker}\n\n{_details(full_text)}"
    )


PENDING_COMMENT_MARKER = "no defect found; only waiting on:"
PENDING_WAIT_NOTE = ("This issue waits on them. Once they are met the closer runs again, or code closes it if nothing "
                     "else has changed.")


def format_pending_comment(token: str, pending: list[tuple[str, str]], full_text: str) -> str:
    items = "\n".join(f"- {item} -- waits on: {waits_on}" for item, waits_on in pending)
    unparsed = extract_pending_unparsed(full_text)
    if unparsed:
        items += ("\n\nNot parsed (not in the `- <item> -- waits on: <target>` form, so not recorded as a condition):\n"
                  + "\n".join(f"> {u}" for u in unparsed))
    return (
        f"Closure check: **{token}** -- {PENDING_COMMENT_MARKER}\n\n{items}\n\n"
        f"{PENDING_WAIT_NOTE}\n\n"
        f"<details><summary>Full reasoning</summary>\n\n{full_text}\n\n</details>"
    )


_PENDING_ITEM_RE = re.compile(r"^- (.+?) -- waits on: .*$")


def fetch_pending_items(repo_full_name: str, issue_number: int):
    """Item texts of the issue's most recent closer `### Pending` comment (empty when there is none). Used when the
    wait has cleared: those items are what the verifier must observe. COULD_NOT_READ when the comments could not be
    read: never "no items" (the item would go to needs-human with nothing having looked)."""
    try:
        comments = fetch_raw_comments(repo_full_name, issue_number)
    except Exception:  # noqa: BLE001
        return COULD_NOT_READ
    if comments is None:
        return COULD_NOT_READ
    for c in reversed(trusted_comments(comments)):
        body = c.get("body") or ""
        if PENDING_COMMENT_MARKER in body:
            items = []
            for line in body.splitlines():
                m = _PENDING_ITEM_RE.match(line.strip())
                if m:
                    items.append(m.group(1).strip())
            return items
    return []


def resolve_pending_suffix(repo_full_name: str, suffix: str) -> str | None:
    """Resolves a pending target suffix (`#N`, `repo#N`, `owner/repo#N`) to a canonical
    `owner/repo#N`, or None (text only, no link) when the repo is unknown or ambiguous."""
    from consumer.epic import resolve_pending_repo

    repo_part, _, number = suffix.rpartition("#")
    if not repo_part:
        return f"{repo_full_name}#{number}"
    resolved = resolve_pending_repo(repo_full_name, repo_part)
    return f"{resolved}#{number}" if resolved else None


def parse_pending_check(waits_on: str) -> tuple[str, tuple[str, ...]] | None:
    """`primitive(arg, arg)` (optionally `check(...)`-wrapped or backticked) naming a primitive listed under
    check_primitives in fleet-bounds.yml and defined in consumer/checks.py; None for free text."""
    from consumer import bounds, checks as checks_module

    m = re.fullmatch(r"(?:check\()?(\w+)(?:\(([^()]*)\)|,\s*([^()]*))\)?", waits_on.strip().strip("`").strip())
    if not m:
        return None
    name, rest = m.group(1), m.group(2) if m.group(2) is not None else (m.group(3) or "")
    if name.startswith("_") or not callable(getattr(checks_module, name, None)) \
            or not bounds.is_allowed("check_primitives", name):
        return None
    return name, tuple(a.strip() for a in rest.split(",") if a.strip())


def correct_workflow_repo(subject_repo: str, check: tuple[str, tuple[str, ...]]) -> tuple[str, tuple[str, ...]]:
    """A `workflow_succeeded(repo, workflow, sha)` names the repo that has both the commit and the workflow (the
    subject repo first, then the enabled repos) when `repo` does not have the commit, and the full sha: the runs
    endpoint matches `head_sha` only in full, so a short sha is never met. A closer can name the repo the issue
    body was filed from for another repo's own deploy.yml at that repo's commit. Anything else is returned as it is."""
    from consumer import checks as checks_module
    from consumer.repos import load_enabled_repos

    primitive, args = check
    if primitive != "workflow_succeeded" or len(args) != 3:
        return check
    full = _full_sha(args[0], args[2])
    if full:
        return primitive, (args[0], args[1], full)
    if full is None:
        return check
    for repo in dict.fromkeys([subject_repo, *sorted(load_enabled_repos())]):
        if repo.lower() == args[0].lower():
            continue
        full = _full_sha(repo, args[2])
        if full and checks_module.workflow_lookup(repo, args[1])[0] == "ok":
            log(f"closure: {subject_repo}: workflow_succeeded names {args[0]}, but {args[2][:10]} is a {repo} commit")
            return primitive, (repo, args[1], full)
    return check


_WORD = re.compile(r"[a-z0-9]+")


def _words(*texts: str) -> set[str]:
    return {w for t in texts for w in _WORD.findall(re.sub(r"\.ya?ml$", "", t.lower()))}


def correct_workflow_name(check: tuple[str, tuple[str, ...]], text: str) -> tuple[str, tuple[str, ...]]:
    """A `workflow_succeeded(repo, workflow, sha)` naming a workflow the repo does not have names the one it does,
    matched by file name and `name:`: the repo's workflows whose file or `name:` carries every word of the named one,
    narrowed to those with a run at `sha`, then to those whose `name:` the closer's `text` mentions. A closer can name
    `deploy.yml` where the repo has `deploy-app.yml` ("Deploy Application", the
    run it saw queued), and the refused wait went to the owner. No single match: returned as it is (the wait is
    refused, the closer is told once, then the item goes to `needs-human`)."""
    from consumer import checks as checks_module

    primitive, args = check
    if primitive != "workflow_succeeded" or len(args) != 3:
        return check
    repo, named, sha = args
    try:
        if checks_module.workflow_lookup(repo, named)[0] != "missing":
            return check
        candidates = [(f, n) for f, n in checks_module.list_workflows(repo) or []
                      if _words(named) and _words(named) <= _words(f, n)]
        said = text.lower()
        ran = None
        for narrow in ("ran", "said"):
            if len(candidates) <= 1:
                break
            if narrow == "ran":
                ran = checks_module.workflows_run_at(repo, sha)
                kept = [c for c in candidates if ran is not None and c[0] in ran]
            else:
                kept = [c for c in candidates if c[1] and c[1].lower() in said]
            candidates = kept or candidates
    except Exception as e:  # noqa: BLE001 -- unresolved: the wait is refused as it would have been
        log(f"closure: could not resolve workflow {named!r} of {repo}: {e!r}")
        return check
    if len(candidates) != 1:
        return check
    log(f"closure: {repo}: workflow {named!r} does not exist; matched {candidates[0][0]!r} ({candidates[0][1]})")
    return primitive, (repo, candidates[0][0], sha)


def _split_delegated(repo_full_name: str, issue_number: int, pending: list[tuple[str, str]]):
    """(kept, delegated): a pending item whose target already waits on this issue cannot be met before this issue is,
    so it is that target's to verify, not a wait (two issues waiting on each other would be a cycle).
    `delegated` is [(item, owner/repo#N)]."""
    from consumer import waiting

    kept, delegated = [], []
    for item, waits_on in pending:
        suffix = pending_issue_target(waits_on)
        ref = resolve_pending_suffix(repo_full_name, suffix) if suffix is not None else None
        target = waiting.resolve_target(repo_full_name, ref) if ref else None
        if target is not None and waiting.reaches(target, (repo_full_name, issue_number)):
            delegated.append((item, ref))
        else:
            kept.append((item, waits_on))
    return kept, delegated


CLOSURE_NOT_READ = "could not read the issue or its default branch -- closure check not run"


def recheck_closure(repo_full_name: str, issue_number: int, *, trigger: str | None = None) -> str:
    """Runs the closure check again against the issue as it is now (a released closer wait, an owner reply)."""
    from consumer.escalate import _default_branch

    issue = fetch_issue(repo_full_name, issue_number)
    branch = _default_branch(repo_full_name)
    if issue is None or not branch:
        return CLOSURE_NOT_READ
    return check_issue_closure(repo_full_name, issue_number, issue.get("title", ""), issue.get("body", ""), branch,
                               trigger=trigger)


def live_instance_gate(issue_body: str, repo_full_name: str) -> list | None:
    """ADR-0020 rule 4: the unmoved live instances (InstanceResults) blocking a CLOSE, or None
    when there is no `### Live instances` section or every instance has moved."""
    from consumer.live_instances import check_live_instances

    unmoved = [r for r in check_live_instances(issue_body, repo_full_name) if not r.moved]
    return unmoved or None


def gate_summary(unmoved: list) -> str:
    lines = "\n".join(f"- {r.instance.ref} ({r.instance.prediction}): {r.detail}" for r in unmoved)
    return f"The closer's verdict was CLOSE, but these live instances have not moved yet:\n{lines}"


_OWNER_REOPEN_RE = re.compile(
    r"\b(not\s+done|isn'?t\s+done|is\s+not\s+done|not\s+(?:yet\s+)?(?:fixed|resolved|complete[d]?)|"
    r"re-?queue|re-?open|still\s+(?:broken|live|failing|reproduces?))\b", re.IGNORECASE)


def owner_blocks_close(repo_full_name: str, issue_number: int) -> str | None:
    """An owner "not done" / "re-queue" comment newer than the fleet's last comment on the issue
    blocks an automatic CLOSE (an issue was once closed one minute after one). Returns
    the blocking comment's text, or None. COULD_NOT_READ when the comments could not be read: never "no block", which
    let the closer close over an owner's comment it had not read. Never raises."""
    from consumer.owner_comments import fetch_raw_comments, fleet_bot_login, is_fleet_comment, is_owner_comment

    try:
        comments = fetch_raw_comments(repo_full_name, issue_number)
        if comments is None:
            return COULD_NOT_READ
        bot = fleet_bot_login(repo_full_name)
        last_fleet = max((c.get("createdAt") or "" for c in comments if is_fleet_comment(c, bot)), default="")
        newest = None
        for c in comments:
            if (c.get("createdAt") or "") > last_fleet and is_owner_comment(c, bot) \
                    and _OWNER_REOPEN_RE.search(c.get("body") or ""):
                newest = c
        if newest is None:
            return None
        return f"@{(newest.get('author') or {}).get('login')} ({newest.get('createdAt')}): {(newest.get('body') or '').strip()}"
    except Exception:  # noqa: BLE001
        return COULD_NOT_READ


def record_gate(token: str | None, full_text: str, extra_evidence: str) -> tuple[str | None, str]:
    """A CLOSE the verification record in `extra_evidence` does not allow: a `[fail]` is always a gap (NOT_CLOSE,
    listed under `### Gaps`); an `[unverifiable]` item (tried, not observed) or an `[unjudgeable]` one with no quoted
    evidence in the closer's result is UNVERIFIED. Any other verdict, or no record, is returned as it is."""
    record = record_in(extra_evidence) if token == "CLOSE" else None
    if record is None:
        return token, full_text
    failed = [r for r in record.results if r.status == FAIL]
    if failed:
        gaps = "\n".join(f"- Live check failed: {r.item} -- {r.evidence or 'recorded `[fail]`'}" for r in failed)
        return "NOT_CLOSE", ("The closer's verdict was CLOSE, but the verification record has a `[fail]`, which is "
                             f"always a gap.\n\n{full_text}\n\n### Gaps\n{gaps}")
    unmet = [f"- [unverifiable] {r.item}" for r in record.results if r.status == UNVERIFIABLE]
    unmet += [f"- [unjudgeable] {item}" for item in unquoted_items(record, full_text)]
    if not unmet:
        return token, full_text
    return "UNVERIFIED", ("The closer's verdict was CLOSE, but these items are not met: an `[unverifiable]` one was "
                          "not observed, and an `[unjudgeable]` one needs the closer's quoted evidence under "
                          f"`{OWN_EVIDENCE_HEADING}`.\n\n" + "\n".join(unmet) + f"\n\n{full_text}")


NO_BASIS = "every item -- unobserved: the closer recorded no basis"


def basis_gate(token: str | None, full_text: str, delegated: list[str] | None = None) -> tuple[str | None, str]:
    """A CLOSE whose `### Verification basis` lists an item that was not verified (read from the PR's own claims, or
    not observed) is UNVERIFIED. Any other verdict is returned as it is.

    `delegated` is given for the CLOSE made of Pending items left to other items: only those items are settled, and a
    block is required whatever the closer's own verdict was."""
    if token != "CLOSE":
        return token, full_text
    unproven = extract_unproven(full_text)
    if delegated is not None:
        settled = {item_key(i) for i in delegated}
        unproven = [u for u in unproven if basis_item(u) not in settled] if has_basis(full_text) else [NO_BASIS]
    if not unproven:
        return token, full_text
    listed = "\n".join(f"- {u}" for u in unproven)
    why = ("The closer's verdict was CLOSE, but these items" if delegated is None else
           "The Pending items are left to items that wait on this issue, but these other items")
    return "UNVERIFIED", f"{why} rest on the PR's claims or could not be observed:\n\n{listed}\n\n{full_text}"


_OWNER_REMAINDER_RE = re.compile(r"^- (.+) -- waits on: owner action$", re.MULTILINE)


def unanswered_owner_scope(repo_full_name: str, issue_number: int):
    """The fleet's records on this issue of owner-only remaining scope (a SURVIVES-INCOMPLETE PR's, which files no
    issue: prosecutor_remaining_scope.record_pending()) that neither an owner has answered since (owner_answer.py) nor
    another open item carries. Closing would leave that decision only in a closed issue's comments. COULD_NOT_READ when the
    comments or the open issues could not be read: never "nothing outstanding"."""
    from consumer.owner_answer import answered_at
    from consumer.owner_comments import fetch_raw_comments, fleet_bot_login, trusted_comments
    from consumer.prosecutor_remaining_scope import PENDING_MARKER_RE, find_existing_fork

    try:
        comments = fetch_raw_comments(repo_full_name, issue_number)
        bot = fleet_bot_login(repo_full_name)
    except Exception:  # noqa: BLE001 -- no token for the owner, gh not runnable
        return COULD_NOT_READ
    if comments is None:
        return COULD_NOT_READ
    answered = answered_at(comments, bot)
    outstanding: list[str] = []
    for c in trusted_comments(comments, bot_login=bot):
        body = c.get("body") or ""
        marker, item = PENDING_MARKER_RE.search(body), _OWNER_REMAINDER_RE.search(body)
        if not (marker and item) or answered > (c.get("createdAt") or ""):
            continue
        carrier = find_existing_fork(repo_full_name, item.group(1), marker.group(1))
        if carrier is COULD_NOT_READ:
            return COULD_NOT_READ
        if carrier is None or carrier == issue_number:
            outstanding.append(f"{item.group(1)}\n\n{body[item.end():].strip()}")
    return outstanding


def with_fleet_record(repo_full_name: str, issue_number: int, issue_body: str, extra_evidence: str) -> str:
    """In the fleet's own repo, `extra_evidence` with a self-verification record of the issue's live items as they
    stand now, when it carries no record: every closure check there (a timed re-check too) has the fleet's own
    judgement. Unchanged elsewhere, or when no record can be made. Never raises."""
    from consumer import self_verify  # lazy: only the fleet's own repo needs it

    if RECORD_MARKER in (extra_evidence or "") or not self_verify.is_fleet_repo(repo_full_name):
        return extra_evidence
    try:
        found = self_verify.current_record(repo_full_name, issue_number, issue_body)
    except Exception as e:  # noqa: BLE001
        log(f"closure: self-verification record unavailable: {e!r}")
        return extra_evidence
    if found is None:
        return extra_evidence
    return f"{extra_evidence}\n\n{found[1]}" if extra_evidence else found[1]


def verifier_ran(repo_full_name: str, extra_evidence: str) -> bool:
    """True when `extra_evidence` carries a verification record that stands for a verifier run. In the fleet's own
    repo a record holding `[unjudgeable]` entries does not: it is self-verification (with_fleet_record()), and no
    verifier agent has looked at those items. Only self-verification writes that status there (verify.run_verifier())."""
    from consumer import self_verify  # lazy: only the fleet's own repo needs it

    if RECORD_MARKER not in (extra_evidence or ""):
        return False
    record = record_in(extra_evidence)
    if record is None or not self_verify.is_fleet_repo(repo_full_name):
        return True
    return all(r.status != UNJUDGEABLE for r in record.results)


class _WaitRefused(Exception):
    """The closer's pending wait could not be recorded; the closer runs once more with the reason."""


def check_issue_closure(repo_full_name: str, issue_number: int, issue_title: str, issue_body: str, default_branch: str, extra_evidence: str = "", quiet: bool = False,
                        *, trigger: str | None = None, verdict: list[str] | None = None) -> str:
    """_closure_check(); a pending wait the fleet cannot record goes back to the closer once, with the reason, rather
    than to the owner. A second refusal routes as any refused wait does. A fleet fault is held for the owner: no
    closer runs on it. `trigger` (one of run_item.TRIGGERS) is recorded on each closer run. A closer run that reaches a
    verdict adds its token to `verdict`."""
    from consumer import capability_gap  # lazy

    held = capability_gap.held_for_owner(repo_full_name, issue_number, issue_title, issue_body, "closure check")
    if held:
        return held
    args = (repo_full_name, issue_number, issue_title, issue_body, default_branch, extra_evidence, quiet)
    try:
        return _closure_check(*args, trigger=trigger, verdict=verdict)
    except _WaitRefused as refused:
        return _closure_check(*args, wait_refusal=str(refused), trigger=trigger, verdict=verdict)


def _closure_check(repo_full_name: str, issue_number: int, issue_title: str, issue_body: str, default_branch: str, extra_evidence: str = "", quiet: bool = False, wait_refusal: str = "",
                   trigger: str | None = None, verdict: list[str] | None = None) -> str:
    """The whole pipeline for one issue: checkout the current default branch, run the
    closer, always comment with full reasoning, close only on a clean CLOSE verdict.

    UNVERIFIED is handled distinctly from NOT_CLOSE (and from no-verdict/None): it means
    the closer could not determine either way, not that it found a real defect. Neither is
    the owner's: what the fleet could not verify goes to the live verifier,
    a wait or `needs-human` (_cannot_verify(), _not_close()).

    Returns a short outcome string for the caller to log -- mirrors consumer/decide.py's
    own return-a-string-not-just-act shape, and, like that module, reports what actually
    happened (checking the transition and label return values) rather than assuming
    the gh call succeeded.

    `quiet` is the check of an owner-only item (owner_only.hold()), which nobody has claimed is done. There
    NOT_CLOSE/UNVERIFIED/no verdict is the ordinary outcome, so only a clean CLOSE acts and anything else leaves the
    issue untouched and silent. Every caller with evidence the issue is done -- triage LOOKS_DONE, implementer
    ALREADY_DONE, a merge, the verifier -- runs the full pipeline: a closer that cannot confirm then waits, verifies
    live or re-queues, rather than staying silent or asking the owner.
    """
    try:
        view = current_issue_view(repo_full_name, issue_number)
    except RuntimeError:  # no token for the owner: not "closed"; the checkout below needs one and says so
        view = None
    if view is not None and view[0]:  # nothing to judge: no agent, no comment
        return "the issue is closed: closure check not run"
    workdir = checkout_pr(repo_full_name, default_branch)
    write_dispatch_status(workdir, repo_full_name, issue_number, "checking if secretly done" if quiet else "closing")
    try:
        install_status = install_dependencies(workdir, env_for(repo_full_name), repo_full_name=repo_full_name,
                                              number=issue_number)
        owner = owner_input(Item(repo_full_name, issue_number))
        owner_comments_text = owner.section()
        extra_evidence = with_fleet_record(repo_full_name, issue_number, issue_body, extra_evidence)
        evidence = fleet_evidence_for(issue_title, issue_body) + default_branch_ci_evidence(
            repo_full_name, default_branch, f"{issue_title}\n{issue_body}\n{extra_evidence}")
        brief = build_closure_brief(issue_title, issue_body, workdir, install_status, extra_evidence, owner_comments_text,
                                    evidence, repo_full_name=repo_full_name, wait_refusal=wait_refusal,
                                    open_milestones=_open_milestones(repo_full_name, issue_number))
        with _counted_by_watcher(repo_full_name, issue_number) as caller_cap, run_item.triggered_by(trigger), \
                run_journal.closing(lambda: _is_epic(repo_full_name, issue_number)):  # an epic's completion check
            settled = no_verdict.settle(
                Item(repo_full_name, issue_number), "closer",
                no_verdict.input_key(issue_title, issue_body, owner.inputs()),
                lambda timeout, result: run_closure_check(workdir, brief, repo_full_name, timeout=timeout, result=result),
                resume=no_verdict.RESUME_INTAKE if quiet else no_verdict.RESUME_CLOSER, counted_by_caller=caller_cap)
        token, full_text = settled.value
        if settled.waiting:
            if not quiet and no_verdict.ALREADY_HELD not in settled.waiting:  # said when the wait was recorded
                post_issue_comment(repo_full_name, issue_number, format_comment(token, f"{full_text}\n\n{settled.waiting}"))
            return settled.waiting
        if verdict is not None and token is not None:
            verdict.append(token)
        said = token
        token, full_text = record_gate(token, full_text, extra_evidence)
        token, full_text = basis_gate(token, full_text)
        gated = token != said
        if quiet:
            if token != "CLOSE":
                return f"{token if token is not None else 'NONE'}: left untouched"
            if live_instance_gate(issue_body, repo_full_name) is not None:
                return "CLOSE: live instances not moved, left untouched"
            if owner_blocks_close(repo_full_name, issue_number) is not None:
                return "CLOSE: owner 'not done' comment newer than the last fleet action, left untouched"

        in_repo_work = extract_in_repo_work(full_text) if token in ("UNVERIFIED", "NOT_CLOSE") else None
        if token == "NOT_CLOSE" and not in_repo_work and not gated:  # a recorded `[fail]` is always a gap
            # A gap that is only about the closer's own inability to run/observe a check is a
            # verification limit, not a repo defect: route as UNVERIFIED (a DECISION), never to the implementer.
            listed = extract_gaps(full_text)
            if listed and all(is_verification_limit(g) for g in listed):
                token = "UNVERIFIED"
        predates = False
        if token == "NOT_CLOSE" and not in_repo_work:
            # A live `[fail]` recorded before the fix reached dev says nothing about the fix: unverified, and the
            # timed re-check runs the verifier again.
            from consumer.fail_predates_deploy import has_live_fail, predates_deploy
            from consumer.live_done_when import is_live_item

            listed = extract_gaps(full_text) or []
            if has_live_fail(extra_evidence) and all(is_live_item(gap_text) for gap_text in listed):
                why = predates_deploy(repo_full_name, issue_number, default_branch)
                if why is COULD_NOT_READ:  # not "does not predate": a verdict that may be about the old deploy would stand
                    from consumer import pool

                    pool.defer(f"{repo_full_name}#{issue_number}: its recorded fail and the fix's deploy could not be "
                               "read", pool.RecordUnread)
                if why:
                    token, predates = "UNVERIFIED", True
                    full_text = f"Counted as unverified, not as a failure: {why}.\n\n{full_text}"
        if token == "UNVERIFIED" and not in_repo_work and not predates and not gated:
            # The closer reports the issue's own work as not done: a gap for the implementer, as its instructions say
            # (routing it to `needs-human` would be wrong).
            undone = _undone_in_repo_work(full_text)
            if undone:
                token, in_repo_work = "NOT_CLOSE", undone
        if token in ("UNVERIFIED", "NOT_CLOSE"):
            from consumer.dev_dispatch import parse_blocks

            dispatches = parse_blocks(full_text)
            if dispatches:
                return _route_dev_dispatch(repo_full_name, issue_number, issue_title, issue_body, default_branch,
                                           full_text, extra_evidence, dispatches)
        delegated = []
        pending = None if in_repo_work else (extract_pending(full_text) if token in ("UNVERIFIED", "NOT_CLOSE") else None)
        if pending:
            pending, delegated = _split_delegated(repo_full_name, issue_number, pending)
            if delegated:
                full_text = (f"Pending item(s) left to {', '.join(t for _, t in delegated)}, which wait(s) on this issue "
                             "and verifies them in its own done-when; waiting on it here would be a deadlock:\n"
                             + "\n".join(f"- {i}" for i, _ in delegated) + f"\n\n{full_text}")
                if not (pending or extract_gaps(full_text) or extract_pending_unparsed(full_text)):  # only the target's items left
                    token, full_text = record_gate("CLOSE", full_text, extra_evidence)
                    token, full_text = basis_gate(token, full_text, delegated=[i for i, _ in delegated])
                    gated = gated or token != "CLOSE"
                    pending = None
        if token == "CLOSE":
            gate = live_instance_gate(issue_body, repo_full_name)
            if gate is not None and any(r.unread for r in gate):  # never a fabricated "has not moved" gap
                from consumer import pool

                pool.defer(f"{repo_full_name}#{issue_number}: a live instance could not be read before a CLOSE",
                           pool.RecordUnread)
            if gate is not None:
                token = "NOT_CLOSE"
                full_text = f"{gate_summary(gate)}\n\n{full_text}"
                if all(r.instance.prediction == CLOSES for r in gate):
                    pending = [(f"live instance {r.instance.ref} ({r.detail})", r.instance.ref) for r in gate]
                else:
                    in_repo_work = [f"live instance {r.instance.ref} has not moved as predicted ({r.instance.prediction}): {r.detail}" for r in gate]
        if token == "CLOSE":
            blocking = owner_blocks_close(repo_full_name, issue_number)
            if blocking is COULD_NOT_READ:  # never closed over an owner comment it could not read, nor re-queued
                from consumer import pool

                pool.defer(f"{repo_full_name}#{issue_number}: its comments could not be read before a CLOSE",
                           pool.RecordUnread)
            if blocking is not None:
                token = "NOT_CLOSE"
                full_text = ("The closer's verdict was CLOSE, but the owner commented that this is not done "
                             f"after the last fleet action, so it is not closed automatically:\n\n{blocking}\n\n{full_text}")
        if token == "CLOSE":
            owed = unanswered_owner_scope(repo_full_name, issue_number)
            if owed is COULD_NOT_READ:
                from consumer import pool

                pool.defer(f"{repo_full_name}#{issue_number}: its owner-only remaining scope could not be read before "
                           "a CLOSE", pool.RecordUnread)
            if owed:
                if quiet:
                    return "CLOSE: owner-only remaining scope unanswered, left untouched"
                return _hold_for_owner(repo_full_name, issue_number, owed, full_text)
        met_items: list[str] = []
        if pending:
            # Only waiting, no defect: a recorded wait (waiting.wait_on). An issue/PR is an item(...) condition, something a check
            # primitive observes is a check(...) condition; otherwise it is a DECISION.
            from consumer import waiting
            from consumer.waiting import CLOSER_PENDING_REASON

            targets, checks = [], []
            for _item, waits_on in pending:
                suffix = pending_issue_target(waits_on)
                if suffix is not None:
                    suffix = resolve_pending_suffix(repo_full_name, suffix)
                    if suffix is not None:
                        if waiting.is_met(waiting.resolve_target(repo_full_name, suffix), repo_full_name):
                            met_items.append(_item)  # already met: its item is for the verifier to observe
                        else:
                            targets.append(suffix)
                    continue
                check = parse_pending_check(waits_on)
                if check is not None:
                    checks.append(correct_workflow_name(correct_workflow_repo(repo_full_name, check),
                                                        f"{_item}\n{full_text}"))
            subject = Item(repo_full_name, issue_number)
            if targets or checks:
                refusals: list[str] = []
                recorded = waiting.wait_on(subject, targets, CLOSER_PENDING_REASON, checks=checks,
                                           on_refusal=refusals.append)
                if not recorded and refusals:
                    if not wait_refusal:
                        raise _WaitRefused(refusals[0])
                    # Refused again after its hand-back: the fleet's failure, needs-human with no options.
                    _fleet_step_failed(repo_full_name, issue_number, token,
                                       f"the closer's pending wait cannot be recorded: {refusals[0]}", full_text)
                    return f"{token}: pending wait refused again ({refusals[0]}), needs-human"
                if not recorded:  # deferred (a record could not be read or written): the closer runs again later
                    retry = waiting.wait_until(subject, CLOSER_PENDING_REASON) or waiting.hold_spent_timed_wait(subject)
                    then = "a timed re-check runs the closer again" if retry else "no re-check could be set"
                    post_issue_comment(repo_full_name, issue_number, format_comment(
                        token, full_text, note=f"the wait the pending items name could not be recorded; {then}."))
                    return f"{token}: pending wait not recorded, {then}"
                comment = format_pending_comment(token, pending, full_text)
                if post_issue_comment(repo_full_name, issue_number, comment) and token == said and not delegated:
                    from consumer import close_by_code  # lazy: it imports this module

                    close_by_code.record(subject, workdir, no_verdict.input_key(issue_title, issue_body, owner.inputs()),
                                         pending, targets, checks, full_text, comment, extra_evidence)
                names = targets + [f"{p}({', '.join(a)})" for p, a in checks]
                return f"{token}: pending ({len(pending)} item(s)), waiting on {', '.join(names)}"
            if len(met_items) == len(pending):
                # Every target is already met: the items are what the verifier must now observe.
                token = "UNVERIFIED"
                pending = None
            else:
                return _cannot_verify(repo_full_name, issue_number, issue_title, issue_body, default_branch, "UNVERIFIED",
                                      full_text, extra_evidence, "the closer's pending wait names nothing the fleet can observe",
                                      pending_items=pending)

        owner_choices = extract_owner_choices(full_text) if token == "UNVERIFIED" and not in_repo_work else []
        if owner_choices and not pending:
            # Every observable precondition is met (a wait, if any, was recorded above and returned): what is left is a
            # reserved owner choice, a DECISION (ADR-0020 A1.4) rather than a verifier run or a timed re-check.
            from consumer import escalate

            listed = "\n".join(f"- {c}" for c in owner_choices)
            result = escalate.decide(
                Item(repo_full_name, issue_number), reserved=f"The closer's remaining preconditions need the owner:\n{listed}",
                fallback_comment=("Closure check: **UNVERIFIED** -- what is left is a choice only the owner can make:\n\n"
                                  f"{listed}\n\nReply on this issue to approve or decline.\n\n{_details(full_text)}"))
            return f"UNVERIFIED: needs the owner's decision ({len(owner_choices)} item(s)); {result.describe()}"

        verifier_run: dict = {}  # the live verifier's run below, if it ran
        if token == "UNVERIFIED" and not in_repo_work and not verifier_ran(repo_full_name, extra_evidence):
            # Live items the closer could not observe: the fleet owns execution, so hand
            # to the verifier lane instead of parking. Skipped when this call already
            # carries a verifier's record (verifier -> closer handoff), avoiding a loop.
            from consumer.live_done_when import classify_issue_body, live_lines
            cls = classify_issue_body(issue_body)
            # A cleared closer `### Pending` wait leaves UNVERIFIED with the pending items
            # (recorded in the earlier comment, not the body) still to observe live.
            cleared = [] if (cls.live_items or cls.post_merge_items) else (met_items or fetch_pending_items(repo_full_name, issue_number))
            if cleared is COULD_NOT_READ:
                from consumer import pool

                pool.defer(f"{repo_full_name}#{issue_number}: its Pending items could not be read", pool.RecordUnread)
            if not (cls.live_items or cls.post_merge_items or cleared):
                # No Done-when item parsed (a format the parser does not know): the verifier still gets the issue's own
                # live asks, else the closer's own account of what it could not observe, rather than the item going
                # straight to needs-human with nothing having looked.
                cleared = list(live_lines(issue_body) or live_lines(full_text))
            if cls.live_items or cls.post_merge_items or cleared:
                from consumer.verify import verify_live_issue
                verified = verify_live_issue(repo_full_name, issue_number, issue_title, issue_body, default_branch,
                                             extra_evidence=full_text, fallback_items=cleared, result=verifier_run)
                if not verified.startswith("NONE"):
                    return f"UNVERIFIED: dispatched verifier -- {verified}"
                verifier_run["outcome"] = verified

        if token == "UNVERIFIED" and not in_repo_work:
            return _cannot_verify(repo_full_name, issue_number, issue_title, issue_body, default_branch, token, full_text,
                                  extra_evidence, "the closer could not verify the outcome", verifier_run)

        if token == "NOT_CLOSE":
            # Work the closer found missing that belongs in ANOTHER repo (its `### Out-of-scope blocker` blocks): filed
            # there, and this issue waits on it. A verifier can find a defect whose fix is not in this repo.
            from consumer.cross_repo import parse_elsewhere_blocks

            elsewhere = [b for b in parse_elsewhere_blocks(full_text) if b[0].lower() != repo_full_name.lower()]
            if elsewhere:
                return _route_elsewhere(repo_full_name, issue_number, issue_title, issue_body, default_branch,
                                        full_text, extra_evidence, elsewhere)

        # In-repo pending work is a gap an implementer can act on: same re-queue-as-ready
        # path as a confirmed gap list.
        gaps = in_repo_work or (extract_gaps(full_text) if token == "NOT_CLOSE" else None)
        if gaps and not in_repo_work and not gated:
            gaps = [g for g in gaps if not is_verification_limit(g)] or None
        # A gap found on the live system is implementer work like any other: a live `[fail]` is usually a defect in
        # this repo's code (a feature timing out on dev, a missing
        # button). Parking every gap of a live-only issue as "not implementer work" sent real
        # defects to the owner. A gap that genuinely is provisioning comes back from the
        # implementer as COULD_NOT_COMPLETE, which routes to needs-human with its own reason.
        if gaps and _is_epic_or_defer(repo_full_name, issue_number):
            # An epic's own criteria not met yet: the gap is a new milestone the epic waits on, never `ready` (the
            # implementer works milestones, not epics).
            from consumer.epic import file_gap_milestone

            milestones = _open_milestones(repo_full_name, issue_number)
            kept = [g for g in gaps if _covering_milestone(g, milestones) is None]
            if not kept:
                return (f"NOT_CLOSE: {len(gaps)} gap(s) covered by open milestone(s) of this epic, none filed")
            gaps = kept
            body = ("The closer checked this epic's own criteria after its milestones closed and found these gaps:\n\n"
                    + "\n".join(f"- {g}" for g in gaps)
                    + f"\n\n<details><summary>The closer's reasoning</summary>\n\n{full_text}\n\n</details>")
            title = f"Epic #{issue_number} gap: {gaps[0]}"
            title = title if len(title) <= 100 else title[:97].rstrip() + "..."
            return f"NOT_CLOSE: {len(gaps)} gap(s), " + file_gap_milestone(
                repo_full_name, issue_number, title, body, "The closer's check of this epic's own criteria")
        if gaps:
            # A confirmed gap in the fleet's own delivery is WORK: re-queue it, handing the
            # gap list to the implementer. A gap that never closes is bounded by consumer/budget.py.
            # The gap list is posted BEFORE `ready` is written: `ready` is claimed at once, and a claim that finds no
            # gap list re-triages the issue, whose closer finds the same gaps and re-queues it again -- the implementer
            # never ran.
            marker = format_marker(gaps)
            if not post_issue_comment(repo_full_name, issue_number, format_requeue_comment(gaps, full_text, marker)):
                return _fleet_step_failed(repo_full_name, issue_number, "NOT_CLOSE",
                                          "the closer's gap list could not be posted, so it was not re-queued", full_text)
            if not apply_route("closer", "GAPS", repo_full_name, issue_number):
                return _fleet_step_failed(repo_full_name, issue_number, "NOT_CLOSE",
                                          "the closer's gaps could not be re-queued: the `ready` label failed", full_text)
            return f"NOT_CLOSE: {len(gaps)} gap(s), re-queued as ready, left open"

        if token == "NOT_CLOSE":
            # Not done, with no gap list for the implementer: never a silent unlabelled leftover, and never the
            # owner's.
            return _not_close(repo_full_name, issue_number, issue_title, issue_body, default_branch, full_text,
                              extra_evidence, "the closer found the issue not done, with no gap list")

        post_issue_comment(repo_full_name, issue_number, format_comment(token, full_text))

        if token != "CLOSE":
            return f"{token if token is not None else 'NONE'}: left open"

        if not apply_route("closer", "CLOSE", repo_full_name, issue_number):
            return "CLOSE: verdict reached but gh issue close FAILED, left open"
        labelled = apply_label(repo_full_name, issue_number, "closed-by-fleet")
        outcome = f"CLOSE: closed{'  (label FAILED)' if not labelled else ', labelled closed-by-fleet'}"

        # An epic this was a milestone of is advanced by the close itself: apply_route() -> transition(CLOSED)
        # re-checks every item whose record names it (consumer/waiting.py).
        return outcome
    finally:
        cleanup(workdir)


def _hold_for_owner(repo_full_name: str, issue_number: int, owed: list[str], full_text: str) -> str:
    """The issue stays open at `needs-human` as the owner-decision item for its owner-only remaining scope."""
    from consumer import escalate

    listed = "\n\n".join(f"- {o}" for o in owed)
    note = ("not closed: the delivering PR left owner-only remaining scope, which no open item carries and the owner "
            "has not answered. To answer, pick an option of the proposal or state the decision (e.g. `approved`, "
            "`declined`, `not needed`); a bump or a question is not an answer.")
    post_issue_comment(repo_full_name, issue_number, format_comment("UNVERIFIED", full_text, note=note))
    result = escalate.decide(
        Item(repo_full_name, issue_number), reserved=f"Owner-only remaining scope of this issue:\n\n{listed}",
        fallback_comment=f"This issue stays open: what is left is the owner's.\n\n{listed}\n\nReply on this issue "
                         "with your decision.")
    return f"UNVERIFIED: owner-only remaining scope unanswered; {result.describe()}"


def _open_milestones(repo_full_name: str, issue_number: int) -> list[tuple[str, str, str]]:
    """(ref, title, body) of each recorded milestone of an epic that is not met yet (a no-verdict gap it waits on is
    no milestone). [] for a non-epic, or on any failure."""
    try:
        if not _is_epic(repo_full_name, issue_number):
            return []
        from consumer import waiting

        _, rec = waiting.find_record(Item(repo_full_name, issue_number))
        rec = waiting.as_unknown(rec) or {}
        gaps = no_verdict.gap_targets(rec)
        out = []
        for target in rec.get("targets", []):
            if target in gaps or waiting.is_met(target, repo_full_name):
                continue
            data = fetch_issue(target[0], target[1])
            if data:
                out.append((f"{target[0]}#{target[1]}", data.get("title") or "", data.get("body") or ""))
        return out
    except Exception:  # noqa: BLE001
        return []


_GAP_FILLER = {"not", "no", "implemented", "missing", "built", "yet", "done", "the", "and", "for", "with", "that",
               "this", "not-implemented", "unimplemented", "absent", "never", "still", "from", "are", "was", "has"}


def _stems(text: str) -> set[str]:
    return {w[:5] for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 2 and w not in _GAP_FILLER}


def _covering_milestone(gap: str, milestones: list[tuple[str, str, str]]) -> str | None:
    """The ref of an open milestone whose title and body cover the gap's subject (every significant word of the gap,
    stemmed, appears in them), else None."""
    subject = _stems(gap)
    if not subject:
        return None
    for ref, title, body in milestones:
        if subject <= _stems(f"{title} {without_shared_preamble(body)}"):
            return ref
    return None


def _is_epic(repo_full_name: str, issue_number: int) -> bool:
    """Read from the item's labels, so every path into the closer (the epic completion check, an owner comment, the
    verifier's hand-back) treats an epic as one. Unreadable labels read as not an epic."""
    from consumer.epic_state import STATE_EPIC, current_issue_labels

    try:
        return STATE_EPIC in (current_issue_labels(repo_full_name, issue_number) or ())
    except Exception:  # noqa: BLE001 -- no credentials for the repo: the labels are unreadable
        return False


def _is_epic_or_defer(repo_full_name: str, issue_number: int) -> bool:
    """_is_epic() for a step that files work by it: labels that cannot be read are never "not an epic" (an epic's gap
    would be filed as `ready` implementer work); the step is left for redelivery (pool.RecordUnread)."""
    from consumer import pool
    from consumer.epic_state import STATE_EPIC, current_issue_labels

    try:
        labels = current_issue_labels(repo_full_name, issue_number)
    except Exception:  # noqa: BLE001 -- no credentials for the repo
        labels = None
    if labels is None:
        pool.defer(f"{repo_full_name}#{issue_number}: its labels could not be read, so whether it is an epic is unknown",
                   pool.RecordUnread)
    return STATE_EPIC in labels


def _cannot_verify(repo_full_name: str, issue_number: int, issue_title: str, issue_body: str, default_branch: str,
                   token: str, full_text: str, extra_evidence: str, cause: str, verifier_run: dict | None = None,
                   use_verifier: bool = True, pending_items: list[tuple[str, str]] | None = None) -> str:
    """What the fleet could not verify, routed by the fleet (not the owner's). An ability the
    closer lacks but the live verifier has (a browser, writing on dev) sends the item to the verifier, once per
    closure check. Anything else goes to `needs-human` with `cause` (a stable line) and the closer's text: a missing
    ability no agent has (`### Missing capability`, from the closer or the verifier) is the cause when one is named.
    An UNVERIFIED check whose closer or verifier named a `### Blocked by` condition waits on it first.
    `verifier_run` is the live verifier's run in this check, if it ran."""
    from consumer.abilities import fault, gap_ability, held_by, parse_missing
    from consumer.escalate import item_cause

    cause = item_cause(cause, issue_title)
    verifier_run = verifier_run if verifier_run is not None else {}
    said = [m for m in (parse_missing(full_text), parse_missing(verifier_run.get("full_text")),
                        parse_missing(extra_evidence)) if m is not None]
    tried = not use_verifier or bool(verifier_run) or verifier_ran(repo_full_name, extra_evidence)
    for_verifier = next((m for m in said if held_by(m, "verifier")), None)
    if for_verifier is not None and not tried:
        from consumer.verify import verify_live_issue

        verified = verify_live_issue(repo_full_name, issue_number, issue_title, issue_body, default_branch,
                                     extra_evidence=full_text, result=verifier_run,
                                     fallback_items=[for_verifier.observe or for_verifier.line])
        if not verified.startswith("NONE"):
            return f"{token}: dispatched verifier for `{for_verifier.name}` -- {verified}"
        said += [m for m in (parse_missing(verifier_run.get("full_text")),) if m is not None]
    if token == "UNVERIFIED":
        waited = _wait_on_named_condition(repo_full_name, issue_number, issue_body, full_text, extra_evidence,
                                          verifier_run, pending_items)
        if waited is not None:
            return waited
    missing = next((m for m in said if gap_ability(m, ("closer", "verifier")) is not None), said[0] if said else None)
    ability = gap_ability(missing, ("closer", "verifier"))
    covered = _wait_on_covering_item(repo_full_name, issue_number, token, missing, full_text) \
        if missing is not None and token == "UNVERIFIED" and (ability is not None or missing.ability is None) else None
    if covered is not None:
        return covered
    # An ability an agent holds is not a missing one: with the verifier having run, the result is just not observable
    # yet so it waits for a timed re-check rather than going to `needs-human`.
    held_and_tried = missing is not None and missing.ability is not None and ability is None and tried
    if ability is None and (missing is None or held_and_tried) and token == "UNVERIFIED":
        waited = _wait_on_what_will_change(repo_full_name, issue_number, issue_title, issue_body, default_branch,
                                           full_text, extra_evidence, verifier_run, pending_items)
        if waited is not None:
            return waited
    if ability is not None:
        detail = f"{full_text}\n\n{verifier_run.get('full_text') or ''}".strip()
        ok = apply_route("closer", token, repo_full_name, issue_number, fault=fault(ability, missing, "closer", detail))
        return f"{token}: the fleet lacks `{ability.name}`; {'needs-human' if ok else 'label FAILED'}, left open"
    if missing is not None and missing.ability is None:
        cause += f" (names `{missing.name}`, not in the abilities vocabulary)"
    detail = full_text
    if verifier_run.get("outcome"):
        detail = f"{full_text}\n\nLive verifier: {verifier_run['outcome']}"
    ok = apply_route("closer", token, repo_full_name, issue_number, cause=cause, detail=detail)
    return f"{token}: {cause}; {'needs-human' if ok else 'label FAILED'}, left open"


def _wait_on_named_condition(repo_full_name: str, issue_number: int, issue_body: str, full_text: str,
                             extra_evidence: str, verifier_run: dict,
                             pending_items: list[tuple[str, str]] | None) -> str | None:
    """The issue waits on the `### Blocked by` condition the closer named, else the one the verifier named beside
    its record (or in this check's run). None when neither named one the fleet can wait on."""
    from consumer import precondition

    verifier_text = verifier_run.get("full_text") or ""
    named = (precondition.parse_blocked(full_text),
             precondition.parse_blocked(verifier_text) or precondition.from_verifier_section(extra_evidence))
    for cond in dict.fromkeys(c for c in named if c is not None):
        waited = precondition.wait_for_closer(Item(repo_full_name, issue_number), cond,
                                              f"{full_text}\n\n{verifier_text}".strip())
        if waited is None:
            continue
        if waited == reports.PARKED:  # its comment and label are written
            return f"UNVERIFIED: {waited}"
        unmet = pending_items or [(i, waited) for i in _unmet_items(issue_body, full_text,
                                                                    f"{verifier_text}\n{extra_evidence}")]
        if unmet:
            comment = format_pending_comment("UNVERIFIED", unmet, full_text)
        else:
            comment = format_comment("UNVERIFIED", full_text, note=f"waiting on {waited}, the precondition named for "
                                     "this check; the closer runs again when it is met.")
        post_issue_comment(repo_full_name, issue_number, comment)
        return f"UNVERIFIED: waiting on {waited}"
    return None


_REF_RE = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/(?:issues|pull)/(\d+)|((?:[\w.-]+/)?[\w.-]+)?#(\d+)")
_TRACKING_LINE_RE = re.compile(r"\[(?:fail|unverifiable|unjudgeable)\]|blocked (?:by|on)|waits? on|tracked (?:in|by)|fix(?:ed|es)? (?:in|by)",
                               re.IGNORECASE)
_DECISION_RE = re.compile(r"^#{2,4}\s*(?:decision|question)\b|\b(?:needs?|requires?|awaits?)\s+(?:a|the owner'?s|an owner)\s+decision\b"
                          r"|\bdecision (?:is )?(?:needed|required)\b|\bquestion for the owner\b", re.IGNORECASE | re.MULTILINE)
TIMED_WAIT_NOTE = ("Nothing observable names when this result will exist, so the fleet re-checks it later "
                   "(the verifier and closer run again) rather than asking a person.")


def _tracked_blockers(repo_full_name: str, issue_number: int, texts: list[str]) -> list[str]:
    """`owner/repo#N` of the open issues or PRs the given texts point at (not this issue, and none that waits on it):
    something that will change, so waiting on it is an `item(...)` condition. A blocker that could not be read defers
    (pool.RecordUnread), never "not open"."""
    from consumer import waiting

    found: list[str] = []
    for text in texts:
        for m in _REF_RE.finditer(text):
            suffix = f"{m.group(1)}#{m.group(2)}" if m.group(1) else f"{m.group(3) or ''}#{m.group(4)}"
            ref = resolve_pending_suffix(repo_full_name, suffix)
            target = waiting.resolve_target(repo_full_name, ref) if ref else None
            if target is None or ref in found or target == (repo_full_name, issue_number) \
                    or target[0].lower() == repo_full_name.lower() and target[1] == issue_number:
                continue
            info = waiting.read_target(target)
            if info is COULD_NOT_READ:  # not "not open": the blocker's wait would be missed and a person asked instead
                from consumer import pool

                pool.defer(f"{repo_full_name}#{issue_number}: {ref} could not be read", pool.RecordUnread)
            if not isinstance(info, dict) or info["state"] != "open" or waiting.reaches(target, (repo_full_name, issue_number)):
                continue
            found.append(ref)
    return found[:3]


def _covering_item(repo_full_name: str, issue_number: int, subject: str) -> str | None:
    """`owner/repo#N` of an open issue (not this one), filed by the fleet or an owner, whose title and body cover
    most of the significant words of the missing input (`subject`: at least three, and 60%), else None.
    COULD_NOT_READ when the open issues could not be read: never "nothing covers it" (the input is routed again)."""
    from consumer import waiting

    words = _stems(subject)
    if len(words) < 3:
        return None
    rows = waiting._gh_json(repo_full_name, ["issue", "list", "--repo", repo_full_name, "--state", "open",
                                             "--limit", "100", "--json",
                                             "number,title,body,author,labels"])
    if not isinstance(rows, list):
        return COULD_NOT_READ
    for row in trusted_issues(rows, owners=True):
        number = int(row.get("number") or 0)
        if number == issue_number or intake.may_work_issue(repo_full_name, number, row.get("labels") or []) is not True:
            continue
        shared = words & _stems(f"{row.get('title') or ''} {without_shared_preamble(row.get('body') or '')}")
        if len(shared) >= 3 and len(shared) >= 0.6 * len(words):
            return f"{repo_full_name}#{row['number']}"
    return None


def _wait_on_covering_item(repo_full_name: str, issue_number: int, token: str, missing, full_text: str) -> str | None:
    """ADR-0020 A1.2: a closer or verifier `UNVERIFIED` for an input it lacks, which an open item already covers,
    waits on that item. None when no open item covers it (the missing input then routes as before). When the open
    items could not be read, the step is left for redelivery (pool.RecordUnread)."""
    from consumer import pool, waiting

    ref = _covering_item(repo_full_name, issue_number, missing.observe)
    if ref is COULD_NOT_READ:  # not "nothing covers it": outside the handler below, which would route it again
        pool.defer(f"{repo_full_name}#{issue_number}: its open issues could not be read", pool.RecordUnread)
    try:
        if ref is None:
            return None
        refusals: list[str] = []
        if not waiting.wait_or_keep(Item(repo_full_name, issue_number), [ref], waiting.CLOSER_PENDING_REASON,
                                    on_refusal=refusals.append, until_closed=True):
            return None
        post_issue_comment(repo_full_name, issue_number, format_comment(
            token, full_text, note=f"it lacks `{missing.name}` ({missing.observe}), which {ref} already covers; "
                                   "this waits on it and the closer runs again when it closes."))
        return f"{token}: missing input covered by {ref}, waiting on it"
    except Exception as e:  # noqa: BLE001 -- a lookup failure routes as before
        print(f"closure: could not look for an item covering `{missing.name}`: {e!r}", flush=True)
        return None


def _wait_on_what_will_change(repo_full_name: str, issue_number: int, issue_title: str, issue_body: str,
                              default_branch: str, full_text: str, extra_evidence: str, verifier_run: dict,
                              pending_items: list[tuple[str, str]] | None) -> str | None:
    """An UNVERIFIED closer whose unmet items are not yet observable never reaches `needs-human`: it waits on what
    will change. In order: an open issue or PR the
    pending items, or the verifier's `[fail]`/`[unverifiable]` evidence, point at (an `item(...)` condition); the
    remaining work the closer filed elsewhere (`### Out-of-scope blocker`, the cross-repo gap path); for pending items
    that name nothing observable, a bounded time re-check (waiting.wait_until). None when none applies: a question
    for the owner, or nothing pending at all, is `needs-human` as before."""
    from consumer import waiting
    from consumer.cross_repo import parse_elsewhere_blocks

    verifier_text = f"{verifier_run.get('full_text') or ''}\n{extra_evidence or ''}"
    if _DECISION_RE.search(full_text or ""):
        return None  # the closer's verdict says a decision is needed
    subject = Item(repo_full_name, issue_number)
    lines = [ln for ln in f"{full_text}\n{verifier_text}".splitlines() if _TRACKING_LINE_RE.search(ln)]
    pending_text = [f"{i} {w}" for i, w in pending_items or []]
    targets = _tracked_blockers(repo_full_name, issue_number, pending_text + lines)
    if not targets:
        elsewhere = [b for b in parse_elsewhere_blocks(f"{full_text}\n{verifier_text}")
                     if b[0].lower() != repo_full_name.lower()]
        if elsewhere:
            return _route_elsewhere(repo_full_name, issue_number, issue_title, issue_body, default_branch,
                                    full_text, extra_evidence, elsewhere)
    unmet = pending_items or [(i, ", ".join(targets) or "a timed re-check")
                              for i in _unmet_items(issue_body, full_text, verifier_text)]
    refusals: list[str] = []
    if targets:
        if waiting.wait_or_keep(subject, targets, waiting.CLOSER_PENDING_REASON, on_refusal=refusals.append,
                                until_closed=True):
            if unmet:
                comment = format_pending_comment("UNVERIFIED", unmet, full_text)
            else:
                comment = format_comment("UNVERIFIED", full_text, note=f"waiting on {', '.join(targets)}, which the "
                                         "closer's unmet result depends on; the closer runs again when it is done.")
            post_issue_comment(repo_full_name, issue_number, comment)
            return f"UNVERIFIED: waiting on {', '.join(targets)}"
        # The blocker wait was refused (chain cap, cycle ...): a timed re-check still beats `needs-human`.
    # Everything else that is not a decision or a missing ability waits for a timed re-check: a result that cannot be
    # observed yet ("a day of normal running", "after deploy, the log shows ...") is not the owner's. Bounded by waiting.MAX_TIMED_RECHECKS.
    if not waiting.wait_until(subject, waiting.CLOSER_PENDING_REASON):
        # The budget is spent: A4, never a bare `needs-human`. A result the fleet owns waits for the next dispatch.
        if not waiting.hold_spent_timed_wait(subject):
            return None
        post_issue_comment(repo_full_name, issue_number, format_comment(
            "UNVERIFIED", full_text, note="The timed re-checks are spent and nothing has changed since the last one, "
            "so the closer does not run again on the same inputs. This waits for the next dispatch in this repo, and "
            "is shown on the dashboard."))
        return "UNVERIFIED: timed re-checks spent, waiting for the next dispatch"
    why = f" (a wait on {', '.join(targets)} was refused: {refusals[0] if refusals else 'not recorded'})" \
        if targets else ""
    if unmet:
        comment = format_pending_comment("UNVERIFIED", unmet, full_text).replace(
            PENDING_WAIT_NOTE, TIMED_WAIT_NOTE + why)
    else:
        comment = format_comment("UNVERIFIED", full_text, note=TIMED_WAIT_NOTE + why)
    post_issue_comment(repo_full_name, issue_number, comment)
    return "UNVERIFIED: no observable condition, waiting for a timed re-check"


_UNMET_LINE_RE = re.compile(r"^\s*(?:[-*+]\s+)?\[(?:fail|unverifiable|unjudgeable)\]\s*(.+?)\s*$", re.IGNORECASE)


def _unmet_items(issue_body: str, *texts: str) -> list[str]:
    """The items an UNVERIFIED closer left unmet when it wrote no `### Pending` block: the `[fail]`/`[unverifiable]`
    lines of its text and the verifier's, else its own live lines, else the issue's live Done-when items."""
    from consumer.live_done_when import classify_issue_body, live_lines

    found: list[str] = []
    for text in texts:
        for line in (text or "").splitlines():
            m = _UNMET_LINE_RE.match(line)
            if m:
                found.append(m.group(1)[:400])
    if not found:
        for text in texts[:1]:
            found += list(live_lines(text))
    if not found:
        cls = classify_issue_body(issue_body)
        found = [t[:400] for t in list(cls.live_items) + list(cls.post_merge_items)] or list(live_lines(issue_body))
    out: list[str] = []
    for item in found:
        if item not in out:
            out.append(item)
    return out[:5]


_UNDONE_RE = re.compile(r"\b(?:has|have|had)\s+not\s+(?:yet\s+)?been\s+(?:made|implemented|written|added|done)\b"
                        r"|\b(?:was|were)\s+never\s+(?:made|implemented|written|added)\b|\bnot\s+(?:yet\s+)?implemented\b",
                        re.IGNORECASE)
_NOT_UNDONE_RE = re.compile(r"\b(?:deploy\w*|releas\w*|live|dev|production|post-merge|runs?|observ\w*)\b", re.IGNORECASE)


def _undone_in_repo_work(full_text: str) -> list[str] | None:
    """Work in this issue the closer reports as not done, when its verdict was UNVERIFIED: a `### Gaps` block holding
    only changes to the repo, else the closer's own lines saying a change "has not been made". That is a gap for the implementer, never something to observe. None when the
    text has a `### Pending` wait, a decision, or nothing of the kind."""
    if _DECISION_RE.search(full_text or "") or extract_pending(full_text or ""):
        return None
    listed = extract_gaps(full_text or "")
    if listed:
        work = [g for g in listed if not is_verification_limit(g)]
        return work if len(work) == len(listed) else None
    lines = []
    for raw in (full_text or "").splitlines():
        text = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", raw).strip()
        if text and not text.startswith(("#", "VERDICT:")) and _UNDONE_RE.search(text) \
                and not _NOT_UNDONE_RE.search(text) and not is_verification_limit(text):
            lines.append(text[:400])
    return lines[:3] or None


def _route_elsewhere(repo_full_name: str, issue_number: int, issue_title: str, issue_body: str, default_branch: str,
                     full_text: str, extra_evidence: str, blocks: list[tuple[str, str, str]],
                     found_by: str = "closer") -> str:
    """The remaining work belongs in other repos: each is filed in its repo (cross_repo.file_elsewhere; an epic's
    becomes a cross-repo milestone) and this issue waits on it with the closer as its next step. A repo the fleet does
    not run is `needs-human`, naming the repo; so is a failed filing or an unrecordable wait, which offers no options
    (_fleet_step_failed())."""
    from consumer import waiting
    from consumer.cross_repo import file_elsewhere
    from consumer.repos import load_enabled_repos

    enabled = {r.lower() for r in load_enabled_repos()}
    foreign = sorted({repo for repo, _, _ in blocks if repo.lower() not in enabled})
    # The cause is a stable signature (escalate._normalise drops owner/repo paths), so the repo is named in the detail.
    if foreign:
        return _not_close(repo_full_name, issue_number, issue_title, issue_body, default_branch,
                          f"The remaining work belongs in {', '.join(foreign)}, which the fleet does not run.\n\n{full_text}",
                          extra_evidence, "the remaining work belongs in a repo the fleet does not run")
    if _is_epic_or_defer(repo_full_name, issue_number):
        from consumer.epic import file_gap_milestone

        outcomes = [file_gap_milestone(repo_full_name, issue_number, title, f"{body}\n\n<details><summary>The closer's "
                                       f"reasoning</summary>\n\n{full_text}\n\n</details>",
                                       "The closer's check of this epic's own criteria", target=repo)
                    for repo, title, body in blocks]
        return f"NOT_CLOSE: {len(blocks)} gap(s) in another repo, " + "; ".join(outcomes)
    refs, failed = file_elsewhere(repo_full_name, issue_number, blocks, extra_evidence, found_by=found_by)
    if failed or not refs:
        return _fleet_step_failed(repo_full_name, issue_number, "NOT_CLOSE",
                                  "filing the remaining work in another repo failed",
                                  f"Filing the remaining work in {', '.join(failed) or 'another repo'} failed.\n\n{full_text}")
    refusals: list[str] = []
    if not waiting.wait_or_keep(Item(repo_full_name, issue_number), refs, waiting.CLOSER_PENDING_REASON,
                                on_refusal=refusals.append, until_closed=True):
        return _fleet_step_failed(repo_full_name, issue_number, "NOT_CLOSE",
                                  "the wait on work filed in another repo cannot be recorded",
                                  f"Filed {', '.join(refs)}, but the wait on it cannot be recorded: "
                                  f"{refusals[0] if refusals else 'unknown'}.\n\n{full_text}")
    return f"NOT_CLOSE: remaining work filed in another repo ({', '.join(refs)}), waiting on it"


def _route_dev_dispatch(repo_full_name: str, issue_number: int, issue_title: str, issue_body: str, default_branch: str,
                        full_text: str, extra_evidence: str, dispatches: list) -> str:
    """A live item needs a workflow run on dev (the closer's `### Dev workflow dispatch` blocks): the fleet dispatches
    each on `dev` with its own token and the issue waits on the runs with the closer as its next step. Anything check_target() cannot show is dev-only, a failed dispatch or an unrecordable wait is
    `needs-human`, naming why (the last two offer no options: _fleet_step_failed()): an issue once looped re-queueing "a human has to dispatch the workflow" to an
    implementer that cannot."""
    from consumer import dev_dispatch, paid_gate, waiting

    checks, refused, failed = [], [], []  # refused: not safe or possible to dispatch; failed: the fleet's own call
    for d in dispatches:
        bucket = refused
        why, sha = dev_dispatch.check_target(d)
        if why is COULD_NOT_READ:  # not "no dev branch": a refusal would send the item to needs-human over a failed read
            from consumer import pool

            pool.defer(f"{repo_full_name}#{issue_number}: the dev branch or workflow of {d.repo} {d.workflow} could not "
                       "be read", pool.RecordUnread)
        if why is None:
            # A paid workflow (one that starts an agent run or model call) needs the paid-run conditions first.
            held = paid_gate.gate_dispatch(repo_full_name, issue_number, dev_dispatch.is_paid(d))
            if held is not None:
                return f"NOT_CLOSE: {held}"
        if why is None:
            bucket = failed
            why, sha = dev_dispatch.dispatch(d, sha)
            if why is COULD_NOT_READ:  # nothing was dispatched: the runs already in flight are unknown
                from consumer import pool

                pool.defer(f"{repo_full_name}#{issue_number}: the runs of {d.repo} {d.workflow} could not be read, so "
                           "nothing is dispatched", pool.RecordUnread)
        if why is not None:
            bucket.append(f"{d.repo or '?'} {d.workflow or '?'}: {why}")
        else:
            checks.append(("workflow_succeeded", (d.repo, d.workflow, sha)))
    if refused:
        return _not_close(repo_full_name, issue_number, issue_title, issue_body, default_branch,
                          "The fleet did not dispatch the dev workflow the closer named:\n"
                          + "\n".join(f"- {r}" for r in refused + failed) + f"\n\n{full_text}",
                          extra_evidence, "the dev workflow dispatch was refused")
    if failed:
        return _fleet_step_failed(repo_full_name, issue_number, "NOT_CLOSE", "the dev workflow dispatch failed",
                                  "The fleet could not dispatch the dev workflow the closer named:\n"
                                  + "\n".join(f"- {f}" for f in failed) + f"\n\n{full_text}")
    refusals: list[str] = []
    if not waiting.wait_or_keep(Item(repo_full_name, issue_number), [], waiting.DISPATCH_WAIT_REASON, checks=checks,
                                on_refusal=refusals.append):
        return _fleet_step_failed(repo_full_name, issue_number, "NOT_CLOSE",
                                  "the wait on a dispatched dev workflow cannot be recorded",
                                  f"The dev workflow ran, but the wait on it cannot be recorded: "
                                  f"{refusals[0] if refusals else 'unknown'}.\n\n{full_text}")
    names = ", ".join(f"{repo} {wf} at {sha[:10]}" for _, (repo, wf, sha) in checks)
    post_issue_comment(repo_full_name, issue_number,
                       f"Dispatched on `dev`: {names}. This issue waits on the run(s); the closer runs again when they "
                       f"succeed, and a failed run comes to a person.\n\n<details><summary>The closer's reasoning"
                       f"</summary>\n\n{full_text}\n\n</details>\n\n(via {PRODUCT_NAME})")
    return f"NOT_CLOSE: dispatched {names} on dev, waiting on it"


def _not_close(repo_full_name: str, issue_number: int, issue_title: str, issue_body: str, default_branch: str,
               full_text: str, extra_evidence: str, cause: str) -> str:
    """Not done, and not implementer work in this repo nor work it can file in another enabled repo
    (_route_elsewhere()): `needs-human` like an outcome the closer could not verify (_cannot_verify()), with the
    closer's account of the remaining work in the record for a person to act on. A failed step of the fleet's own is
    not this: _fleet_step_failed()."""
    return _cannot_verify(repo_full_name, issue_number, issue_title, issue_body, default_branch, "NOT_CLOSE",
                          full_text, extra_evidence, cause, use_verifier=False)


def _fleet_step_failed(repo_full_name: str, issue_number: int, token: str, cause: str, detail: str) -> str:
    """A step of the fleet's own failed after the closer's run (a write, a filing, an unrecordable wait): not the
    item's scope or approach, so `needs-human` with no options and no decider (escalate.step_fault())."""
    from consumer.escalate import step_fault

    ok = apply_route("closer", token, repo_full_name, issue_number, fault=step_fault(cause, detail))
    return f"{token}: {cause}; {'needs-human' if ok else 'label FAILED'}, left open"


# gh says "Could not resolve to an Issue with the number of N" or, in newer versions, "...to an issue or pull request
# with the number of N": both mean there is no such issue (fleet-dashboard#107 was refused on the second).
_NOT_AN_ISSUE_RE = re.compile(r"Could not resolve to an (?:issue|pull request)|\bHTTP 404\b", re.IGNORECASE)


def _issue_answer(result: subprocess.CompletedProcess):
    """reads.read()'s parse for `gh issue view`: the issue; None when GitHub answers that there is no such issue; else
    COULD_NOT_READ (any other failure, or output that is not JSON)."""
    if result.returncode != 0:
        return None if _NOT_AN_ISSUE_RE.search(result.stderr or "") else COULD_NOT_READ
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        return COULD_NOT_READ
    return data if isinstance(data, dict) else COULD_NOT_READ


def read_issue(repo_full_name: str, issue_number: int, fields: str):
    """`gh issue view --json fields` of the issue as a dict; None when GitHub answers that there is no such issue;
    COULD_NOT_READ for any other failure (no token for the owner, gh failing, output that is not JSON), tried
    reads.TRIES times."""
    from consumer import reads

    def run():
        try:
            env = env_for(repo_full_name)
        except RuntimeError:  # no token for the owner: a mint failure can be temporary
            return None
        return _run(["gh", "issue", "view", str(issue_number), "--repo", repo_full_name, "--json", fields], env=env)

    return reads.read("issue", f"{repo_full_name}#{issue_number}", run, _issue_answer,
                      lambda: "no credentials for the owner")


def fetch_issue(repo_full_name: str, issue_number: int, *, strict: bool = False):
    """{"title", "body", "state"} of the issue, or None when it cannot be fetched (any failure). With `strict`,
    None is only GitHub's answer that there is no such issue, and COULD_NOT_READ is any other failure (the read is tried
    reads.TRIES times): a caller that acts on "not an issue" must pass it and defer on COULD_NOT_READ."""
    if strict:
        return read_issue(repo_full_name, issue_number, "title,body,state")
    result = _run(
        ["gh", "issue", "view", str(issue_number), "--repo", repo_full_name, "--json", "title,body,state"],
        env=env_for(repo_full_name),
    )
    if result.returncode != 0:
        return None
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return None


def is_closed(issue: dict) -> bool:
    """True when the fetched issue says it is closed."""
    return str(issue.get("state") or "").upper() == "CLOSED"


def unverified_at_merge(repo_full_name: str, pr_number: int | None):
    """What the prosecutor could not check when the PR merged on an UNVERIFIED verdict at HIGH confidence (its last
    verdict comment on the PR), for the brief of the closer or verifier that now checks it; "" otherwise.
    COULD_NOT_READ when the PR's comments could not be read: never "nothing unchecked" (the closer would run without
    what the prosecutor could not check). Callers defer."""
    from consumer.prosecutor_confidence import parse_confidence_block

    if not pr_number:
        return ""
    comments = fetch_raw_comments(repo_full_name, pr_number)
    if comments is None:
        return COULD_NOT_READ
    verdicts = [c.get("body") or "" for c in trusted_comments(comments)
                if (c.get("body") or "").startswith("Prosecutor verdict: **")]
    if not verdicts or not verdicts[-1].startswith("Prosecutor verdict: **UNVERIFIED**"):
        return ""
    reason = (parse_confidence_block(verdicts[-1]) or ("", ""))[1] or "(no reason stated)"
    return (f"PR #{pr_number} merged on an UNVERIFIED verdict at HIGH confidence. What the prosecutor could not "
            f"check, which you must check now:\n\n{reason}")


def check_closure_from_merged_pr(repo_full_name: str, pr_body: str | None, base_ref: str, head_ref: str | None = None,
                                 unverified: str = "", issue_number: int | None = None) -> str:
    """The intrinsic trigger this exists for: given a PR that just merged, find the issue
    it names via `Refs #N` (find_referenced_issue -- deliberately refuses to guess when
    ambiguous) and run the full closure check against it, checked out at `base_ref` (the
    PR's own base branch, which now contains the merge). Never guesses which issue to
    check and never runs a closure check at all if none can be confidently identified --
    a wrong target here is worse than skipping.

    This is the function poll.py calls automatically right after a clean merge -- the
    whole point is that nobody has to remember to trigger this by hand. `unverified` is what the prosecutor
    could not check (unverified_at_merge()).
    """
    if issue_number is None:  # no waiting item was named: the issue the PR names
        issue_number = find_referenced_issue(pr_body, head_ref)
    if issue_number is None:
        return "no single Refs #N issue identified in the merged PR's body -- closure check not run"

    issue = fetch_issue(repo_full_name, issue_number, strict=True)
    if issue is COULD_NOT_READ:  # not "not an issue": the check is left for redelivery
        from consumer import pool

        pool.defer(f"{repo_full_name}#{issue_number}: the issue a merged PR refers to could not be read",
                   pool.RecordUnread)
    if issue is None:
        return f"Refs #{issue_number}, but could not fetch it as an issue (may not be one) -- closure check not run"
    if is_closed(issue):
        return f"issue #{issue_number} is closed: closure check not run"

    outcome = check_issue_closure(repo_full_name, issue_number, issue.get("title", ""), issue.get("body", ""), base_ref,
                                  extra_evidence=unverified, trigger=run_item.MERGE)
    return f"issue #{issue_number}: {outcome}"
