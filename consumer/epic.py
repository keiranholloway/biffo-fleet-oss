"""The epic decomposition/approval/completion pipeline. Mirrors consumer/triage.py's and
consumer/closure.py's shape (checkout, run agent, extract, act on verdict) for the
planner dispatch; the approval and completion checks are pure GitHub-state reads, closer
in shape to the other sweeps.

Epics are items (ADR-0020 path 7): an issue carrying the `epic` flag, in a shared state. A
DECISION (`needs-human`) for plan approval, `waiting` on its milestones after it -- see
consumer/epic_state.py. All of it is event-driven, not swept:

- dispatch_planner(): a new epic -> needs-human (the planner's breakdown is the proposal), or
  needs-human on a reserved decision the planner found. Called INLINE from consumer/triage.py.
- process_plan_approval(): a bare affirmation (is_epic_acceptance) on the plan DECISION creates
  the milestones and records one `item(milestone)` condition each (wait_on); the epic is `waiting`.
  Any other owner comment is an amendment, which re-runs the planner (consumer/poll.py).
- check_epic_completion(): called by waiting.recheck() when a milestone changes. Reads the epic's
  conditions from its record; once every one is met the closer checks the epic's own body and
  Done-when, as for any issue (milestones merging is not the epic's goal being met). CLOSE closes it;
  a gap becomes a new milestone (file_gap_milestone) the epic waits on; anything else routes as an
  issue's closure outcome does (epics close by the closer checking their own criteria, not by an owner
  "Reply Approved" validation).
"""
from __future__ import annotations
from consumer.branding import PRODUCT_NAME

import sys
import json
import re
import subprocess
from pathlib import Path

from consumer.environment_brief import with_safety_rule
from consumer.credentials import harden_agent_env, env_for
from consumer.repos import load_enabled_repos
from consumer.filing_failure import preserve_failed_filing
from consumer.decision import post_decision_proposal
from consumer.dispatch import AGENT_TIMEOUT_SECONDS, agent_timeout_for, ORCHESTRATOR_HOME, run_bounded, killed, kill_reason, agent_output_path, checkout_pr, cleanup, install_dependencies, read_result_text, write_dispatch_status
from consumer.owner_comments import fetch_raw_comments, owner_input, trusted_comments
from consumer.epic_state import current_issue_labels
from consumer.issue_state import STATE_NEEDS_HUMAN, STATE_WAITING
from consumer.routes import route_for
from consumer.transition import KIND_EPIC, Item, transition

# The literal marker every plan comment carries -- how find_latest_plan_comment() finds
# it again later.
PLAN_COMMENT_MARKER = "Epic decomposition proposal"

# The literal marker triage.py's format_epic_comment() posts. triage.py imports this constant.
TRIAGE_EPIC_MARKER = "Triage check: **EPIC**"

MILESTONE_HEADER = re.compile(r"^### Milestone:\s*(.+?)\s*$", re.MULTILINE)


def _advance(repo_full_name: str, number: int, agent: str, outcome: str) -> bool:
    route = route_for(agent, outcome)
    return transition(Item(repo_full_name, number, route.kind), route.state)


def log(msg: str) -> None:
    print(msg, flush=True)


def _run(args: list[str], cwd: Path | None = None, env: dict | None = None, timeout: int | None = None) -> subprocess.CompletedProcess:
    return run_bounded(args, cwd=cwd, env=env, timeout=timeout)


# --- dispatch_planner -------------------------------------------------------------------

def resolve_target_repos(epic_repo: str, text: str) -> list[str]:
    """The enabled repos OTHER than the epic's own that `text` (triage's reasoning) names,
    either fully (`owner/repo`) or as a bare repo name (`fleet-dashboard`). A bare name
    that matches enabled repos under several owners resolves only to the epic's own
    owner's repo, or is dropped as ambiguous. Only repos in enabled-repos.txt are ever
    returned: the planner is never offered a repo this pipeline may not act on.
    """
    enabled = sorted(load_enabled_repos() - {epic_repo})
    epic_owner = epic_repo.split("/", 1)[0]
    found: list[str] = []
    for repo in enabled:
        owner, name = repo.split("/", 1)
        if re.search(rf"(?<![\w./-]){re.escape(repo)}(?![\w.-])", text):
            found.append(repo)
        elif re.search(rf"(?<![\w./-]){re.escape(name)}(?![\w-])", text):
            same_name = [r for r in enabled if r.split("/", 1)[1] == name]
            if len(same_name) == 1 or owner == epic_owner:
                found.append(repo)
    return found


def resolve_pending_repo(carrier_repo: str, name: str) -> str | None:
    """The one enabled repo a pending-link repo reference (`owner/repo`, a bare name, or a
    partial name such as `ideation`) names, or None when it is unknown or ambiguous --
    never a guess. Exact references go through resolve_target_repos (the planner's
    resolver); a partial name must match exactly one enabled repo's name.
    """
    name = name.strip()
    if not name:
        return None
    if name == carrier_repo or name == carrier_repo.split("/", 1)[1]:
        return carrier_repo
    exact = resolve_target_repos(carrier_repo, name)
    if len(exact) == 1:
        return exact[0]
    if exact:
        return None
    enabled = sorted(load_enabled_repos())
    if "/" in name:
        return name if name in enabled else None
    pattern = re.compile(rf"(?<![\w]){re.escape(name)}(?![\w])")
    partial = [r for r in enabled if pattern.search(r.split("/", 1)[1])]
    return partial[0] if len(partial) == 1 else None


def format_target_repos_section(epic_repo: str, target_repos: list[str] | None) -> str:
    if not target_repos:
        return ""
    listing = "\n".join(f"- {r}" for r in target_repos)
    return (
        "\n\nOther repos a milestone may be filed in (this epic's own repo, "
        f"{epic_repo}, is the default when a milestone names no repo):\n"
        f"{listing}\n"
        "If a milestone's work belongs in one of these, give it a `Repo: owner/repo` line "
        "using exactly one of the repos listed here."
    )


@with_safety_rule
def build_planner_brief(epic_title: str, epic_body: str, workdir: Path, install_status: str = "",
                        target_repos: list[str] | None = None, epic_repo: str = "",
                        amendment: str = "", previous_plan: str = "", epic_number: int | None = None,
                        open_issues: dict[tuple[str, int], str] | None = None,
                        owner_comments_text: str = "") -> str:
    status_line = f"\n\nDependency install status: {install_status}" if install_status else ""
    repos_section = format_target_repos_section(epic_repo, target_repos)
    amendment_section = (
        "\n\nThe owner replied to your previous plan with the following comment. It is a "
        "requested change or question: post a REVISED plan that addresses it (an owner "
        f"comment overrides the body where they conflict):\n\n{amendment}"
        if amendment else ""
    )
    plan_section = (
        "\n\nYour previous plan for this epic (revise THIS plan: keep every milestone the owner did not "
        f"ask to change, and do not restore anything the owner dropped):\n\n{previous_plan}"
        if previous_plan else ""
    )
    epic_ref = (f"\n\nThis epic is {epic_repo}#{epic_number}: use that reference wherever the plan names the epic, "
                "never a placeholder." if epic_number is not None and epic_repo else "")
    open_section = ""
    if open_issues:
        listing = "\n".join(f"- {r}#{n}: {t}" for (r, n), t in open_issues.items())
        open_section = (
            "\n\nThe epic names these ALREADY-OPEN issues. Do NOT write a new milestone that "
            "duplicates, restates or paraphrases any of them: they already carry the owner's "
            "decisions in their own bodies. Where one is part of the breakdown, give it a "
            "milestone block whose only content is a line `Existing: #N` (or "
            "`Existing: owner/repo#N`); other milestones may `Depends-on:` it. If a new "
            "milestone must refer to one, link to it as the spec and never restate its "
            f"decisions:\n{listing}"
        )
    return (
        f"The repository to plan in is checked out at: {workdir}\n\n"
        f"Propose a milestone breakdown for this epic:\n\n"
        f"Title: {epic_title}\n\n"
        f"Body:\n{epic_body}"
        f"{epic_ref}"
        f"{plan_section}"
        f"{amendment_section}"
        f"{owner_comments_text}\n\n"
        "Propose an ordered, bounded milestone breakdown, or find a reserved decision "
        "that has to be made before one can be drafted."
        f"{repos_section}"
        f"{open_section}"
        f"{status_line}"
    )


def run_planner_check(workdir: Path, brief: str, repo_full_name: str) -> tuple[str | None, str]:
    """Runs consumer/runner/ (planner) and bin/extract_verdict.py planner from ORCHESTRATOR_HOME,
    exactly as run_triage_check() does for triage. Plain env_for(), not agent_env_for():
    the planner reasons from the issue's own text and the checked-out repo, not live
    infra state -- unlike the read-only verification agents (prosecutor/closer/triage),
    CloudWatch access isn't load-bearing for proposing a milestone breakdown.
    """
    output_path = agent_output_path("planner")
    try:
        try:
            run = _run(
                [sys.executable, "-m", "consumer.runner", "planner", brief, str(output_path), str(workdir)],
                cwd=ORCHESTRATOR_HOME,
                env=harden_agent_env(dict(env_for(repo_full_name)), repo_full_name),
                timeout=agent_timeout_for(repo_full_name),
            )
        except subprocess.TimeoutExpired as e:
            log(f"epic: planner {kill_reason(e, agent_timeout_for(repo_full_name))}; not retrying")
            return None, killed("planner", e)
        if run.returncode != 0 or not output_path.exists():
            return None, "(the planner produced no output at all)"

        full_text = read_result_text(output_path)

        extract = _run(
            ["python3", str(ORCHESTRATOR_HOME / "bin" / "extract_verdict.py"), "planner", str(output_path)],
            cwd=ORCHESTRATOR_HOME,
        )
        if extract.returncode != 0:
            return None, full_text
        return extract.stdout.strip(), full_text
    finally:
        cleanup(output_path.parent)


def post_issue_comment(repo_full_name: str, issue_number: int, body: str) -> bool:
    result = _run(
        ["gh", "issue", "comment", str(issue_number), "--repo", repo_full_name, "--body", body],
        env=env_for(repo_full_name),
    )
    return result.returncode == 0


def format_needs_decision_comment(full_text: str) -> str:
    return (
        f"Epic planning: **NEEDS_DECISION** -- a reserved decision has to be made before "
        f"this epic can be decomposed.\n\n"
        f"<details><summary>Full reasoning</summary>\n\n{full_text}\n\n</details>\n\n"
        f"(via {PRODUCT_NAME}'s planner)"
    )


def format_plan_comment(full_text: str) -> str:
    return (
        f"{PLAN_COMMENT_MARKER} -- reply **Approved** to create "
        f"these milestones as real issues, or comment with a question or a requested "
        f"change to leave this open.\n\n{full_text}\n\n"
        f"(via {PRODUCT_NAME}'s planner)"
    )


def dispatch_planner(repo_full_name: str, epic_number: int, epic_title: str, epic_body: str, default_branch: str,
                     target_repos: list[str] | None = None, amendment: str = "") -> str:
    """The epic's first transition: a new epic -> needs-human (the plan DECISION), or ->
    needs-human with the reserved decision the planner found. No verdict at all (unusable
    checkout, genuinely unsure) leaves the epic completely untouched, same "no verdict, no
    action" principle triage/closure already apply to their own None tokens.

    Checked BEFORE any checkout or agent dispatch: if the epic already carries a comment
    with PLAN_COMMENT_MARKER, skip entirely rather than risk a second proposal silently
    replacing it. This matters when a decomposition is posted
    interactively via /biffo-feature-plan and then immediately re-triaged by the same
    `issues.opened` webhook that created it: find_latest_plan_comment() reads the MOST
    RECENT PLAN_COMMENT_MARKER comment with no way to tell an interactive proposal from an
    autonomous one, so a second, later dispatch would win with no warning. This is the
    single guard every caller (triage.py's inline EPIC branch, the owner-amendment re-plan, the
    one-shot epic migration) needs.
    """
    # An owner's amendment comment is the one deliberate reason to plan again: the revised
    # plan is posted as a newer PLAN_COMMENT_MARKER comment, which find_latest_plan_comment()
    # then reads in preference to the old one.
    if not amendment and find_latest_plan_comment(repo_full_name, epic_number) is not None:
        return "SKIPPED: plan comment already exists"

    # Resolve cross-repo targets here so no call site (first dispatch, owner-amendment
    # re-plan, sweep) can forget them and leave the planner unable to write Repo: lines.
    if not target_repos:
        target_repos = resolve_target_repos(repo_full_name, f"{epic_title}\n{epic_body}\n{amendment}")

    workdir = checkout_pr(repo_full_name, default_branch)
    write_dispatch_status(workdir, repo_full_name, epic_number, "planning")
    try:
        install_status = install_dependencies(workdir, env_for(repo_full_name), repo_full_name=repo_full_name)
        token, full_text = run_planner_check(
            workdir,
            build_planner_brief(epic_title, epic_body, workdir, install_status, target_repos, repo_full_name,
                                amendment, find_latest_plan_comment(repo_full_name, epic_number) or "", epic_number,
                                open_referenced_issues(repo_full_name, f"{epic_title}\n{epic_body}"),
                                owner_input(Item(repo_full_name, epic_number)).section()),
            repo_full_name,
        )

        if token is None:
            return "NONE: left untouched"

        if token == "BOUNDS_EXTENSION_NEEDED":
            from consumer.bounds_extension import route_issue
            return route_issue(repo_full_name, epic_number, full_text, post_issue_comment)

        if token == "NEEDS_DECISION":
            proposed = post_decision_proposal(
                repo_full_name, epic_number, f"Title: {epic_title}\n\n{epic_body}", full_text, workdir=workdir
            )
            if proposed is not None:
                return f"NEEDS_DECISION: {proposed}"
            post_issue_comment(repo_full_name, epic_number, format_needs_decision_comment(full_text))
            labelled = _advance(repo_full_name, epic_number, "planner", "NEEDS_DECISION")
            return f"NEEDS_DECISION: {'labelled needs-human' if labelled else 'label FAILED'}"

        posted = post_issue_comment(repo_full_name, epic_number, format_plan_comment(full_text))
        if not posted:
            return "PLAN: comment FAILED, state not advanced"
        phased = _advance(repo_full_name, epic_number, "planner", "PLAN")
        return f"PLAN: posted, {'labelled needs-human' if phased else 'label FAILED'}"
    finally:
        cleanup(workdir)


# --- check_plan_approval -----------------------------------------------------------------

# An explicit sibling-dependency line inside a milestone block: `Depends-on: M1` or
# `Depends-on: #1, #2` -- each reference is the 1-based POSITION of an earlier milestone in
# this same plan (the M1, M2, ... numbering /biffo-feature-plan already uses), NOT a real
# issue number; create_milestone_issues() resolves it once that milestone exists.
DEPENDS_ON_LINE = re.compile(r"^[ \t]*Depends-on:[ \t]*(.+?)[ \t]*$", re.MULTILINE | re.IGNORECASE)
DEPENDS_ON_REF = re.compile(r"(?:M|#)(\d+)", re.IGNORECASE)
# `Repo: owner/repo` (or a bare repo name, resolved under the epic's own owner) -- the
# per-milestone target repo; absent means the epic's own repo.
REPO_LINE = re.compile(r"^[ \t]*Repo:[ \t]*(\S+)[ \t]*$", re.MULTILINE | re.IGNORECASE)
# `Existing: #N` / `Existing: owner/repo#N` -- the milestone IS an already-open issue the epic
# names: no new issue is filed for it (it is only a position other milestones can depend on).
EXISTING_LINE = re.compile(r"^[ \t]*Existing:[ \t]*(?:(?P<repo>[\w.-]+/[\w.-]+))?#(?P<num>\d+)[ \t]*$",
                           re.MULTILINE | re.IGNORECASE)
ISSUE_REF = re.compile(r"(?<![\w./-])(?:(?P<repo>[\w.-]+/[\w.-]+))?#(?P<num>\d+)\b")


def _parse_milestone_blocks(text: str) -> list[tuple[str, str, list[int], str | None, str | None]]:
    matches = list(MILESTONE_HEADER.finditer(text))
    blocks: list[tuple[str, str, list[int], str | None, str | None]] = []
    for i, match in enumerate(matches):
        title = match.group(1).strip()
        start = match.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[start:end]
        body = re.sub(r"\n?VERDICT:\s*\S+\s*$", "", body)
        refs: list[int] = []
        for line in DEPENDS_ON_LINE.finditer(body):
            refs += [int(n) for n in DEPENDS_ON_REF.findall(line.group(1))]
        body = DEPENDS_ON_LINE.sub("", body)
        repo_match = REPO_LINE.search(body)
        target = repo_match.group(1) if repo_match else None
        body = REPO_LINE.sub("", body)
        existing_match = EXISTING_LINE.search(body)
        existing = None
        if existing_match:
            existing = f"{existing_match.group('repo') or ''}#{existing_match.group('num')}"
        body = EXISTING_LINE.sub("", body).strip()
        if title and (body or existing):
            blocks.append((title, body, refs, target, existing))
    return blocks


def parse_plan_comment(text: str) -> list[tuple[str, str]]:
    """Parses '### Milestone: <title>' blocks into (title, body) pairs -- the exact
    format planner.md's own brief requires the planner to use, so a deterministic step
    can parse it without guessing. A trailing 'VERDICT: ...' line on the last milestone's
    body is stripped. A milestone with an empty title or body after stripping is dropped,
    never turned into a real issue with nothing in it. 'Depends-on:' lines are stripped
    from the body too -- see parse_plan_dependencies() for what they mean.
    """
    return [(title, body) for title, body, _, _, _ in _parse_milestone_blocks(text)]


def parse_plan_dependencies(text: str) -> dict[int, list[int]]:
    """{milestone position: [positions it depends on]}, 1-based, over the SAME list
    parse_plan_comment() returns (dropped empty milestones don't count). Only references
    to a strictly EARLIER milestone are kept -- a self, forward, or out-of-range reference
    can never be resolved to an already-created issue and is ignored.
    """
    deps: dict[int, list[int]] = {}
    for position, (_, _, refs, _, _) in enumerate(_parse_milestone_blocks(text), start=1):
        valid = sorted({r for r in refs if 1 <= r < position})
        if valid:
            deps[position] = valid
    return deps


def parse_plan_repos(text: str) -> dict[int, str]:
    """{milestone position: target repo as the planner wrote it}, 1-based, over the SAME
    list parse_plan_comment() returns. Only milestones with a `Repo:` line appear; every
    other milestone belongs in the epic's own repo. Validation (is it a repo this
    pipeline may act on?) is create_milestone_issues()'s job, not the parser's.
    """
    return {
        position: target
        for position, (_, _, _, target, _) in enumerate(_parse_milestone_blocks(text), start=1)
        if target
    }


def parse_plan_existing(text: str, epic_repo: str) -> dict[int, tuple[str, int]]:
    """{milestone position: (repo, number)} for milestones the planner marked `Existing:`
    -- already-open issues that must not be duplicated by a new milestone issue.
    """
    out: dict[int, tuple[str, int]] = {}
    for position, block in enumerate(_parse_milestone_blocks(text), start=1):
        if block[4]:
            repo, _, num = block[4].partition("#")
            out[position] = (repo or epic_repo, int(num))
    return out


def open_referenced_issues(epic_repo: str, text: str) -> dict[tuple[str, int], str]:
    """{(repo, number): title} of the OPEN issues (not PRs) `text` names by `#N` or
    `owner/repo#N`. Anything unreadable or closed is left out (fail open: no filtering).
    """
    found: dict[tuple[str, int], str] = {}
    seen: set[tuple[str, int]] = set()
    enabled = load_enabled_repos() | {epic_repo}
    for m in ISSUE_REF.finditer(text or ""):
        repo = m.group("repo") or epic_repo
        key = (repo, int(m.group("num")))
        if key in seen or repo not in enabled:
            continue
        seen.add(key)
        result = _run(["gh", "issue", "view", str(key[1]), "--repo", repo, "--json", "state,title,url"],
                      env=env_for(repo))
        if result.returncode != 0:
            continue
        try:
            data = json.loads(result.stdout)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and data.get("state") == "OPEN" and "/pull/" not in (data.get("url") or ""):
            found[key] = data.get("title") or ""
    return found


def _norm_title(title: str) -> str:
    return re.sub(r"[\W_]+", " ", title).strip().lower()


def duplicate_milestone_positions(milestones: list[tuple[str, str]],
                                  open_issues: dict[tuple[str, int], str]) -> dict[int, tuple[str, int]]:
    """Deterministic backstop: {position: (repo, number)} of milestones whose title is an
    open referenced issue's title -- they duplicate that issue.
    """
    by_title = {_norm_title(t): k for k, t in open_issues.items() if t}
    dups: dict[int, tuple[str, int]] = {}
    for position, (title, _) in enumerate(milestones, start=1):
        key = by_title.get(_norm_title(title))
        if key:
            dups[position] = key
    return dups


def resolve_milestone_repo(epic_repo: str, target: str | None) -> str | None:
    """The full owner/repo a milestone should be filed in, or None if `target` is not the
    epic's own repo or an enabled repo (fail closed -- never file into a repo the
    planner merely wrote down). A bare name resolves under the epic's own owner.
    """
    if not target:
        return epic_repo
    if "/" not in target:
        target = f"{epic_repo.split('/', 1)[0]}/{target}"
    if target == epic_repo or target in load_enabled_repos():
        return target
    return None


def find_latest_plan_comment(repo_full_name: str, issue_number: int) -> str | None:
    """The most recently posted comment carrying PLAN_COMMENT_MARKER, written by the fleet or an
    owner/maintainer (the biffo-feature-plan skill posts plans as the owner) -- read back
    literally: the finding IS the comment, not a re-summary of it.
    """
    comments = fetch_raw_comments(repo_full_name, issue_number)
    for comment in reversed(trusted_comments(comments, owners=True)):
        body = comment.get("body") or ""
        if PLAN_COMMENT_MARKER in body:
            return body
    return None


def create_milestone_issues(
    repo_full_name: str,
    epic_number: int,
    milestones: list[tuple[str, str]],
    dependencies: dict[int, list[int]] | None = None,
    repos: dict[int, str] | None = None,
    existing: dict[int, tuple[str, int]] | None = None,
) -> list[int | str]:
    """Opens one real issue per milestone (except those in `existing` -- {position: (repo,
    number)} of already-open issues the milestone merely names: no duplicate is filed, and
    a `Depends-on` on that position resolves to the existing issue), body-prefixed with its parent epic -- the
    literal convention fleet v1's own fleet-planner already used, so the existing
    triage/closure machinery picks these up with zero new code.

    Cross-repo (`repos` = {position: target repo}): a milestone is filed in its target
    repo using THAT repo's credentials (env_for(target)). Its parent line becomes the
    fully-qualified `Part of owner/repo#<epic>` (a bare `#N` would name an unrelated issue
    in the target repo); same-repo milestones keep the plain `Part of #N`. A `Depends-on`
    between milestones, in the same repo or across repos, becomes a recorded wait of the new
    issue on the earlier one (wait_on). A target that is neither the epic's repo nor an
    enabled repo is refused (counted as not created, preserved like any failed filing).

    Returns only what was actually created, in order: a plain int for a milestone in the
    epic's own repo, an `owner/repo#N` string for one in another repo (a bare number would
    be ambiguous). A failed `gh issue create` is never silently counted as a success.
    """
    created: list[int | str] = []
    dependencies = dependencies or {}
    repos = repos or {}
    refs_by_position: dict[int, tuple[str, int]] = {}
    existing = existing or {}
    for position, (title, body) in enumerate(milestones, start=1):
        if position in existing:
            refs_by_position[position] = existing[position]
            log(f"epic: milestone {position} ({title!r}) is existing {existing[position][0]}#{existing[position][1]} -- not duplicated")
            continue
        target = resolve_milestone_repo(repo_full_name, repos.get(position))
        if target is None:
            log(f"epic: milestone {position} names repo {repos.get(position)!r}, not the epic's repo or an enabled one -- refused")
            preserve_failed_filing(
                "epic", repo_full_name, title, body,
                subprocess.CompletedProcess([], 1, "", f"refused: repo {repos.get(position)!r} is not enabled"),
            )
            continue
        env = env_for(target)
        parent = f"#{epic_number}" if target == repo_full_name else f"{repo_full_name}#{epic_number}"
        full_body = f"Part of {parent}\n\n{body}"
        args = ["gh", "issue", "create", "--repo", target, "--title", title, "--body", full_body]
        result = _run(args, env=env)
        if result.returncode != 0:
            preserve_failed_filing("epic", target, title, full_body, result)
            continue
        match = re.search(r"/issues/(\d+)", result.stdout.strip())
        if match:
            number = int(match.group(1))
            created.append(number if target == repo_full_name else f"{target}#{number}")
            refs_by_position[position] = (target, number)
            # Sibling dependencies become a recorded wait right after creation. A dependency
            # whose own issue failed to create has no number, and is skipped.
            deps = [f"{ref[0]}#{ref[1]}" for ref in (refs_by_position.get(d) for d in dependencies.get(position, [])) if ref]
            if deps:
                from consumer import waiting
                from consumer.transition import Item

                waiting.wait_on(Item(target, number), deps, f"milestone {position} of {parent}")
    return created


def format_active_comment(created: list[int | str]) -> str:
    links = "\n".join(f"- #{n}" if isinstance(n, int) else f"- {n}" for n in created)
    return (
        f"Approved -- created {len(created)} milestone issue(s):\n\n{links}\n\n"
        "The existing pipeline picks these up like any other issue; nothing further to do "
        f"here until they're all closed.\n\n(via {PRODUCT_NAME}'s planner)"
    )


def _issue_text(repo_full_name: str, issue_number: int) -> str:
    try:
        result = _run(["gh", "issue", "view", str(issue_number), "--repo", repo_full_name, "--json", "title,body"],
                      env=env_for(repo_full_name))
    except RuntimeError:  # no credentials: fail open, no duplicate filtering
        return ""
    if result.returncode != 0:
        return ""
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        return ""
    return f"{data.get('title') or ''}\n{data.get('body') or ''}" if isinstance(data, dict) else ""


PHASE_PLAN = "plan"


def has_milestones(repo_full_name: str, epic_number: int) -> bool:
    """True once the epic's milestones exist: its record holds their conditions (process_plan_approval())."""
    from consumer import waiting

    _, rec = waiting.find_record(Item(repo_full_name, epic_number))
    return bool((rec or {}).get("targets"))


def epic_decision_phase(repo_full_name: str, epic_number: int) -> str | None:
    """PHASE_PLAN when a `needs-human` epic is at its plan DECISION (a plan comment, no milestones yet), else None
    (once its milestones exist an owner comment re-runs its closure check; a reserved decision re-triages as for any
    needs-human issue)."""
    if has_milestones(repo_full_name, epic_number):
        return None
    return PHASE_PLAN if find_latest_plan_comment(repo_full_name, epic_number) is not None else None


def _restore_owner_blocks(milestones: list[tuple[str, str]], epic_body: str,
                          repo_full_name: str, epic_number: int) -> list[tuple[str, str]]:
    """The planner flattens labelled done-when lines into prose, which loses the after-merge check. For each
    milestone whose title matches a block in the epic's own body: if the body's block classifies with live or
    post-merge items and the planner's does not, the body's block is filed instead. A planner-only milestone is
    left unchanged."""
    from consumer.live_done_when import NONE, classify_issue_body

    def key(title: str) -> str:
        return " ".join(title.casefold().split())

    owner = {}
    for title, body, _, _, _ in _parse_milestone_blocks(epic_body):
        owner.setdefault(key(title), body)
    out = []
    for title, body in milestones:
        block = owner.get(key(title))
        if block is not None and classify_issue_body(block).kind != NONE \
                and classify_issue_body(body).kind == NONE:
            log(f"epic: milestone {title!r} of {repo_full_name}#{epic_number} lost its done-when items "
                "in the plan; filing the epic body's block")
            body = block
        out.append((title, body))
    return out




def process_plan_approval(repo_full_name: str, epic_number: int) -> str:
    """The plan DECISION + a bare affirmation (poll.py has checked the author and the comment):
    creates the milestones and makes the epic wait on them, one `item(milestone)` condition each.
    Guards against a repeated approval by confirming the epic is still at the plan DECISION: once
    the conditions are recorded it is `waiting`, and the milestones are never created twice.
    """
    from consumer import waiting

    current = current_issue_labels(repo_full_name, epic_number)
    if current is None:
        return "could not read current labels: left untouched"
    if STATE_NEEDS_HUMAN not in current or epic_decision_phase(repo_full_name, epic_number) != PHASE_PLAN:
        return "not at the plan decision, ignoring"

    plan_comment = find_latest_plan_comment(repo_full_name, epic_number)
    if plan_comment is None:
        return "no plan comment found: left untouched"

    milestones = parse_plan_comment(plan_comment)
    if not milestones:
        return "the plan comment had no parseable milestones: left untouched"

    existing = parse_plan_existing(plan_comment, repo_full_name)
    epic_text = _issue_text(repo_full_name, epic_number)
    if epic_text:
        milestones = _restore_owner_blocks(milestones, epic_text, repo_full_name, epic_number)
        for position, ref in duplicate_milestone_positions(
                milestones, open_referenced_issues(repo_full_name, epic_text)).items():
            existing.setdefault(position, ref)
    created = create_milestone_issues(
        repo_full_name, epic_number, milestones, parse_plan_dependencies(plan_comment),
        parse_plan_repos(plan_comment), existing,
    )
    if not created and existing:
        log(f"epic: every milestone of {repo_full_name}#{epic_number} is an existing issue; none created")
    elif not created:
        return "milestone creation failed for all of them: left untouched"

    post_issue_comment(repo_full_name, epic_number, format_active_comment(created))
    waited = waiting.wait_on(Item(repo_full_name, epic_number, KIND_EPIC), [*created, *existing.values()],
                             f"milestones of {repo_full_name}#{epic_number}")
    return f"created {len(created)} milestone(s) {created}, {'waiting on them' if waited else 'wait FAILED'}"


# --- check_epic_completion ----------------------------------------------------------------

def check_epic_completion(repo_full_name: str, epic_number: int) -> str:
    """A `waiting` epic whose milestones have all met their conditions: the closer checks the epic's own body and
    Done-when (run_epic_closure()). Reads the conditions from the epic's own record, never a search.
    waiting.recheck() calls this whenever any milestone changes, so it is re-checked event-driven for as long as
    the epic stays `waiting`."""
    from consumer import waiting

    labels = current_issue_labels(repo_full_name, epic_number)
    if labels is None:
        return "could not read current labels: left untouched"
    if STATE_WAITING not in labels:
        return "not waiting: left untouched"
    _, rec = waiting.find_record(Item(repo_full_name, epic_number))
    targets = (rec or {}).get("targets", [])
    if not targets:
        # Zero recorded milestones is never read as "complete by default".
        return "no milestones recorded: left untouched"
    unmet = [t for t in targets if not waiting.is_met(t)]
    if unmet:
        return f"{len(unmet)} milestone(s) still open: left untouched"
    return f"all {len(targets)} milestone(s) closed: {run_epic_closure(repo_full_name, epic_number)}"


CLOSURE_RUNNING = "its closure check is already running"
CLOSURE_DEFERRED = "deferred (the poller is draining), runs again at the startup re-check"


def closure_ran(outcome: str) -> bool:
    """False when run_epic_closure()'s `outcome` says the closer did not run."""
    from consumer.closure import CLOSURE_NOT_READ

    return outcome not in (CLOSURE_RUNNING, CLOSURE_DEFERRED, CLOSURE_NOT_READ)


def run_epic_closure(repo_full_name: str, epic_number: int) -> str:
    """The closure check on the epic itself (closure.recheck_closure(): the verifier first for live items, then the
    closer), under the epic's closure lease so it never runs twice at once. Its record is kept: a gap adds a
    milestone to it, and an outcome that parks the epic leaves the milestones recorded, so an owner comment re-runs
    this check rather than re-planning. A draining poller defers it; the startup re-check runs it again."""
    from consumer import lease, pool
    from consumer.closure import recheck_closure

    with lease.hold(lease.closure_lease(repo_full_name, epic_number)) as held:
        if not held:
            return CLOSURE_RUNNING
        try:
            return recheck_closure(repo_full_name, epic_number)
        except pool.AgentDeferred:
            pool.clear_deferred()
            return CLOSURE_DEFERRED


def file_gap_milestone(repo_full_name: str, epic_number: int, title: str, body: str, source: str,
                       target: str | None = None) -> str:
    """Missing work on an epic becomes a new milestone (`Part of #<epic>`), its condition is added to the epic's record
    and the epic returns to `waiting` on it. `source` says who found the gap (the closer's check); `target` is the
    enabled repo the work belongs in when it is not the epic's own (create_milestone_issues files it there)."""
    from consumer import waiting

    created = create_milestone_issues(repo_full_name, epic_number, [(title, body)], **({"repos": {1: target}} if target else {}))
    if not created:
        return "gap milestone filing FAILED: left untouched"
    links = ", ".join(f"#{n}" if isinstance(n, int) else str(n) for n in created)
    post_issue_comment(
        repo_full_name, epic_number,
        f"{source} found missing work -- filed {links} as a milestone and returning this epic to `waiting`.\n\n"
        f"(via {PRODUCT_NAME}'s epic completion check)",
    )
    waited = waiting.wait_on(Item(repo_full_name, epic_number, KIND_EPIC), created,
                             f"gap milestone of {repo_full_name}#{epic_number}")
    return f"gap milestone {created} filed, {'waiting on it' if waited else 'wait FAILED'}"


# --- plan approval ------------------------------------------------------------------------

# A clear acceptance of the plan (poll.py): the whole comment is just the verdict (optionally with a short
# affirmation), e.g. "Accepted, thanks!", "approved", "lgtm".
ACCEPTANCE_COMMENT = re.compile(
    r"^\W*(?:(?:epic|this|it)\s+(?:is\s+)?)?"
    r"(validated?|accepted?|approved?|lgtm|close\s+(?:it|this|the\s+epic)(?:\s+out)?)"
    r"(?:\s*(?:,|-|--|!|\.)?\s*(?:thanks|thank\s+you|thx|great|good|all\s+good))?\W*$",
    re.IGNORECASE,
)


def is_epic_acceptance(comment_body: str | None) -> bool:
    return bool(ACCEPTANCE_COMMENT.match((comment_body or "").strip()))

