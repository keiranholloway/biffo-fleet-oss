"""GitHub App authentication for the fleet: every fleet write is made as `biffo-fleet[bot]`.

Ported from the old fleet's bin/gh_app_token.py. Stdlib only: `openssl` signs the RS256 JWT
and `urllib` does the HTTP (no PyJWT). The App id, slug, bot user id and key path come from
the operator's config file (consumer.config), deliberately NOT FLEET_* environment variables
(ADR-0020 moratorium). Installation ids are discovered through `GET /app/installations` and cached.

Fail closed: any failure raises AppAuthError. Nothing here (or its callers) ever falls back
to a PAT file or the gh keyring.
"""
from __future__ import annotations

import base64
import calendar
import json
import os
import stat
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from consumer import config

API = "https://api.github.com"
_cfg = config.get()
APP_ID = _cfg.app_id
APP_SLUG = _cfg.app_slug
BOT_LOGIN = _cfg.bot_login
BOT_USER_ID = _cfg.bot_user_id
BOT_EMAIL = _cfg.bot_email
KEY_PATH = _cfg.key_path
OWNER_LOGIN = _cfg.owner_login  # the human owner of the estate (the first of the configured owner logins)
# Static owner -> installation id seed from the config; any other owner is discovered (see installations()).
INSTALLATIONS = dict(_cfg.installations)
# The operator's opt-in additions to the read-only token, "owner" or "owner/repo" -> names ([agents] config).
READONLY_EXTRA_PERMISSIONS = dict(_cfg.readonly_extra_permissions)
# How long a discovered installation list is trusted before GET /app/installations is asked again.
DISCOVERY_TTL = 3600
# checks/administration read: without them decide() could not read check results or branch
# protection, both lookups failed open as "pending", and for about 15 hours no red PR reached
# the builder. Refuse to start instead. (security_events read, "Code scanning alerts", is not required: without it
# the CodeQL gate fails closed and holds the merge, and `doctor` reports it. One gate's permission stops no fleet.)
REQUIRED_PERMISSIONS = {"workflows": "write", "checks": "read", "administration": "read", "actions": "write"}
_LEVEL = {"read": 1, "write": 2}
READONLY_PERMISSIONS = {
    "contents": "read", "issues": "read", "pull_requests": "read", "actions": "read", "metadata": "read",
    # Without these an agent's `gh pr checks` / statusCheckRollup fails "Resource not
    # accessible by integration", so a builder can't see which check failed.
    "checks": "read", "statuses": "read",
}
# Refresh a cached token this many seconds before it expires: longer than the longest push (a heavy pre-push
# hook, implement.HEAVY_HOOK_PUSH_TIMEOUT_SECONDS), so a token never expires mid-push (an
# HTTP 401 followed a 9-minute pre-push gate under the old 300s margin).
EXPIRY_MARGIN = 1200


class AppAuthError(RuntimeError):
    """Minting or verifying App credentials failed. Callers must refuse the write."""


class NoInstallationError(AppAuthError):
    """The App's installations were listed and `owner` has none: the one failure a public read can work around."""


_cache: dict = {}
_lock = threading.Lock()


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def mint_jwt(app_id: str | None = None, key_path: Path | str | None = None, now: float | None = None) -> str:
    """A 10-minute RS256 JWT. `iat` is backdated 60s (GitHub rejects a future `iat`)."""
    app_id = APP_ID if app_id is None else app_id
    key_path = KEY_PATH if key_path is None else key_path
    if not os.path.isfile(key_path):
        raise AppAuthError(f"no GitHub App private key at {key_path}")
    mode = stat.S_IMODE(os.stat(key_path).st_mode)
    if mode & 0o077:
        raise AppAuthError(f"{key_path} is mode {mode:04o} (group/world accessible); chmod 600 it")
    t = int(time.time() if now is None else now)
    header = _b64(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload = _b64(json.dumps({"iat": t - 60, "exp": t + 600, "iss": app_id}, separators=(",", ":")).encode())
    signing_input = f"{header}.{payload}".encode()
    try:
        proc = subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(key_path)],
                              input=signing_input, capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        raise AppAuthError(f"openssl signing failed: {e}") from e
    if proc.returncode != 0:
        raise AppAuthError(f"openssl refused to sign the JWT (exit {proc.returncode}): "
                           f"{proc.stderr.decode(errors='replace').strip()}")
    return f"{header}.{payload}.{_b64(proc.stdout)}"


def _api(path: str, token: str, method: str = "GET", body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"{API}{path}", method=method, data=data)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    req.add_header("User-Agent", "biffo-fleet")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        raise AppAuthError(f"{method} {path} failed: HTTP {e.code} {e.read().decode(errors='replace')[:300]}") from e
    except (OSError, ValueError) as e:
        raise AppAuthError(f"{method} {path} failed: {e}") from e


def _api_list(path: str, token: str) -> list:
    """GET a JSON array (paginated by `per_page=100`, following `page=`)."""
    out: list = []
    for page in range(1, 11):
        got = _api(f"{path}{'&' if '?' in path else '?'}per_page=100&page={page}", token)
        if not isinstance(got, list):
            return out
        out.extend(got)
        if len(got) < 100:
            break
    return out


def discover_installations(force: bool = False) -> dict:
    """{account login: installation id} for every installation of the App, from `GET /app/installations`.
    Cached for DISCOVERY_TTL; a failed lookup raises AppAuthError (never a stale guess)."""
    with _lock:
        hit = _cache.get(("installations",))
        if hit and not force and hit[1] > time.time():
            return dict(hit[0])
    found = {}
    for inst in _api_list("/app/installations", mint_jwt()):
        try:
            found[inst["account"]["login"]] = int(inst["id"])
        except (KeyError, TypeError, ValueError):
            continue
    with _lock:
        _cache[("installations",)] = (found, time.time() + DISCOVERY_TTL)
    return dict(found)


def installations() -> dict:
    """Every owner the App is installed on: the configured seed plus whatever discovery finds."""
    out = dict(INSTALLATIONS)
    if not out:
        out.update(discover_installations())
    return out


def _installation_id(owner: str) -> int:
    if owner in INSTALLATIONS:
        return INSTALLATIONS[owner]
    try:
        return discover_installations()[owner]
    except KeyError:
        raise NoInstallationError(f"the GitHub App has no installation for owner '{owner}'") from None


def _expiry_epoch(expires_at: str) -> float:
    return calendar.timegm(time.strptime(expires_at, "%Y-%m-%dT%H:%M:%SZ"))


def _mint(installation_id: int, body: dict | None) -> tuple[str, float]:
    got = _api(f"/app/installations/{installation_id}/access_tokens", mint_jwt(), method="POST", body=body)
    try:
        return got["token"], _expiry_epoch(got["expires_at"])
    except (KeyError, ValueError, TypeError) as e:
        raise AppAuthError(f"malformed access_tokens response: {e!r}") from e


def installation_token(owner: str) -> str:
    """The org's full-scope installation token, cached until shortly before it expires."""
    iid = _installation_id(owner)
    with _lock:
        hit = _cache.get(("full", iid))
        if hit and hit[1] - time.time() > EXPIRY_MARGIN:
            return hit[0]
        token, expiry = _mint(iid, None)
        _cache[("full", iid)] = (token, expiry)
        return token


def readonly_extra_permissions(name: str) -> list[str]:
    """The opted-in extra permissions for `name`: for "owner/repo" the owner's entry plus the repo's, for "owner" the
    owner's entry only. GitHub names are compared without case. Nothing configured: nothing."""
    wanted = {name.casefold(), name.split("/", 1)[0].casefold()}
    return sorted({p for key, names in READONLY_EXTRA_PERMISSIONS.items() if key.casefold() in wanted for p in names})


def readonly_request_body(repo_full_name: str, permissions_for: str | None = None) -> dict:
    """`permissions_for` names whose opted-in extras apply (default: the repo's; "" for none)."""
    extras = readonly_extra_permissions(repo_full_name if permissions_for is None else permissions_for)
    # No "repositories" key: org-wide read across the installation; writes are 403.
    # A permission the installation lacks makes GitHub refuse the whole mint: never dropped silently.
    return {"permissions": {**READONLY_PERMISSIONS, **dict.fromkeys(extras, "read")}}


def readonly_installation_token(repo_full_name: str, permissions_for: str | None = None) -> str:
    """An installation token downscoped to read-only permissions, covering every repo of the org's installation.
    Cached per repo and permission set. `permissions_for`: see readonly_request_body."""
    iid = _installation_id(repo_full_name.split("/", 1)[0])
    body = readonly_request_body(repo_full_name, permissions_for)
    key = ("ro", repo_full_name, tuple(sorted(body["permissions"])))
    with _lock:
        hit = _cache.get(key)
        if hit and hit[1] - time.time() > EXPIRY_MARGIN:
            return hit[0]
        token, expiry = _mint(iid, body)
        _cache[key] = (token, expiry)
        return token


def public_read_token() -> str:
    """A read-only token for a public repo of an owner with no installation: any installation token reads public repos."""
    owners = sorted(installations())
    if not owners:
        raise AppAuthError("the GitHub App has no installations")
    return readonly_installation_token(f"{owners[0]}/public-read", permissions_for="")


def missing_permissions(granted: dict) -> list[str]:
    return [f"{k}:{v}" for k, v in REQUIRED_PERMISSIONS.items()
            if _LEVEL.get(granted.get(k), 0) < _LEVEL[v]]


def check_installation_permissions(owners=None) -> None:
    """Raise AppAuthError unless every installation grants REQUIRED_PERMISSIONS
    (`workflows:write` to push workflow changes; `checks`/`administration` read to see check
    results and required checks). Call at startup; refuse to switch over."""
    for owner in (owners or installations()):
        iid = _installation_id(owner)
        info = _api(f"/app/installations/{iid}", mint_jwt())
        missing = missing_permissions(info.get("permissions") or {})
        if missing:
            raise AppAuthError(
                f"GitHub App installation {iid} ({owner}) lacks required permission(s) {', '.join(missing)}; "
                "owner must add them in the App settings and accept them on the installation")


def reset_cache() -> None:
    with _lock:
        _cache.clear()
