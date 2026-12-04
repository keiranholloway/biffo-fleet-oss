"""The live-test half of credential resolution: per-owner live-test credentials, from EITHER a per-owner JSON
file (flat {"ENV_VAR_NAME": "value"} object) OR an SSM Parameter Store path prefix (every parameter directly
under it; the last path segment, upper-cased with '-' -> '_', becomes the env var name). File wins when both are
configured. Both empty by default: owners with nothing configured degrade to the plain environment. Only the
verifier gets these (verify.py, include_live_test=True). [credentials.live_test] and
[credentials.live_test_ssm_prefixes] in the config.
"""
from __future__ import annotations

import json
import os
import re
import subprocess

from consumer import config
from consumer.credentials import MissingFileError, owner_of

_cfg = config.get()
LIVE_TEST_CREDENTIAL_FILES: dict = dict(_cfg.live_test_credential_files)
LIVE_TEST_SSM_PREFIXES: dict = dict(_cfg.live_test_ssm_prefixes)

_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_RESERVED_ENV_PREFIXES = ("AWS_", "GH_", "GITHUB_")


class LiveTestCredentialsNotConfigured(RuntimeError):
    """No live-test credential source is configured for this owner (distinct from a
    configured-but-broken source, which raises a plain RuntimeError)."""


def _validate_live_test_creds(owner: str, data) -> dict:
    if not isinstance(data, dict) or not data:
        raise RuntimeError(f"live_test_credentials_for: credentials for '{owner}' must be a non-empty object of name -> value")
    out = {}
    for key, value in data.items():
        if not isinstance(key, str) or not _ENV_NAME_RE.match(key):
            raise RuntimeError(f"live_test_credentials_for: credentials for '{owner}' have invalid environment variable name {key!r}")
        if key.upper().startswith(_RESERVED_ENV_PREFIXES):
            raise RuntimeError(f"live_test_credentials_for: credentials for '{owner}' may not set reserved variable '{key}'")
        if not isinstance(value, str) or not value:
            raise RuntimeError(f"live_test_credentials_for: credentials for '{owner}' have empty or non-string value for '{key}'")
        out[key] = value
    return out


def _live_test_credentials_from_ssm(owner: str, prefix: str) -> dict:
    try:
        proc = subprocess.run(
            ["aws", "ssm", "get-parameters-by-path", "--path", prefix, "--with-decryption", "--output", "json"],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise RuntimeError(f"live_test_credentials_for: SSM lookup for '{owner}' at {prefix} failed: {e}")
    if proc.returncode != 0:
        raise RuntimeError(f"live_test_credentials_for: SSM lookup for '{owner}' at {prefix} failed: {proc.stderr.strip()}")
    try:
        params = json.loads(proc.stdout)["Parameters"]
        data = {p["Name"].rsplit("/", 1)[-1].upper().replace("-", "_"): p["Value"] for p in params}
    except (json.JSONDecodeError, KeyError, TypeError, AttributeError) as e:
        raise RuntimeError(f"live_test_credentials_for: SSM response for '{owner}' at {prefix} is malformed: {e!r}")
    if not data:
        raise RuntimeError(f"live_test_credentials_for: no SSM parameters found for '{owner}' under {prefix}")
    return data


def live_test_credentials_for(repo_full_name: str) -> dict:
    """Only the scoped live-test credentials (name -> value) configured for this repo's
    owner. Raises LiveTestCredentialsNotConfigured when nothing is configured, and a
    plain RuntimeError when a configured source is missing or malformed.
    """
    owner = owner_of(repo_full_name)
    path = LIVE_TEST_CREDENTIAL_FILES.get(owner)
    if path is not None:
        if not path.exists():
            raise MissingFileError(f"live_test_credentials_for: configured credentials file for '{owner}' does not exist: {path}", path)
        try:
            data = json.loads(path.read_text())
        except json.JSONDecodeError as e:
            raise RuntimeError(f"live_test_credentials_for: credentials file for '{owner}' is not valid JSON: {e}")
        return _validate_live_test_creds(owner, data)
    prefix = LIVE_TEST_SSM_PREFIXES.get(owner)
    if prefix is not None:
        return _validate_live_test_creds(owner, _live_test_credentials_from_ssm(owner, prefix))
    raise LiveTestCredentialsNotConfigured(
        f"live_test_credentials_for: no live-test credentials configured for owner '{owner}' ({repo_full_name})"
    )


def live_test_env_for(repo_full_name: str) -> dict:
    """A full environment (inheriting the current process's) plus this owner's live-test
    credentials. Only for agent dispatch; see agent_env_for(include_live_test=True)."""
    env = dict(os.environ)
    env.update(live_test_credentials_for(repo_full_name))
    return env


def present(repo_full_name: str) -> bool:
    """Whether live-test credentials are configured for the repo's owner. Never reads their contents."""
    from pathlib import Path

    owner = owner_of(repo_full_name)
    path = LIVE_TEST_CREDENTIAL_FILES.get(owner)
    try:
        has_file = path is not None and Path(path).is_file() and Path(path).stat().st_size > 0
    except OSError:
        has_file = False
    return has_file or bool(LIVE_TEST_SSM_PREFIXES.get(owner))
