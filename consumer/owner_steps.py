"""The steps of an owner action, worked out once the code it depends on has merged.

A planner writes an owner-only milestone before that code exists, so its steps are guesses. When its dependencies
have closed, work_out() hands the decider what actually merged (the merged PRs' descriptions and diffs), the
checkout and the names of the keys set in the operator's config, and renders its answer as a checklist whose first
line says what the owner needs to do. A value the fleet cannot read is always a "look up X in Y" step. A run without a
verdict follows the shared rule (consumer/no_verdict.py): retried once, then the item waits. With no usable answer
the checklist says so and sends the owner to the merged PRs: it is never empty.
"""

from __future__ import annotations

import re
import subprocess
import sys
import tomllib
from typing import NamedTuple

from consumer import config, no_verdict, waiting
from consumer.credentials import agent_env_for
from consumer.decision import names_fleet_checkout
from consumer.dispatch import (
    ORCHESTRATOR_HOME,
    agent_output_path,
    agent_timeout_for,
    checkout_pr,
    cleanup,
    kill_reason,
    read_result_text,
    run_bounded,
    write_dispatch_status,
)
from consumer.environment_brief import with_safety_rule
from consumer.owner_comments import owner_input
from consumer.pool import AgentDeferred
from consumer.referenced_specs import truncate
from consumer.transition import Item
from verdict.decider_tokens import extract as extract_verdict

LEAD = "**You need to:**"  # the checklist comment's first words (decision_reply.is_proposal() reads them)
MAX_EVIDENCE_CHARS = 60000  # the brief is one command-line argument: the merged work has to stay under its limit
MAX_DIFF_CHARS = 30000
MAX_PR_BODY_CHARS = 4000
MAX_CHECKLIST_CHARS = 50000  # leaves room for the options under GitHub's comment limit

_NEED_LINE = re.compile(r"^[ \t]*\**You need to:?\**:?[ \t]*(\S.*?)[ \t]*$", re.MULTILINE | re.IGNORECASE)
_SECTION = re.compile(r"^###[ \t]+(Steps|Check|Unresolved|Not needed)\b.*$", re.IGNORECASE)
_STEP = re.compile(r"^\d+[.)][ \t]+")
_DOC_PATH = re.compile(r"(^|/)(docs?/|README|CHANGELOG|config\.example)|\.(md|rst|toml|tf|ya?ml)$", re.IGNORECASE)


def log(msg: str) -> None:
    print(msg, flush=True)


class Checklist(NamedTuple):
    need: str
    steps: list[str]  # each a step's text without its number
    check: str
    unresolved: list[tuple[str, str]]  # (what to look up, where)
    not_needed: str


# ------------------------------------------------------------------ what merged


def _order_diff(diff: str) -> str:
    """The diff with docs and configuration files first, cut at MAX_DIFF_CHARS, naming the files cut off."""
    files = [f for f in re.split(r"(?m)^(?=diff --git )", diff) if f.strip()]
    paths = [(re.match(r"diff --git a/(\S+)", f), f) for f in files]
    named = [(m.group(1) if m else "", f) for m, f in paths]
    named.sort(key=lambda pair: 0 if _DOC_PATH.search(pair[0]) else 1)
    shown, left_out, size = [], [], 0
    for path, text in named:
        if size + len(text) <= MAX_DIFF_CHARS:
            shown.append(text)
            size += len(text)
        else:
            if not shown:
                shown.append(text[:MAX_DIFF_CHARS] + "\n[... truncated]\n")
                size = MAX_DIFF_CHARS
            left_out.append(path)
    note = f"\n[diff cut: read these in the checkout: {', '.join(p for p in left_out if p)}]" if left_out else ""
    return "".join(shown) + note


def _merged_prs(repo: str, number: int) -> list[dict] | None:
    """The merged PRs that deliver `repo`#`number` (the PR itself when the number is one); None when unreadable."""
    info = waiting.read_target((repo, number))
    if not isinstance(info, dict):
        return None
    if info["is_pr"]:
        pr = waiting._gh_json(repo, ["pr", "view", str(number), "--repo", repo, "--json", "number,title,body,state"])
        if not isinstance(pr, dict):
            return None
        return [pr] if str(pr.get("state", "")).upper() == "MERGED" else []
    rows = waiting._gh_json(
        repo,
        [
            "pr",
            "list",
            "--repo",
            repo,
            "--state",
            "merged",
            "--search",
            f"#{number}",
            "--limit",
            "50",
            "--json",
            "number,title,body",
        ],
    )
    if not isinstance(rows, list):
        return None
    pattern = re.compile(waiting._CLOSING_REF.format(n=number), re.IGNORECASE)
    return [pr for pr in rows if pattern.search(f"{pr.get('title') or ''}\n{pr.get('body') or ''}")]


def merged_work(deps: list[tuple[str, int]]) -> tuple[str, list[str], list[tuple[str, str]]]:
    """(text for the brief, `owner/repo#N` of each merged PR read, (what, where) of everything unreadable)."""
    parts: list[str] = []
    prs_read: list[str] = []
    unread: list[tuple[str, str]] = []
    for repo, number in deps:
        ref = f"{repo}#{number}"
        prs = _merged_prs(repo, number)
        if prs is None:
            unread.append((f"what merged for {ref}", f"https://github.com/{repo}/issues/{number}"))
            continue
        if not prs:
            parts.append(f"--- {ref}: closed, with no merged PR that references it")
        for pr in prs:
            name = f"{repo}#{pr.get('number')}"
            result = waiting._gh(repo, ["pr", "diff", str(pr.get("number")), "--repo", repo])
            if result is None or result.returncode != 0:
                unread.append((f"the changes in {name}", f"https://github.com/{repo}/pull/{pr.get('number')}/files"))
                diff = "(the diff could not be read)"
            else:
                diff = _order_diff(result.stdout)
            prs_read.append(name)
            parts.append(
                f"--- merged PR {name} (for {ref}): {pr.get('title') or ''}\n"
                f"{truncate(pr.get('body') or '', MAX_PR_BODY_CHARS)}\n\nDiff:\n{diff}"
            )
    return truncate("\n\n".join(parts), MAX_EVIDENCE_CHARS), prs_read, unread


# ------------------------------------------------------------------ the operator's setup


def operator_setup() -> str:
    """Where the operator's config file is and which keys it sets: names only, never a value."""
    path = config.config_path()
    try:
        doc = tomllib.loads(path.read_text())
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return f"The operator's config file ({path}) could not be read."
    lines: list[str] = []

    def walk(table: dict, name: str) -> None:
        keys = [k for k, v in table.items() if not isinstance(v, dict)]
        if name:
            lines.append(f"[{name}] sets: {', '.join(keys) or '(nothing)'}")
        for key, value in table.items():
            if isinstance(value, dict):
                walk(value, f"{name}.{key}" if name else key)

    walk(doc, "")
    return f"The operator's config file is {path}. Keys it sets (values withheld):\n" + "\n".join(lines)


# ------------------------------------------------------------------ the agent


@with_safety_rule
def build_brief(title: str, body: str, workdir, evidence: str, setup: str, owner_comments_text: str = "") -> str:
    return (
        f"The repository to read is checked out at: {workdir}\n\n"
        "Write an OWNER-ACTION CHECKLIST (see your instructions' section of that name), not decision options. The "
        "code this action depends on has merged. Work out the concrete steps from what merged and from the "
        "operator's setup below. The item's own steps were written before that code existed: check every one.\n\n"
        f"Item (title + body):\nTitle: {title}\n\n{body}{owner_comments_text}\n\n"
        f"What merged:\n{evidence or '(no dependency is recorded for this item)'}\n\n"
        f"The operator's setup:\n{setup}"
    )


def run_steps_agent(
    workdir, brief: str, repo_full_name: str, timeout: int | None = None, result: dict | None = None
) -> str | None:
    """The decider's final message when it ended with its verdict, else None, with result["cause"] naming why
    (one of no_verdict.CAUSES)."""
    result = {} if result is None else result
    timeout = timeout or agent_timeout_for(repo_full_name)
    output_path = agent_output_path("decider")
    try:
        try:
            run = run_bounded(
                [sys.executable, "-m", "consumer.runner", "decider", brief, str(output_path), str(workdir)],
                cwd=ORCHESTRATOR_HOME,
                env=agent_env_for(repo_full_name),
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as e:
            log(f"owner_steps: decider {kill_reason(e, timeout)}")
            result["cause"] = no_verdict.cause_of_kill(e)
            return None
        if run.returncode != 0 or not output_path.exists():
            result["cause"] = no_verdict.NO_OUTPUT
            return None
        text = read_result_text(output_path)
        if extract_verdict(text) != "OPTIONS":
            result["cause"] = no_verdict.NO_VERDICT_LINE
            return None
        return text
    finally:
        cleanup(output_path.parent)


# ------------------------------------------------------------------ parsing and rendering


def _clean(text: str) -> str:
    """Agent text made safe to post as the fleet: no hidden markers, verdict line or option header."""
    text = waiting.sanitize_text(text or "").replace("<!--", "").replace("-->", "")
    return re.sub(r"(?m)^[ \t]*(?:VERDICT:|### Option:).*$", "", text)


def parse_checklist(text: str | None) -> Checklist | None:
    """None unless the text has a "You need to:" line, at least one numbered step and a check."""
    text = _clean(text or "")
    need = _NEED_LINE.search(text)
    if not need or names_fleet_checkout(text):
        return None
    sections: dict[str, list[str]] = {}
    current, fenced = None, False
    for line in text.splitlines():
        if line.strip().startswith(("```", "~~~")):
            fenced = not fenced
        header = None if fenced else _SECTION.match(line)
        if header:
            current = header.group(1).lower()
            sections[current] = []
        elif current:
            sections[current].append(line)
    steps: list[str] = []
    fenced = False
    for line in sections.get("steps", []):
        if not fenced and _STEP.match(line):
            steps.append(_STEP.sub("", line))
        elif steps:
            steps[-1] += "\n" + line
        if line.strip().startswith(("```", "~~~")):
            fenced = not fenced
    unresolved = []
    for line in sections.get("unresolved", []):
        entry = re.sub(r"^[ \t]*(?:[-*]|\d+[.)])[ \t]+", "", line).strip()
        if entry and entry.lower().rstrip(".") not in ("none", "nothing"):
            what, _, where = entry.partition("|")
            unresolved.append((what.strip(), where.strip()))
    check = "\n".join(sections.get("check", [])).strip()
    if not steps or not check:
        return None
    return Checklist(
        need.group(1).strip("* "),
        [s.rstrip() for s in steps],
        check,
        unresolved,
        "\n".join(sections.get("not needed", [])).strip(),
    )


def lookup_step(what: str, where: str) -> str:
    place = where or "the item and the merged PRs (the fleet could not tell where)"
    return f"**Look up** {what.rstrip('.')} in {place.rstrip('.')}."


def _numbered(steps: list[str]) -> str:
    out = []
    for number, step in enumerate(steps, start=1):
        lead = f"{number}. "
        first, *rest = step.split("\n")
        # continuation lines stay inside their list item: an unindented one is indented under it
        out.append(
            "\n".join([lead + first] + [r if not r.strip() or r.startswith(" ") else " " * len(lead) + r for r in rest])
        )
    return "\n".join(out)


def render(checklist: Checklist, prs: list[str]) -> str:
    steps = [lookup_step(*u) for u in checklist.unresolved] + checklist.steps
    parts = [
        f"{LEAD} {checklist.need}",
        f"### Steps\n{_numbered(steps)}",
        f"### Check that it is done\n{checklist.check}",
    ]
    if checklist.not_needed:
        parts.append(f"### Not needed, or different from the item's own text\n{checklist.not_needed}")
    if prs:
        parts.append(f"Worked out from what merged: {', '.join(prs)}.")
    return "\n\n".join(parts)


def fallback(repo: str, number: int, body: str, prs: list[str], unread: list[tuple[str, str]]) -> Checklist:
    """The checklist when the agent gave none: every step is something to look up, and says so."""
    where = ", ".join(prs) if prs else f"the checkout of {repo} and its docs"
    unresolved = [
        *unread,
        (
            "the exact files, keys, values and commands this action needs",
            f"{where} (the fleet could not work them out)",
        ),
    ]
    quoted = "\n".join(f"> {line}".rstrip() for line in _clean(truncate(body, 6000)).strip().splitlines())
    return Checklist(
        f"carry out this item's action by hand: the fleet could not work out the exact steps for {repo}#{number}.",
        [
            "Carry out the action the item describes, using what you looked up. Its text, written before the code "
            "merged and not verified since:\n\n" + quoted
        ],
        "Compare the result with the item's done-when, and post what you observed here.",
        unresolved,
        "",
    )


def work_out(item: Item, title: str, body: str, default_branch: str, deps: list[tuple[str, int]]) -> str:
    """The checklist comment text for an owner action; or, when the decider ended without a verdict twice and the
    item now waits, the no_verdict.waited() outcome (it starts with no_verdict.WAITING_PREFIX), and nothing is to
    be posted. Never raises, except pool.AgentDeferred (nothing is posted for a run that never happened)."""
    prs: list[str] = []
    unread: list[tuple[str, str]] = []
    checklist = None
    try:
        # a gap this item waited on after a run without a verdict is not code the action depends on
        gaps = no_verdict.gap_targets(waiting.as_unknown(waiting.find_record(item)[1]))
        evidence, prs, unread = merged_work([d for d in deps if d not in gaps])
        workdir = checkout_pr(item.repo, default_branch)
        try:
            write_dispatch_status(workdir, item.repo, item.number, "deciding")
            owner = owner_input(item)
            owner_text = owner.section()
            brief = build_brief(title, body, workdir, evidence, operator_setup(), owner_text)
            settled = no_verdict.settle(
                item,
                "decider",
                no_verdict.input_key(title, body, owner.inputs()),
                lambda timeout, result: run_steps_agent(workdir, brief, item.repo, timeout=timeout, result=result),
                missing=lambda text: False,  # no text is a missing verdict only when the run names a cause
                unrun=None,
            )
            if settled.waiting:
                return settled.waiting
            checklist = parse_checklist(settled.value)
        finally:
            cleanup(workdir)
    except AgentDeferred:
        raise
    except Exception as e:  # noqa: BLE001 -- the owner still gets a checklist that says what to look up
        log(f"owner_steps: could not work out the steps for {item.repo}#{item.number}: {e!r}")
    if checklist is None:
        checklist = fallback(item.repo, item.number, body, prs, unread)
    else:
        named = {what for what, _ in checklist.unresolved}
        checklist = checklist._replace(unresolved=[u for u in unread if u[0] not in named] + checklist.unresolved)
    return truncate(render(checklist, prs), MAX_CHECKLIST_CHARS)
