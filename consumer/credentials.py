"""Per-repo-owner credential resolution. Every gh/git call in this pipeline must use the
token for the repo's own owner, rather than inheriting whatever GH_TOKEN happens to be in
the long-running consumer process's environment -- that only works while every repo shares
one owner. Repos under a different org need a different token entirely.
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from consumer import config, extensions, gh_app
from consumer.repos import load_enabled_repos

_cfg = config.get()
# Owners the fleet writes to: the configured installations, owner logins and the owners of the enabled repos.
# Tokens are GitHub App installation tokens (consumer.gh_app); no PAT file or gh keyring is ever read.
KNOWN_OWNERS = _cfg.known_owners()

# A deliberately SEPARATE, narrowly-scoped (CloudWatch Logs + Metrics read-only, nothing
# else) IAM user per owner -- an autonomous agent gets exactly enough to read live
# logs/metrics when an issue's own text calls for it, never the broader access this
# workstation's own ambient AWS profiles carry. [credentials.cloudwatch_readonly] in the config.
CLOUDWATCH_CREDENTIAL_FILES = dict(_cfg.cloudwatch_credential_files)

# Per-owner classic PAT with read:packages ONLY, used solely as NODE_AUTH_TOKEN. GitHub
# Packages' npm registry rejects App installation tokens, so this is the only npm token.
# It must never become GH_TOKEN. [credentials.packages_token] in the config.
PACKAGES_TOKEN_FILES = dict(_cfg.packages_token_files)

def owner_of(repo_full_name: str) -> str:
    return repo_full_name.split("/", 1)[0]


def gh_token_for(repo_full_name: str) -> str:
    """The org's App installation token. Fail closed: raises RuntimeError on any minting
    failure (logged) -- never a PAT file or the gh keyring."""
    owner = owner_of(repo_full_name)
    try:
        return gh_app.installation_token(owner)
    except gh_app.AppAuthError as e:
        _log(f"gh_token_for: no installation token for {repo_full_name}: {e}")
        raise RuntimeError(f"gh_token_for: cannot mint GitHub App token for '{owner}' ({repo_full_name}): {e}") from e


def packages_token_for(repo_full_name: str) -> str | None:
    """The owner's read:packages token for NODE_AUTH_TOKEN, or None (fail closed) when no
    file is configured, it is missing/unreadable or empty. Never an installation token."""
    path = PACKAGES_TOKEN_FILES.get(owner_of(repo_full_name))
    if path is None:
        return None
    try:
        token = Path(path).read_text().strip()
    except OSError:
        _log(f"packages_token_for: no packages token at {path}; NODE_AUTH_TOKEN left unset")
        return None
    return token or None


def set_node_auth_token(env: dict, repo_full_name: str) -> dict:
    """Set env['NODE_AUTH_TOKEN'] from the packages token only; unset it when absent."""
    env.pop("NODE_AUTH_TOKEN", None)
    token = packages_token_for(repo_full_name)
    if token:
        env["NODE_AUTH_TOKEN"] = token
    return env


def git_identity_env() -> dict:
    """Author and committer identity for every fleet git call: biffo-fleet[bot]."""
    return {
        "GIT_AUTHOR_NAME": gh_app.BOT_LOGIN, "GIT_AUTHOR_EMAIL": gh_app.BOT_EMAIL,
        "GIT_COMMITTER_NAME": gh_app.BOT_LOGIN, "GIT_COMMITTER_EMAIL": gh_app.BOT_EMAIL,
    }


def env_for(repo_full_name: str) -> dict:
    """A full environment (inheriting the current process's) with GH_TOKEN overridden to
    the org's installation token and the git identity set to biffo-fleet[bot]. Pass this to
    every subprocess call that touches gh or git against a specific repo -- including purely
    local git operations (add/commit/status).
    """
    env = dict(os.environ)
    env["GH_TOKEN"] = gh_token_for(repo_full_name)
    env.pop("GITHUB_TOKEN", None)
    env.update(git_identity_env())
    # Read by a checkout-local .npmrc for private org npm packages (dispatch.configure_private_registry).
    set_node_auth_token(env, repo_full_name)
    return env


def _is_read(args: list[str]) -> bool:
    """A `gh` call (arguments after `gh`) that cannot write: `api` with no method or body flag, or an issue/PR view."""
    if args[:1] == ["api"]:
        writes = ("-X", "--method", "-f", "-F", "--field", "--raw-field", "--input")
        return not any(a.startswith(writes) for a in args[1:])
    return args[:2] in (["issue", "view"], ["pr", "view"])


def gh_env(repo_full_name: str, args: list[str], full=None) -> dict:
    """The environment for `gh <args>` against repo_full_name: `full` (the caller's env_for), except that a read of a
    repo whose owner has no App installation gets a read-only token (it reads public repos only: a private or missing
    one answers 404). Writes there, and every other token failure, raise as env_for does."""
    try:
        return (full or env_for)(repo_full_name)
    except RuntimeError as e:
        if not (isinstance(e.__cause__, gh_app.NoInstallationError) and _is_read(args)):
            raise
    try:
        token = gh_app.public_read_token()
    except gh_app.AppAuthError as e:
        raise RuntimeError(f"gh_env: cannot mint a read-only token to read {repo_full_name}: {e}") from e
    env = dict(os.environ)
    env["GH_TOKEN"] = token
    env.pop("GITHUB_TOKEN", None)
    return env


class MissingFileError(RuntimeError):
    """A configured credential file does not exist: a fleet-detected environment fault."""

    def __init__(self, message: str, path):
        super().__init__(message)
        self.path = path


def cloudwatch_credentials_for(repo_full_name: str) -> dict:
    owner = owner_of(repo_full_name)
    path = CLOUDWATCH_CREDENTIAL_FILES.get(owner)
    if path is None:
        raise RuntimeError(f"cloudwatch_credentials_for: no credentials file configured for owner '{owner}' ({repo_full_name})")
    if not path.exists():
        raise MissingFileError(f"cloudwatch_credentials_for: configured credentials file for '{owner}' does not exist: {path}", path)
    try:
        data = json.loads(path.read_text())
    except json.JSONDecodeError as e:
        raise RuntimeError(f"cloudwatch_credentials_for: credentials file for '{owner}' is not valid JSON: {e}")
    for key in ("aws_access_key_id", "aws_secret_access_key", "region"):
        if not data.get(key):
            raise RuntimeError(f"cloudwatch_credentials_for: credentials file for '{owner}' missing '{key}'")
    return data


def cloudwatch_env_for(repo_full_name: str) -> dict:
    """A full environment (inheriting the current process's) with AWS_ACCESS_KEY_ID/
    AWS_SECRET_ACCESS_KEY/AWS_DEFAULT_REGION overridden to the read-only (CloudWatch Logs
    + Metrics only) credential for this repo's owner's AWS account. Explicitly clears any
    AWS_PROFILE/AWS_SESSION_TOKEN the process might have inherited -- the access key pair
    set here must be the only AWS identity an agent dispatched with this environment can
    ever authenticate as, never a fallback to a broader ambient session.
    """
    env = dict(os.environ)
    creds = cloudwatch_credentials_for(repo_full_name)
    env["AWS_ACCESS_KEY_ID"] = creds["aws_access_key_id"]
    env["AWS_SECRET_ACCESS_KEY"] = creds["aws_secret_access_key"]
    env["AWS_DEFAULT_REGION"] = creds["region"]
    env.pop("AWS_PROFILE", None)
    env.pop("AWS_SESSION_TOKEN", None)
    return env


from consumer.runner import agent_home  # noqa: E402

AGENT_GH_DIR = agent_home() / "bin" / "agent-gh"  # the clone's bin/, or the installed package's data
# git's credential protocol: the agent's read-only token for github.com, read from its environment at run time.
AGENT_CREDENTIAL_HELPER = ('!f() { test "$1" = get && test -n "$GH_TOKEN" || exit 0; '
                           'echo username=x-access-token; echo "password=$GH_TOKEN"; }; f')
PUSH_BLOCK_KEY = "url.file:///dev/null/agent-sessions-never-push/.pushInsteadOf"
PUSH_BLOCKED_PREFIXES = ("https://github.com/", "git@github.com:", "ssh://git@github.com/")


BROWSER_DIR = _cfg.browser_dir  # the host's shared Playwright


def with_browser(env: dict) -> dict:
    """Puts the host's shared Playwright (BROWSER_DIR: a node project with `playwright` in node_modules, Chromium in
    the default browser cache) on NODE_PATH, so `require('playwright')` works from any directory, for an agent that
    drives a browser (the verifier) whatever repo it checks. Its only browser was the repo's own Playwright, so a
    repo without one had none ("No browser tool was available"). Absent on the host, nothing
    is set. Mutates and returns env."""
    modules = BROWSER_DIR / "node_modules"
    if (modules / "playwright").is_dir():
        env["NODE_PATH"] = os.pathsep.join(p for p in (str(modules), env.get("NODE_PATH", "")) if p)
    return env


def _add_git_config(env: dict, key: str, value: str) -> None:
    """Appends one `git -c`-style entry through GIT_CONFIG_COUNT/KEY_n/VALUE_n (later entries win)."""
    try:
        n = int(env.get("GIT_CONFIG_COUNT", "0"))
    except ValueError:
        n = 0
    env[f"GIT_CONFIG_KEY_{n}"] = key
    env[f"GIT_CONFIG_VALUE_{n}"] = value
    env["GIT_CONFIG_COUNT"] = str(n + 1)


def _log(msg: str) -> None:
    print(msg, flush=True)


def _file_missing_readonly_issue(repo_full_name: str, reason: str) -> None:
    """One deduplicated fleet fault issue (in biffo-fleet) naming the failed read-only token mint. Never raises."""
    from consumer.capability_gap import file_capability_gap  # noqa: PLC0415

    title = "FLEET FAULT (Critical): read-only GitHub App token could not be minted"
    file_capability_gap(
        title,
        "Blocker class: FLEET FAULT\n\nAgents are dispatched with a read-only GH_TOKEN minted as a "
        f"read-only GitHub App installation token, but minting failed ({reason}). Agents run with NO "
        "GH_TOKEN until it works (the full token is never used as a fallback).",
        instance=f"{repo_full_name} dispatch ({reason})",
    )


def readonly_gh_token_for(repo_full_name: str, file_issue: bool = True,
                          permissions_for: str | None = None) -> str | None:
    """A read-only (target-repo-scoped) installation token, or None (after filing a
    deduplicated fleet fault issue) if minting fails. Never the full token."""
    try:
        return gh_app.readonly_installation_token(repo_full_name, permissions_for=permissions_for)
    except gh_app.AppAuthError as e:
        _log(f"agent-env: read-only token mint failed for {repo_full_name}: {e}")
        if file_issue:
            _file_missing_readonly_issue(repo_full_name, str(e)[:200])
        return None


def harden_agent_env(env: dict, repo_full_name: str | None = None) -> dict:
    """Agent-session hardening (mutates and returns env): the read-only gh wrapper first
    on PATH, FLEET_REAL_GH removed, git's credential helper replaced by one that serves the read-only token
    (fetch works) with every push rewritten to a URL that cannot exist (push never does), and (when repo_full_name is given) GH_TOKEN/NODE_AUTH_TOKEN replaced by
    the owner's READ-ONLY token -- or removed entirely if that file is missing (fail
    closed; never the full token). The consumer's own steps use env_for() and are unaffected."""
    path = env.get("PATH", os.environ.get("PATH", ""))
    parts = [d for d in path.split(os.pathsep) if d and Path(d).resolve() != AGENT_GH_DIR]
    env.pop("FLEET_REAL_GH", None)
    env["PATH"] = os.pathsep.join([str(AGENT_GH_DIR), *parts])
    # Fetch, never push. The inherited credential helper is cleared and replaced by one that serves the
    # READ-ONLY token from GH_TOKEN at run time (never written to a config): with no helper at all an agent
    # could not `git fetch origin dev`, so a guard comparing against current dev could not run ("git fetch
    # failed (no GitHub credentials)"). Every push is rewritten to a URL that cannot exist, and the token is
    # read-only besides, so the checkout still can never push.
    for key, value in (("credential.helper", ""), ("credential.helper", AGENT_CREDENTIAL_HELPER),
                       *((PUSH_BLOCK_KEY, prefix) for prefix in PUSH_BLOCKED_PREFIXES)):
        _add_git_config(env, key, value)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.update(git_identity_env())
    if repo_full_name is not None:
        for k in ("GH_TOKEN", "GITHUB_TOKEN", "NODE_AUTH_TOKEN"):
            env.pop(k, None)
        token = readonly_gh_token_for(repo_full_name)
        filed = not token  # the primary mint already filed the issue if it failed
        if token:
            env["GH_TOKEN"] = token
        # Read-only token per other owner, for cross-org reads, minted for an enabled repo of that owner. An owner
        # with no enabled repo (e.g. an [owners] login the App is not installed on) is not probed. Another owner's
        # token takes that owner's opted-in extra permissions only, never those of the repo picked to mint it.
        repos = {owner_of(r): r for r in sorted(load_enabled_repos())}
        repos[owner_of(repo_full_name)] = repo_full_name
        for owner, repo in sorted(repos.items()):
            if owner == owner_of(repo_full_name):
                other = token
            else:  # file at most one issue per dispatch: only if the primary mint did not already
                other = readonly_gh_token_for(repo, file_issue=not filed, permissions_for=owner)
                filed = filed or not other
            if other:
                env["GH_TOKEN_" + owner.upper().replace("-", "_")] = other
        set_node_auth_token(env, repo_full_name)
        kind = "readonly" if token else "none"
        _log(f"agent-env: {repo_full_name} wrapper_on_path={env['PATH'].split(os.pathsep)[0] == str(AGENT_GH_DIR)} "
             f"real_gh_var_absent={'FLEET_REAL_GH' not in env} token_kind={kind}")
    return env


def agent_env_for(repo_full_name: str, include_live_test: bool = False) -> dict:
    """The environment for dispatching an LLM agent (not a plain git/gh call) against
    repo_full_name: GH_TOKEN plus, when a CloudWatch credential is configured for this
    owner, read-only CloudWatch Logs/Metrics access too -- so an agent whose brief calls
    for live evidence (a prosecutor/closer/triage verifying a claim that cites a live
    symptom) can actually go look, rather than only ever reading what the issue quotes.

    Degrades gracefully, not a hard failure: an owner with no CloudWatch credential file
    configured still gets a normal GH_TOKEN-only environment, exactly as before this
    existed. Only the agent subprocess itself should use this -- checkout_pr() and other
    plain git/gh calls have no use for AWS credentials and should keep using env_for().
    """
    env = dict(os.environ)  # never the full token; harden_agent_env swaps in the read-only one
    env.update(extensions.agent_env(repo_full_name, include_live_test))  # an extension's additions (live-test)
    try:
        creds = cloudwatch_credentials_for(repo_full_name)
    except RuntimeError:
        return harden_agent_env(env, repo_full_name)
    env["AWS_ACCESS_KEY_ID"] = creds["aws_access_key_id"]
    env["AWS_SECRET_ACCESS_KEY"] = creds["aws_secret_access_key"]
    env["AWS_DEFAULT_REGION"] = creds["region"]
    env.pop("AWS_PROFILE", None)
    env.pop("AWS_SESSION_TOKEN", None)
    return harden_agent_env(env, repo_full_name)
