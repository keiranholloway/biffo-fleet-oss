"""Operator configuration: every estate-specific value the fleet needs, read from one TOML file.

The file is `$BIFFO_FLEET_CONFIG`, default `~/.config/biffo-fleet/config.toml`. A missing file
is not an error: every value then takes the neutral default below (no owner, repo, App or
account is built into the code). A file that exists but is not valid TOML, or holds a value of
the wrong type, raises ConfigError, so a typo never silently falls back to defaults.

`config.example.toml` at the repo root documents every key. Modules read the values through
`get()`; the module-level constants other modules expose (FLEET_REPO, KEY_PATH, ...) are just
those values bound once at import.
"""
from __future__ import annotations

import math
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

ENV_VAR = "BIFFO_FLEET_CONFIG"
DEFAULT_CONFIG_PATH = "~/.config/biffo-fleet/config.toml"
# The shipped allow-list, used only when the config names neither `repos.enabled` nor `repos.enabled_file`.
BUNDLED_ENABLED_REPOS = Path(__file__).resolve().parent.parent / "enabled-repos.txt"
EVENT_SOURCES = ("sqs", "delivery-log")  # [events] source; consumer/event_source.py
INTAKE_MAX = 50  # GitHub's limit on a label name
# What [agents.readonly_extra_permissions] may add to an agent's read-only token (always at level "read"). Permissions
# that hand out secret material (secrets, secret_scanning_alerts, repository_hooks, ...) are left out on purpose.
READONLY_EXTRA_ALLOWED = frozenset({
    "administration", "deployments", "discussions", "environments", "merge_queues", "packages", "pages",
    "repository_projects", "security_events", "vulnerability_alerts",
})
# The names the intake label may not take: the fleet's own labels, current and pre-rename. Written out because the
# modules that own them load this config at import; consumer/test_config.py keeps this equal to theirs.
RESERVED_NAMES = frozenset({"ready", "fleet-in-progress", "fleet-v2-in-progress", "needs-human", "waiting", "epic",
                            "closed-by-fleet", "deploy-failure"})


DEFAULT_REVIEW_WAIT_MINUTES = 30


class ConfigError(ValueError):
    """The config file is unreadable, not valid TOML, or has a value of the wrong type."""


def config_path() -> Path:
    return Path(os.path.expanduser(os.environ.get(ENV_VAR) or DEFAULT_CONFIG_PATH))


def _path(value: str) -> Path:
    return Path(os.path.expanduser(value))


@dataclass(frozen=True)
class Config:
    # [app]
    app_id: str = ""
    app_slug: str = "biffo-fleet"
    bot_user_id: int = 0
    key_path: Path = field(default_factory=lambda: _path("~/.config/biffo-fleet-app.pem"))
    # [owners]
    owner_logins: tuple[str, ...] = ()
    legacy_fleet_logins: tuple[str, ...] = ()
    # [installations] -- optional static owner -> installation id; otherwise discovered via GET /app/installations
    installations: dict = field(default_factory=dict)
    # [repos]
    fleet_repo: str = ""
    template_repo: str = ""
    enabled_repos: tuple[str, ...] | None = None
    enabled_repos_file: Path | None = None
    # [events]
    event_source: str = "sqs"  # one of EVENT_SOURCES
    # [intake] label -- work only issues that carry this label; empty = every new issue
    intake_label: str = ""
    # [aws]
    edge_lambda_name: str = ""
    edge_log_group: str = ""
    ingress_url: str = ""  # the public webhook URL; `biffo-fleet doctor` probes it
    dashboard_bucket: str = ""  # S3 bucket the poller publishes fleet-status.json to; empty = nothing is published
    # [agents]
    agent_timeouts: dict = field(default_factory=dict)
    readonly_extra_permissions: dict = field(default_factory=dict)  # "owner" or "owner/repo" -> permission names
    heavy_hook_repos: tuple[str, ...] = ()
    max_consecutive_rebases: int = 5  # resolved rebases of one PR in a row before it waits (merge_order.py)
    claim_grace_minutes: int = 10  # a claim with no lease holder older than this is released (liveness.py)
    headroom_percent: float = 85  # work-root space/inode usage above this defers dispatch (tmp_hygiene.py)
    headroom_min_free_gb: float = 0  # if set, space is judged by free GB (10^9 bytes) instead; 0 = by percent
    # [smoke] -- repo -> a short command `doctor` and each poller start run on its base branch (consumer/smoke.py); none configured, none run
    smoke_commands: dict = field(default_factory=dict)
    smoke_timeout_seconds: int = 300
    # [pr.title_format] / [pr.template] -- repo -> its PR title format and template path (consumer/pr_conventions.py)
    pr_title_formats: dict = field(default_factory=dict)
    pr_templates: dict = field(default_factory=dict)
    # [credentials.*]
    cloudwatch_credential_files: dict = field(default_factory=dict)
    live_test_credential_files: dict = field(default_factory=dict)
    live_test_ssm_prefixes: dict = field(default_factory=dict)
    packages_token_files: dict = field(default_factory=dict)
    # [self_deploy] -- how long a merged fleet release may wait for an idle moment before the restart; 0 = restart
    # after each merge
    restart_window_minutes: int = 60
    # [retries] -- how often a step on an item that could not be read or written is retried before the item waits on
    # a fleet gap (consumer/retry.py)
    item_retries: int = 3
    # [pr.review_wait_minutes] -- repo -> how long a missing required review is waited for before a person is asked
    review_wait_minutes: dict = field(default_factory=dict)
    # [branches]
    base_branch: str = "dev"
    # [extensions] -- names of the optional extensions to enable (consumer/extensions); "biffo" when [repos].template is set, else none
    extensions: tuple[str, ...] = ()
    # [delivery.local_clones] -- repo -> the local deploy clone whose HEAD is what runs (checks.delivered)
    local_deploy_clones: dict = field(default_factory=dict)
    # [paths]
    state_dir: Path = field(default_factory=lambda: _path("~/.biffo-fleet-state"))
    cache_dir: Path = field(default_factory=lambda: _path("~/.cache/biffo-fleet"))
    work_dir: Path | None = None  # default: <cache_dir>/work
    browser_dir: Path = field(default_factory=lambda: _path("~/.local/share/biffo-fleet/browser"))
    heartbeat_path: Path = field(default_factory=lambda: _path("~/.biffo-fleet-heartbeat"))
    usage_log_path: Path | None = None  # default: <state_dir>/usage.jsonl (consumer/usage.py)

    @property
    def bot_login(self) -> str:
        return f"{self.app_slug}[bot]"

    @property
    def bot_email(self) -> str:
        return f"{self.bot_user_id}+{self.bot_login}@users.noreply.github.com"

    @property
    def owner_login(self) -> str:
        return self.owner_logins[0] if self.owner_logins else ""

    @property
    def edge_log_group_name(self) -> str:
        return self.edge_log_group or f"/aws/lambda/{self.edge_lambda_name}"

    @property
    def template_repo_name(self) -> str:
        return self.template_repo.split("/", 1)[-1] if self.template_repo else ""

    @property
    def work_root(self) -> Path:
        return self.work_dir or self.cache_dir / "work"

    def review_wait_minutes_for(self, repo: str) -> int:
        """Minutes a missing required review is waited for in `repo` (default 30; 0: no reviewer is expected)."""
        return self.review_wait_minutes.get(repo, DEFAULT_REVIEW_WAIT_MINUTES)

    def enabled_repo_list(self) -> frozenset[str]:
        """The configured allow-list, read fresh when it is a file. Empty when nothing is configured and
        the bundled enabled-repos.txt is absent: nothing enabled, never "everything"."""
        if self.enabled_repos is not None:
            return frozenset(self.enabled_repos)
        path = self.enabled_repos_file or BUNDLED_ENABLED_REPOS
        return parse_repo_file(path)

    def known_owners(self) -> frozenset[str]:
        """Owners the fleet may hold a token for without a network call: configured installations, the owner
        logins, and the owners of the enabled repos."""
        owners = {*self.installations, *self.owner_logins}
        owners.update(r.split("/", 1)[0] for r in self.enabled_repo_list() if "/" in r)
        return frozenset(o for o in owners if o)


def parse_repo_file(path: Path) -> frozenset[str]:
    if not path.exists():
        return frozenset()
    repos = set()
    for line in path.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            repos.add(line)
    return frozenset(repos)


def check_intake_label(value: str) -> str:
    """`value` stripped of surrounding space, or ConfigError when it cannot be the intake label."""
    name = value.strip()
    if "," in name:
        raise ConfigError(f"config: [intake] label must not contain a comma, got {name!r}")
    if any(c in name for c in '"\r\n'):  # `gh --label` reads its value as CSV: these fail or name another label
        raise ConfigError(f"config: [intake] label must not contain a double quote or line break, got {name!r}")
    if len(name) > INTAKE_MAX:
        raise ConfigError(f"config: [intake] label must be at most {INTAKE_MAX} characters, got {len(name)}")
    if name.casefold() in RESERVED_NAMES:
        raise ConfigError(f"config: [intake] label must not be one of the fleet's own labels, got {name!r}")
    return name


def _readonly_extras(table: dict) -> dict:
    where = "config: [agents.readonly_extra_permissions]"
    out = {}
    for key in table:
        if len(key.split("/")) > 2 or not all(key.split("/")):
            raise ConfigError(f"{where} {key!r} must be an owner or owner/repo")
        names = _str_list(table, key, (), "[agents.readonly_extra_permissions] ")
        unknown = sorted(set(names) - READONLY_EXTRA_ALLOWED)
        if unknown:
            raise ConfigError(f"{where} {key!r} has unsupported permission(s) {', '.join(map(repr, unknown))}; "
                              f"allowed: {', '.join(sorted(READONLY_EXTRA_ALLOWED))}")
        out[key] = tuple(names)
    return out


def _table(doc: dict, *keys: str) -> dict:
    cur = doc
    for k in keys:
        cur = cur.get(k, {})
        if not isinstance(cur, dict):
            raise ConfigError(f"config: [{'.'.join(keys)}] must be a table")
    return cur


def _typed(table: dict, key: str, kind, default, where: str):
    if key not in table:
        return default
    value = table[key]
    if isinstance(value, bool) or not isinstance(value, kind):
        name = kind.__name__ if isinstance(kind, type) else " or ".join(k.__name__ for k in kind)
        raise ConfigError(f"config: {where}{key} must be {name}, got {type(value).__name__}")
    return value


def _str_list(table: dict, key: str, default, where: str):
    if key not in table:
        return default
    value = table[key]
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ConfigError(f"config: {where}{key} must be a list of strings")
    return tuple(value)


def _map(doc: dict, keys: tuple[str, ...], value_kind, convert=lambda v: v) -> dict:
    out = {}
    for k, v in _table(doc, *keys).items():
        if isinstance(v, bool) or not isinstance(v, value_kind):
            raise ConfigError(f"config: [{'.'.join(keys)}] {k!r} must be {value_kind.__name__}")
        out[k] = convert(v)
    return out


def from_dict(doc: dict) -> Config:
    base = Config()
    app, owners, repos, aws = _table(doc, "app"), _table(doc, "owners"), _table(doc, "repos"), _table(doc, "aws")
    agents, branches, paths = _table(doc, "agents"), _table(doc, "branches"), _table(doc, "paths")
    extensions = _table(doc, "extensions")
    events = _table(doc, "events")
    intake = _table(doc, "intake")
    smoke = _table(doc, "smoke")
    smoke_timeout = _typed(smoke, "timeout_seconds", int, base.smoke_timeout_seconds, "[smoke] ")
    if smoke_timeout < 1:
        raise ConfigError(f"config: [smoke] timeout_seconds must be 1 or more, got {smoke_timeout}")
    deploys = _table(doc, "self_deploy")
    window = _typed(deploys, "restart_window_minutes", int, base.restart_window_minutes, "[self_deploy] ")
    if window < 0:
        raise ConfigError(f"config: [self_deploy] restart_window_minutes must be 0 or more, got {window}")
    rebases = _typed(agents, "max_consecutive_rebases", int, base.max_consecutive_rebases, "[agents] ")
    if rebases < 1:
        raise ConfigError(f"config: [agents] max_consecutive_rebases must be 1 or more, got {rebases}")
    grace = _typed(agents, "claim_grace_minutes", int, base.claim_grace_minutes, "[agents] ")
    if grace < 1:
        raise ConfigError(f"config: [agents] claim_grace_minutes must be 1 or more, got {grace}")
    headroom = _typed(agents, "headroom_percent", (int, float), base.headroom_percent, "[agents] ")
    if not 0 < headroom <= 100:  # also rejects nan
        raise ConfigError(f"config: [agents] headroom_percent must be above 0 and at most 100, got {headroom}")
    min_free = _typed(agents, "headroom_min_free_gb", (int, float), base.headroom_min_free_gb, "[agents] ")
    if not (math.isfinite(min_free) and min_free >= 0):
        raise ConfigError(f"config: [agents] headroom_min_free_gb must be 0 or more, got {min_free}")
    retries = _table(doc, "retries")
    per_item = _typed(retries, "per_item", int, base.item_retries, "[retries] ")
    if per_item < 0:
        raise ConfigError(f"config: [retries] per_item must be 0 or more, got {per_item}")
    source = _typed(events, "source", str, base.event_source, "[events] ")
    if source not in EVENT_SOURCES:
        raise ConfigError(f"config: [events] source must be one of {', '.join(EVENT_SOURCES)}, got {source!r}")
    intake_label = check_intake_label(_typed(intake, "label", str, base.intake_label, "[intake] "))
    enabled = _str_list(repos, "enabled", None, "[repos] ")
    enabled_file = _typed(repos, "enabled_file", str, None, "[repos] ")
    key_path = _typed(app, "key_path", str, None, "[app] ")
    work = _typed(paths, "work_dir", str, None, "[paths] ")
    timeouts = _map(doc, ("agents", "timeouts"), int)
    installations = _map(doc, ("installations",), int)
    review_waits = _map(doc, ("pr", "review_wait_minutes"), int)
    if any(minutes < 0 for minutes in review_waits.values()):
        raise ConfigError("config: [pr.review_wait_minutes] values must be 0 or more")
    state = _typed(paths, "state_dir", str, None, "[paths] ")
    cache = _typed(paths, "cache_dir", str, None, "[paths] ")
    browser = _typed(paths, "browser_dir", str, None, "[paths] ")
    heartbeat = _typed(paths, "heartbeat_path", str, None, "[paths] ")
    usage_log = _typed(paths, "usage_log", str, None, "[paths] ")
    template_repo = _typed(repos, "template", str, base.template_repo, "[repos] ")
    # The biffo extension is on whenever a template repo is configured; an explicit [extensions] enabled overrides.
    default_extensions = ("biffo",) if template_repo else base.extensions
    return Config(
        app_id=str(_typed(app, "id", (str, int), base.app_id, "[app] ")),
        app_slug=_typed(app, "slug", str, base.app_slug, "[app] "),
        bot_user_id=_typed(app, "bot_user_id", int, base.bot_user_id, "[app] "),
        key_path=_path(key_path) if key_path else base.key_path,
        owner_logins=_str_list(owners, "logins", base.owner_logins, "[owners] "),
        legacy_fleet_logins=_str_list(owners, "legacy_fleet_logins", base.legacy_fleet_logins, "[owners] "),
        installations=installations,
        fleet_repo=_typed(repos, "fleet", str, base.fleet_repo, "[repos] "),
        template_repo=template_repo,
        enabled_repos=enabled,
        enabled_repos_file=_path(enabled_file) if enabled_file else None,
        event_source=source,
        intake_label=intake_label,
        edge_lambda_name=_typed(aws, "edge_lambda_name", str, base.edge_lambda_name, "[aws] "),
        edge_log_group=_typed(aws, "edge_log_group", str, base.edge_log_group, "[aws] "),
        ingress_url=_typed(aws, "ingress_url", str, base.ingress_url, "[aws] "),
        dashboard_bucket=_typed(aws, "dashboard_bucket", str, base.dashboard_bucket, "[aws] "),
        agent_timeouts=timeouts,
        readonly_extra_permissions=_readonly_extras(_map(doc, ("agents", "readonly_extra_permissions"), list)),
        heavy_hook_repos=_str_list(agents, "heavy_hook_repos", base.heavy_hook_repos, "[agents] "),
        smoke_commands=_map(doc, ("smoke", "commands"), str),
        smoke_timeout_seconds=smoke_timeout,
        pr_title_formats=_map(doc, ("pr", "title_format"), str),
        pr_templates=_map(doc, ("pr", "template"), str),
        cloudwatch_credential_files=_map(doc, ("credentials", "cloudwatch_readonly"), str, _path),
        live_test_credential_files=_map(doc, ("credentials", "live_test"), str, _path),
        live_test_ssm_prefixes=_map(doc, ("credentials", "live_test_ssm_prefixes"), str),
        packages_token_files=_map(doc, ("credentials", "packages_token"), str, _path),
        restart_window_minutes=window,
        review_wait_minutes=review_waits,
        max_consecutive_rebases=rebases,
        claim_grace_minutes=grace,
        headroom_percent=headroom,
        headroom_min_free_gb=min_free,
        item_retries=per_item,
        base_branch=_typed(branches, "base", str, base.base_branch, "[branches] "),
        extensions=_str_list(extensions, "enabled", default_extensions, "[extensions] "),
        local_deploy_clones=_map(doc, ("delivery", "local_clones"), str, _path),
        state_dir=_path(state) if state else base.state_dir,
        cache_dir=_path(cache) if cache else base.cache_dir,
        work_dir=_path(work) if work else None,
        browser_dir=_path(browser) if browser else base.browser_dir,
        heartbeat_path=_path(heartbeat) if heartbeat else base.heartbeat_path,
        usage_log_path=_path(usage_log) if usage_log else None,
    )


def load(path: Path | str | None = None) -> Config:
    """Parse the config file at `path` (default: config_path()). A missing file yields the defaults."""
    p = Path(path) if path is not None else config_path()
    if not p.exists():
        return Config()
    try:
        doc = tomllib.loads(p.read_text())
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"config: cannot read {p}: {e}") from e
    return from_dict(doc)


_cached: tuple[tuple, Config] | None = None


def get() -> Config:
    """The process's config, re-read when the file (or $BIFFO_FLEET_CONFIG) changes."""
    global _cached
    p = config_path()
    try:
        st = p.stat()
        key = (str(p), st.st_mtime_ns, st.st_size)
    except OSError:
        key = (str(p), None, None)
    if _cached is None or _cached[0] != key:
        _cached = (key, load(p))
    return _cached[1]
