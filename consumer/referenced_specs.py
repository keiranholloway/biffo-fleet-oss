"""Resolves the issues an issue body explicitly points to as its spec (`#N`, `owner/repo#N`,
"see #N", "re-filed from #N", "original: #N"), so triage and the implementer can read a spec
that lives in another issue instead of parking NOT_READY (e.g. a
re-filing note pointing at another issue, which held the real spec).

Bounded on purpose: one level only (a referenced body's own references are never followed), at
most MAX_REFERENCES issues, each body truncated to MAX_BODY_CHARS.
"""
from __future__ import annotations

import json
import re
import subprocess

from consumer.credentials import env_for

MAX_REFERENCES = 3
MAX_BODY_CHARS = 6000

_REF_PATTERN = re.compile(r"(?<![\w/#])(?:([A-Za-z0-9][\w.-]*/[\w.-]+))?#(\d+)\b")
_URL_PATTERN = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/issues/(\d+)\b")


def extract_references(body: str | None, repo_full_name: str, issue_number: int | None = None) -> list[tuple[str, int]]:
    """Distinct (repo, number) pairs in order of first appearance, excluding the issue itself,
    capped at MAX_REFERENCES. A bare `#N` means repo_full_name.
    """
    if not body:
        return []
    found: list[tuple[int, str, int]] = []
    for m in _REF_PATTERN.finditer(body):
        found.append((m.start(), m.group(1) or repo_full_name, int(m.group(2))))
    for m in _URL_PATTERN.finditer(body):
        found.append((m.start(), m.group(1), int(m.group(2))))
    found.sort()
    refs: list[tuple[str, int]] = []
    for _, repo, num in found:
        if repo.lower() == repo_full_name.lower() and num == issue_number:
            continue
        if any(r[0].lower() == repo.lower() and r[1] == num for r in refs):
            continue
        refs.append((repo, num))
        if len(refs) >= MAX_REFERENCES:
            break
    return refs


def truncate(text: str, limit: int = MAX_BODY_CHARS) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit] + "\n[... truncated]"


def fetch_issue(repo: str, number: int) -> dict | None:
    """The referenced issue, or None when it could not be read (callers list it as unreadable, never omit it)."""
    try:
        result = subprocess.run(
            ["gh", "issue", "view", str(number), "--repo", repo, "--json", "title,body,state,stateReason"],
            env=env_for(repo), capture_output=True, text=True,
        )
    except (OSError, subprocess.SubprocessError, RuntimeError):  # RuntimeError: no token for the repo's owner
        return None
    if result.returncode != 0:
        return None
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return None


def format_referenced_specs_section(specs: list[dict]) -> str:
    """specs: [{"repo", "number", "title", "body", "state", "stateReason"}], or {"repo", "number", "unread": True}
    for a spec that could not be read (listed as "(could not be read)"). Empty string when
    there are none, so an issue with no references reads exactly as before.
    """
    if not specs:
        return ""
    parts = []
    for s in specs:
        if s.get("unread"):  # not omitted: the reader is told the spec exists and was not seen
            parts.append(f"--- {s['repo']}#{s['number']}: (could not be read)")
            continue
        state = (s.get("state") or "").upper()
        reason = s.get("stateReason") or ""
        status = f"{state} ({reason})" if state and reason else state
        parts.append(
            f"--- {s['repo']}#{s['number']} [{status}]: {s.get('title') or ''}\n{truncate(s.get('body') or '')}"
        )
    return "\n\nReferenced specs (read-only context):\n\n" + "\n\n".join(parts)


def fetch_referenced_specs_section(repo_full_name: str, issue_number: int, issue_body: str | None) -> str:
    """Never raises. A reference that could not be read is listed as "(could not be read)", not omitted."""
    specs = []
    try:
        for repo, num in extract_references(issue_body, repo_full_name, issue_number):
            data = fetch_issue(repo, num)
            specs.append({"repo": repo, "number": num, **data} if data else {"repo": repo, "number": num, "unread": True})
    except Exception:
        return ""
    return format_referenced_specs_section(specs)
