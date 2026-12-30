"""Deploys the webhook forwarder Lambda from this repo on poller startup.

Zips webhook/forward.py + webhook/rules.py deterministically, compares the zip's SHA-256
(base64, the format Lambda reports as CodeSha256) with the live function, and updates it
when they differ; keeps the FLEET_BOT_LOGINS env in sync. Never raises and never blocks
the poller: a failure logs a warning and files one (deduplicated) fleet issue.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import subprocess
import zipfile
from pathlib import Path

from consumer import config, intake, reports
from consumer.credentials import env_for

FUNCTION_NAME = config.get().edge_lambda_name  # [aws] edge_lambda_name
FLEET_REPO = config.get().fleet_repo  # [repos] fleet
WEBHOOK_DIR = Path(__file__).resolve().parent.parent / "webhook"
ZIP_FILES = ("forward.py", "rules.py")
ISSUE_TITLE = "Edge forwarder Lambda deploy is failing"
_FIXED_TIME = (2020, 1, 1, 0, 0, 0)


def log(msg: str) -> None:
    print(msg, flush=True)


def build_zip(webhook_dir: Path = WEBHOOK_DIR) -> bytes:
    """Deterministic: fixed order, timestamps, permissions and compression."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for name in sorted(ZIP_FILES):
            info = zipfile.ZipInfo(name, date_time=_FIXED_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            info.create_system = 3
            zf.writestr(info, (Path(webhook_dir) / name).read_bytes())
    return buf.getvalue()


def zip_sha256(data: bytes) -> str:
    return base64.b64encode(hashlib.sha256(data).digest()).decode()


def _file_issue_once(error: str) -> None:
    """Dedupe on the REST list (no search-index lag), serialized by a file lock."""
    if not reports.named(FLEET_REPO, f"filing {ISSUE_TITLE!r}"):
        log(f"edge: not filed: {ISSUE_TITLE}: {error}")
        return
    try:
        from consumer import lease  # noqa: PLC0415
        from consumer.owner_comments import trusted_issues

        with lease.hold("edge-issue", wait=True):
            env = env_for(FLEET_REPO)
            found = subprocess.run(
                ["gh", "issue", "list", "--repo", FLEET_REPO, "--state", "open", "--limit", "200",
                 "--json", "number,title,author,labels"],
                capture_output=True, text=True, timeout=120, env=env,
            )
            if found.returncode != 0:
                log(f"edge: could not list issues, not filing: {found.stderr.strip()[-200:]}")
                return
            # A stranger's issue with this title must not suppress ours; an owner's own report counts.
            ours = trusted_issues(json.loads(found.stdout or "[]"), owners=True)
            if any(i.get("title") == ISSUE_TITLE
                   and intake.may_reuse(FLEET_REPO, i.get("number"), i.get("labels") or []) is True for i in ours):
                return
            subprocess.run(
                intake.create_args(FLEET_REPO, [
                    "gh", "issue", "create", "--repo", FLEET_REPO, "--title", ISSUE_TITLE,
                    "--body", f"`consumer/edge_deploy.py` could not deploy `{FUNCTION_NAME}` on poller startup:\n\n```\n{error}\n```"]),
                capture_output=True, text=True, timeout=120, env=env,
            )
    except Exception as e:  # noqa: BLE001
        log(f"edge: could not file issue: {e}")


def derive_bot_logins() -> str:
    """Comma-separated fleet logins for the edge Lambda's bot list: the App bot plus the
    legacy PAT accounts (kept so history keeps being recognised)."""
    from consumer.owner_comments import KNOWN_FLEET_LOGINS  # noqa: PLC0415

    return ",".join(sorted(KNOWN_FLEET_LOGINS))


def reconcile(client=None, webhook_dir: Path = WEBHOOK_DIR, bot_logins: str | None = None) -> str:
    """Returns 'deployed', 'up-to-date' or 'error'. Never raises."""
    try:
        if client is None:
            import boto3  # noqa: PLC0415

            client = boto3.client("lambda")
        if bot_logins is None:
            bot_logins = os.environ.get("FLEET_BOT_LOGINS")
        if bot_logins is None:
            # Not set by hand: derive live. Empty (nothing resolvable) leaves the Lambda env alone.
            bot_logins = derive_bot_logins() or None
        data = build_zip(webhook_dir)
        sha = zip_sha256(data)
        config = client.get_function_configuration(FunctionName=FUNCTION_NAME)
        changed = False
        if bot_logins is not None:
            variables = dict((config.get("Environment") or {}).get("Variables") or {})
            if variables.get("FLEET_BOT_LOGINS") != bot_logins:
                variables["FLEET_BOT_LOGINS"] = bot_logins
                client.update_function_configuration(FunctionName=FUNCTION_NAME, Environment={"Variables": variables})
                changed = True
                if config.get("CodeSha256") != sha:
                    client.get_waiter("function_updated").wait(FunctionName=FUNCTION_NAME)
        if config.get("CodeSha256") != sha:
            client.update_function_code(FunctionName=FUNCTION_NAME, ZipFile=data)
            changed = True
            log(f"edge: deployed {sha}")
            return "deployed"
        log(f"edge: deployed env only ({sha})" if changed else "edge: up to date")
        return "deployed" if changed else "up-to-date"
    except Exception as e:  # noqa: BLE001 -- must never block the poller
        log(f"edge: WARNING deploy failed: {e}")
        _file_issue_once(str(e))
        return "error"
