"""The single canonical label registry biffo-fleet is allowed to apply. Exists to prevent
a look-alike label such as `needs-decision` (already in use elsewhere in a repo with its
own separate lifecycle) being applied instead of the ADR-0019 `needs-human` state because
it reads as a better semantic fit. That would silently drop the issue out of
`ALL_ISSUE_STATE_LABELS`, so the closure check's own skip logic would no longer recognise
it as already-triaged -- risking a stale-backlog closer re-dispatching against an issue
this pipeline had already investigated.

Every label-mutating call site in this codebase -- and any one-off manual action taken
outside it, including a bare `gh issue edit`/`gh pr edit` -- should check a label against
this registry first. "Be careful next time" is exactly what this exists to make structurally
unnecessary: relying on memory alone is named as the actual cause of the same class of pain
in fleet v1.

issue_state.py's ALL_ISSUE_STATE_LABELS (issues and PRs) remains the sole
owner of its own mutually-exclusive state set (this module only reads them) -- adding a
label here does not, by itself, make it a tracked STATE; it only means applying it isn't a
mistake.
"""
from __future__ import annotations
from consumer.branding import PRODUCT_NAME

import subprocess

from consumer.credentials import env_for
from consumer.epic_state import STATE_EPIC
from consumer.issue_state import ALL_ISSUE_STATE_LABELS

# Legitimate, already-established labels that are markers, not a mutually-exclusive STATE --
# each has a real, specific, deliberate reason to exist outside the state machines above.
CANONICAL_MARKER_LABELS = frozenset({
    "closed-by-fleet",    # closure.py's own marker on an issue it closed itself
    "deploy-failure",     # deploy_watch.py's own marker on an issue it filed for a failed deploy run
    STATE_EPIC,           # persistent "this issue is an epic" marker -- epic_state.py owns it
})

# Prefix labels (a label family, not a fixed name). None today: the old dependency-label family was retired by the
# waiting record (consumer/waiting.py).
CANONICAL_LABEL_PREFIXES: tuple[str, ...] = ()

CANONICAL_LABELS = ALL_ISSUE_STATE_LABELS | CANONICAL_MARKER_LABELS


def is_canonical_label(label: str) -> bool:
    return label in CANONICAL_LABELS or any(label.startswith(prefix) for prefix in CANONICAL_LABEL_PREFIXES)


def assert_canonical_label(label: str) -> None:
    """Raises loudly rather than let a non-canonical label slip through silently -- see
    the module docstring for the mistake this exists to make structurally impossible.
    """
    if not is_canonical_label(label):
        raise ValueError(
            f"{label!r} is not a canonical {PRODUCT_NAME} label.\n"
            f"Canonical exact labels: {sorted(CANONICAL_LABELS)}\n"
            f"Canonical prefixes: {list(CANONICAL_LABEL_PREFIXES)}\n"
            "If this label concept is genuinely new, add it to consumer/labels.py "
            "deliberately -- never apply it ad hoc, and never reach for a label from "
            "another system (e.g. the old fleet) just because it already exists."
        )


def _run(args: list[str], env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, env=env, capture_output=True, text=True)


def apply_label(repo_full_name: str, number: int, label: str, *, kind: str = "issue") -> bool:
    """The one sanctioned way to add a single canonical label to an issue or PR outside
    the mutually-exclusive state machines (transition() owns every
    state label -- use it for a state transition; use this for a marker like `closed-by-fleet`, or for any one-off manual
    action that would otherwise reach for a bare `gh issue edit`/`gh pr edit`).
    """
    assert_canonical_label(label)
    from consumer.bounds import enforce

    if not enforce("labels", label, "apply_label", repo_full_name, number):
        return False
    entity = "pr" if kind == "pr" else "issue"
    result = _run(
        ["gh", entity, "edit", str(number), "--repo", repo_full_name, "--add-label", label],
        env=env_for(repo_full_name),
    )
    return result.returncode == 0
