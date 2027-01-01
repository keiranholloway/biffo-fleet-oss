"""The target repo's own conventions for the PRs the fleet opens: its title format and its PR template
(biffo-fleet#1408). The title is also the commit subject and the squash-merge subject.

The template is `[pr.template]`'s path for the repo, else the first of TEMPLATE_PATHS in its checkout. The
implementer fills it in; the fleet puts what it wrote in the PR body. `[pr.title_format]` overrides the title;
without it, a repo with a contributing guide gets the title the implementer wrote to that guide.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from consumer import config

TEMPLATE_PATHS = (
    ".github/pull_request_template.md", ".github/PULL_REQUEST_TEMPLATE.md", "pull_request_template.md",
    "PULL_REQUEST_TEMPLATE.md", "docs/pull_request_template.md", "docs/PULL_REQUEST_TEMPLATE.md",
)
GUIDE_PATHS = ("CONTRIBUTING.md", ".github/CONTRIBUTING.md", "docs/CONTRIBUTING.md")
BODY_OPEN, BODY_CLOSE = "<pr-body>", "</pr-body>"
# `type`, `type(scope)`, `type!` -- the types of @commitlint/config-conventional.
_CONVENTIONAL = re.compile(
    r"^((?:build|chore|ci|docs|feat|fix|perf|refactor|revert|style|test)(?:\([^()]*\))?!?):\s*(\S.*)$", re.IGNORECASE)
_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
# GitHub closes the issue named after one of these on merge; the fleet's closer decides that, never the body.
_CLOSING = re.compile(
    r"\b(close[sd]?|fix(?:es|ed)?|resolve[sd]?)(:[ \t]*|[ \t]+)"
    r"((?:(?:[\w.-]+/[\w.-]+)?#|GH-)\d+|https?://github\.com/[\w.-]+/[\w.-]+/(?:issues|pull)/\d+)",
    re.IGNORECASE)
# A commit-msg hook's commitlint names the rule it refused the subject for.
_SUBJECT_RULE = re.compile(r"\[(?:subject|header|type|scope)-[a-z-]+\]")


@dataclass(frozen=True)
class Conventions:
    title_format: str = ""  # [pr.title_format] for this repo
    template: str = ""  # the PR template's text
    guide: str = ""  # the contributing guide's path in the checkout

    @property
    def documented(self) -> bool:
        return bool(self.template or self.guide)

    def title(self, written: str, issue_title: str, issue_number: int) -> str:
        """The PR title, from the one the implementer wrote (or "") and the issue's."""
        source = " ".join((written or issue_title).split())
        match = _CONVENTIONAL.match(source)
        kind, subject = match.groups() if match else ("feat", source)
        if self.title_format:
            values = {"{title}": source, "{type}": kind, "{subject}": subject, "{issue}": str(issue_number)}
            return re.sub("|".join(map(re.escape, values)), lambda m: values[m.group()], self.title_format)
        if written and self.guide:  # written to the repo's documented convention: as it is
            return source
        return f"{kind}: {subject}"  # never a second prefix on a title that has one


def _first_file(workdir: Path, paths: tuple[str, ...]) -> Path | None:
    root = workdir.resolve()
    for rel in paths:
        path = (workdir / rel).resolve()
        if path.is_relative_to(root) and path.is_file():  # a symlink out of the checkout is never read
            return path
    return None


def load(workdir: Path, repo_full_name: str) -> Conventions:
    """The conventions of the repo checked out at `workdir`. Read before the implementer runs, so an edit it makes
    to the template or guide does not change what its own PR is held to."""
    cfg = config.get()
    configured = cfg.pr_templates.get(repo_full_name)
    template = _first_file(workdir, (configured,) if configured else TEMPLATE_PATHS)
    if configured and template is None:
        print(f"pr_conventions: {repo_full_name}: [pr.template] {configured} is not a file in the repo", flush=True)
    guide = _first_file(workdir, GUIDE_PATHS)
    return Conventions(
        title_format=cfg.pr_title_formats.get(repo_full_name, ""),
        template=template.read_text(errors="replace").strip() if template else "",
        guide=str(guide.relative_to(workdir.resolve())) if guide else "",
    )


def brief_section(conventions: Conventions) -> str:
    """What the implementer is asked to write so the PR follows the repo's conventions, or ""."""
    if not conventions.documented:
        return ""
    text = "\n\n## This repo's PR conventions\n\n"
    if conventions.guide:
        text += f"Read `{conventions.guide}` in the checkout and follow it. "
    text += (
        "In your final message, add a `### PR title` heading followed by one line: the PR title, in the format the "
        "repo documents (Conventional Commits, `type(scope): summary`, if it documents none). It is also the squash "
        "commit's subject.\n"
    )
    if conventions.template:
        text += (
            f"\nAlso fill in the repo's PR template below and put the result in your final message between a line "
            f"`{BODY_OPEN}` and a line `{BODY_CLOSE}`. Keep every heading, answer each section from what you actually "
            "did and ran, and tick only checklist items that are true. Do not add `Refs` or closing keywords (the "
            f"fleet adds the reference).\n\nThe template:\n\n````markdown\n{conventions.template}\n````\n"
        )
    return text


def extract_body(full_text: str) -> str:
    """The filled template the implementer put between the `<pr-body>` lines (the last such block), or ""."""
    found, current = "", None
    for line in full_text.splitlines():
        if line.strip() == BODY_OPEN:
            current = []
        elif line.strip() == BODY_CLOSE and current is not None:
            found, current = "\n".join(current).strip(), None
        elif current is not None:
            current.append(line)
    return found


def _headings(text: str) -> set[str]:
    return {line.strip().lower() for line in _COMMENT.sub("", text).splitlines() if re.match(r"\s*#{1,6}\s", line)}


def refused_subject(failure: str) -> bool:
    """True when a commit failed on a commit-message rule about its subject line."""
    return bool(_SUBJECT_RULE.search(failure))


def neutralise_closing(text: str) -> str:
    """`text` with no live closing keyword: the reference after one is put in a code span. Safe to apply twice."""
    return _CLOSING.sub(r"\1\2`\3`", text)


def filled_template(template: str, written: str) -> str:
    """The body section for a repo with a template: what the implementer wrote when it keeps every heading of the
    template, else the template itself, marked as not filled in (never a body that drops the template's sections)."""
    if written and _headings(template) <= _headings(written):
        return written
    note = f"_The implementer did not fill in this repo's PR template._\n\n{template}"
    return f"{written}\n\n{note}" if written else note
