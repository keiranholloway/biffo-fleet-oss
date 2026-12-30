"""Edge filter rules: which webhook deliveries are certain no-ops for the poller.

Pure and dependency-free (stdlib only, no boto3, no consumer imports) because it is zipped
into the forwarder Lambda AND imported by consumer/poll.py, which takes its handled-action
constants from here so the two sides cannot drift. Only drops what the poller ignores today;
anything unknown (and `ping`) is forwarded -- fail open.
"""
from __future__ import annotations

HANDLED_ACTIONS = ("opened", "synchronize", "closed")  # pull_request
WORKFLOW_RUN_HANDLED_ACTIONS = ("completed",)
WORKFLOW_RUN_HANDLED_CONCLUSIONS = ("failure", "success")
CHECK_SUITE_HANDLED_ACTIONS = ("completed",)
ISSUE_COMMENT_HANDLED_ACTIONS = ("created",)
ISSUE_HANDLED_ACTIONS = ("opened", "labeled", "edited", "closed")
LABELED_TRIGGERS = ("ready",)


def forwarded_pairs() -> frozenset[str]:
    """Every `event/action` pair should_forward() can forward (`push/*`: any action), built from the
    constants above. The manifest's `event_handlers` must equal this set (a test asserts it), so the
    edge and the poller cannot drift."""
    pairs = {f"pull_request/{a}" for a in HANDLED_ACTIONS}
    pairs |= {f"workflow_run/{a}" for a in WORKFLOW_RUN_HANDLED_ACTIONS}
    pairs |= {f"check_suite/{a}" for a in CHECK_SUITE_HANDLED_ACTIONS}
    pairs |= {f"issue_comment/{a}" for a in ISSUE_COMMENT_HANDLED_ACTIONS}
    pairs |= {f"issues/{a}" for a in ISSUE_HANDLED_ACTIONS}
    pairs.add("push/*")
    return frozenset(pairs)


def is_bot_login(login, user_type, bot_logins=()) -> bool:
    """Bot sender by type, `[bot]` suffix, or membership in the configured fleet logins.
    Unlike the poller's check, a missing login is NOT treated as a bot here (fail open)."""
    if not login:
        return user_type == "Bot"
    return user_type == "Bot" or login.endswith("[bot]") or login in set(bot_logins or ())


def should_forward(event_type, payload, bot_logins=(), intake_label="") -> tuple[bool, str]:
    """Returns (forward, reason). reason is e.g. 'workflow_run/in_progress' when dropping."""
    payload = payload if isinstance(payload, dict) else {}
    action = payload.get("action")
    tag = f"{event_type}/{action}"

    if event_type == "pull_request":
        if action not in HANDLED_ACTIONS:
            return False, tag
    elif event_type == "workflow_run":
        if action not in WORKFLOW_RUN_HANDLED_ACTIONS:
            return False, tag
        conclusion = (payload.get("workflow_run") or {}).get("conclusion")
        if conclusion not in WORKFLOW_RUN_HANDLED_CONCLUSIONS:
            return False, f"{tag}/{conclusion}"
    elif event_type == "check_suite":
        if action not in CHECK_SUITE_HANDLED_ACTIONS:
            return False, tag
    elif event_type == "issue_comment":
        if action not in ISSUE_COMMENT_HANDLED_ACTIONS:
            return False, tag
        user = (payload.get("comment") or {}).get("user") or payload.get("sender") or {}
        if is_bot_login(user.get("login"), user.get("type"), bot_logins):
            return False, f"{tag}/bot"
    elif event_type == "push":
        # Mirror of handle_push_message: only a live push to the default branch matters.
        default_branch = (payload.get("repository") or {}).get("default_branch")
        if payload.get("deleted") is True:
            return False, "push/deleted"
        if not default_branch or payload.get("ref") != f"refs/heads/{default_branch}":
            return False, f"push/{payload.get('ref')}"
    elif event_type == "issues":
        if action not in ISSUE_HANDLED_ACTIONS:
            return False, tag
        label = (payload.get("label") or {}).get("name") or ""
        intake = bool(intake_label) and label.casefold() == intake_label.casefold()
        if action == "labeled" and label not in LABELED_TRIGGERS and not intake:
            return False, f"{tag}/{label}"
    return True, "forward"
