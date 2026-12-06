"""What the fleet's GitHub App must be: its permissions and webhook events, declared once.

`biffo-fleet init` builds the App manifest from these lists and `biffo-fleet doctor` checks an installed
App against them, so the two can never drift apart. The webhook events are the ones the poller routes
(`event_handlers` in fleet-bounds.yml).
"""
from __future__ import annotations

PERMISSIONS: dict[str, str] = {
    "metadata": "read",
    "contents": "write",
    "issues": "write",
    "pull_requests": "write",
    "actions": "write",
    "workflows": "write",
    "checks": "read",
    "statuses": "read",
    "administration": "read",
    "security_events": "read",  # "Code scanning alerts": the CodeQL merge gate (decide)
}

EVENTS: tuple[str, ...] = (
    "check_suite",
    "issue_comment",
    "issues",
    "pull_request",
    "push",
    "workflow_run",
)

_LEVEL = {"read": 1, "write": 2}


def missing_permissions(granted: dict) -> list[str]:
    """`name:level` for every declared permission the `granted` mapping lacks (or grants too weakly)."""
    return [f"{k}:{v}" for k, v in PERMISSIONS.items() if _LEVEL.get(granted.get(k), 0) < _LEVEL[v]]


def manifest(name: str, homepage: str, redirect_url: str, webhook_url: str | None = None) -> dict:
    """The GitHub App manifest (https://docs.github.com/apps/sharing-github-apps/registering-a-github-app-from-a-manifest)."""
    out: dict = {
        "name": name,
        "url": homepage,
        "redirect_url": redirect_url,
        "public": False,
        "default_permissions": dict(PERMISSIONS),
        "default_events": list(EVENTS),
    }
    if webhook_url:
        out["hook_attributes"] = {"url": webhook_url, "active": True}
    return out
