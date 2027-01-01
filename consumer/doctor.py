"""`biffo-fleet doctor`: check everything the fleet needs and say how to fix what is missing.

Each check returns a Result (ok / warn / fail, with the fix for a failure). The probes that touch the
machine or the network are fields of `Probes`, so tests run the whole report against fakes.
Exit status is 1 when any check failed (warnings do not fail).
"""
from __future__ import annotations

import functools
import os
import shutil
import stat
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Callable

from consumer import app_spec, config, could_not_run, runtimes, smoke

OK, WARN, FAIL = "ok", "warn", "fail"
TOOL_FIXES = {
    "claude": "install Claude Code (https://docs.claude.com/claude-code) and put `claude` on PATH",
    "gh": "install the GitHub CLI (https://cli.github.com) and put `gh` on PATH",
    "git": "install git with your package manager",
    "openssl": "install openssl with your package manager (it signs the App's JWT)",
}


@dataclass
class Result:
    name: str
    status: str
    detail: str = ""
    fix: str = ""


def _version(tool: str) -> str:
    try:
        r = subprocess.run([tool, "--version"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError) as e:
        raise RuntimeError(str(e)) from e
    out = (r.stdout or r.stderr).strip().splitlines()
    return out[0] if out else ""


def _claude_logged_in() -> bool:
    """A real run answers: a stored credential or a set key can be expired or rejected. When the run cannot tell
    (offline, say), `claude auth status` does."""
    from consumer import usage_limit  # lazy: it imports consumer.gh_app, which reads the config at import

    works, _ = usage_limit.probe_login()
    if works is not None:
        return works
    if os.environ.get("ANTHROPIC_API_KEY"):  # `auth status` says nothing about a key the run could not try
        return True
    try:
        return subprocess.run(["claude", "auth", "status"], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _installation_permissions() -> dict[str, dict]:
    from consumer import gh_app

    jwt = gh_app.mint_jwt()
    out = {}
    for owner, iid in gh_app.discover_installations(force=True).items():
        out[owner] = gh_app._api(f"/app/installations/{iid}", jwt).get("permissions") or {}
    return out


def _http_status(url: str) -> int:
    req = urllib.request.Request(url, method="GET")
    req.add_header("User-Agent", "biffo-fleet-doctor")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status
    except urllib.error.HTTPError as e:  # any HTTP answer means the endpoint is reachable
        return e.code


def _sqs_attributes(queue_url: str) -> dict:
    import boto3

    return boto3.client("sqs").get_queue_attributes(QueueUrl=queue_url, AttributeNames=["All"])


def _delivery_log() -> None:
    from consumer import event_source

    event_source.check_delivery_log()


def _repo_labels(repo: str) -> set[str]:
    from consumer import gh_app

    token = gh_app.installation_token(repo.split("/", 1)[0])
    return {item["name"] for item in gh_app._api_list(f"/repos/{repo}/labels", token)}


@dataclass
class Probes:
    which: Callable[[str], str | None] = shutil.which
    version: Callable[[str], str] = _version
    claude_logged_in: Callable[[], bool] = _claude_logged_in
    installation_permissions: Callable[[], dict] = _installation_permissions
    http_status: Callable[[str], int] = _http_status
    sqs_attributes: Callable[[str], dict] = _sqs_attributes
    repo_labels: Callable[[str], set] = _repo_labels
    delivery_log: Callable[[], None] = _delivery_log
    declared_runtimes: Callable[[str], dict] = runtimes.read_declarations
    agent_runtime: Callable[..., str | None] = runtimes.installed_version
    agent_path: Callable[[], tuple[str | None, str]] = runtimes.agent_path_source
    smoke: Callable[[str, str, int], str | None] = smoke.run
    environ: dict = field(default_factory=lambda: dict(os.environ))


def check_tools(p: Probes) -> list[Result]:
    out = []
    for tool, fix in TOOL_FIXES.items():
        if not p.which(tool):
            out.append(Result(f"tool:{tool}", FAIL, "not found on PATH", fix))
            continue
        try:
            out.append(Result(f"tool:{tool}", OK, p.version(tool)))
        except Exception as e:  # noqa: BLE001
            out.append(Result(f"tool:{tool}", FAIL, f"`{tool} --version` failed: {e}", fix))
    return out


def check_claude_login(p: Probes) -> Result:
    if not p.which("claude"):
        return Result("claude-login", FAIL, "claude is not installed", TOOL_FIXES["claude"])
    if p.claude_logged_in():
        return Result("claude-login", OK, "logged in")
    from consumer import usage_limit  # lazy, as in _claude_logged_in()

    return Result("claude-login", FAIL, "the login is missing, expired or rejected",
                  f"run `{usage_limit.AUTH_COMMAND}` on this machine (or set a valid ANTHROPIC_API_KEY)")


def check_config(path: Path) -> tuple[Result, config.Config | None]:
    if not path.exists():
        return Result("config", FAIL, f"{path} does not exist", "run `biffo-fleet init`"), None
    try:
        cfg = config.load(path)
    except config.ConfigError as e:
        return Result("config", FAIL, str(e), f"fix {path} (see config.example.toml)"), None
    problems = []
    if not cfg.app_id:
        problems.append("[app] id is empty")
    if not cfg.owner_logins:
        problems.append("[owners] logins is empty")
    if not cfg.enabled_repo_list():
        problems.append("no enabled repos")
    if not cfg.key_path.is_file():
        problems.append(f"App key {cfg.key_path} is missing")
    elif stat.S_IMODE(cfg.key_path.stat().st_mode) & 0o077:
        problems.append(f"App key {cfg.key_path} is readable by others")
    if problems:
        return Result("config", FAIL, "; ".join(problems),
                      "run `biffo-fleet init`, set the missing values, `chmod 600` the key, "
                      "and `biffo-fleet onboard owner/repo` to enable a repo"), cfg
    return Result("config", OK, str(path)), cfg


def check_fleet_repo(cfg: config.Config) -> Result:
    """Says where fleet faults go. A warning with no `[repos] fleet`: some faults then reach nobody but the log.
    `setup` prints this as part of its doctor step."""
    if cfg.fleet_repo:
        return Result("fleet-repo", OK, f"fleet faults are filed as issues in {cfg.fleet_repo}")
    return Result(
        "fleet-repo", WARN,
        "[repos] fleet is empty, so no fleet fault issue is filed: a fault that stops an issue or pull request puts "
        "it at `needs-human` with the cause in a comment, and any other fault (low disk space, or a read-only token "
        "that cannot be minted, say) is only written to the fleet's log",
        "to have faults filed as issues, set [repos] fleet in config.toml to the repo holding this fleet's own code "
        "(your copy of biffo-fleet, not a product repo) with the App installed on it; to leave it empty, watch the log")


def check_could_not_run(cfg: config.Config) -> list[Result]:
    """Agents' recent "could not run tests" reports, one line per repo: with no `[repos] fleet` they are filed
    nowhere."""
    entries = sorted(could_not_run.recorded(cfg.state_dir).values(), key=lambda r: r["repo"])
    return [
        Result(
            "could-not-run",
            WARN,
            f"{r['repo']}: tests could not run: {'; '.join(r['causes'])} "
            f"(last reported {datetime.fromtimestamp(r['at'], UTC):%Y-%m-%d} on {r['link']})",
            "add the missing library, tool or version to the fleet's environment; the line goes when the repo's "
            "smoke command next passes, or 14 days after the last report",
        )
        for r in entries
    ]


def check_app_permissions(p: Probes) -> Result:
    try:
        installs = p.installation_permissions()
    except Exception as e:  # noqa: BLE001
        return Result("app-permissions", FAIL, f"could not read the App's installations: {e}",
                      "check [app] id and key_path, and that the App is installed on your account")
    if not installs:
        return Result("app-permissions", FAIL, "the App has no installations",
                      "install the App on your account or organisation from its GitHub settings page")
    bad = {owner: app_spec.missing_permissions(granted) for owner, granted in installs.items()}
    bad = {o: m for o, m in bad.items() if m}
    if bad:
        return Result("app-permissions", FAIL,
                      "; ".join(f"{o} lacks {', '.join(m)}" for o, m in sorted(bad.items())),
                      "add the missing permissions in the App's settings, then accept them on the installation")
    return Result("app-permissions", OK, f"{len(installs)} installation(s) grant the declared permissions")


def check_readonly_extra_permissions(p: Probes, cfg: config.Config) -> Result | None:
    """The opted-in extra read permissions of the agents' token, and any an installation does not grant. None (no
    line in the report) when nothing is opted in."""
    extras = {key: names for key, names in sorted(cfg.readonly_extra_permissions.items()) if names}
    if not extras:
        return None
    name = "agent-extra-permissions"
    in_use = "; ".join(f"{key}: {', '.join(names)}" for key, names in extras.items())
    try:
        installs = {owner.casefold(): granted for owner, granted in p.installation_permissions().items()}
    except Exception as e:  # noqa: BLE001
        return Result(name, FAIL, f"in use: {in_use}; could not read the App's installations: {e}",
                      "check [app] id and key_path, and that the App is installed on your account")
    bad = []
    for key, names in extras.items():
        granted = installs.get(key.split("/", 1)[0].casefold())
        if granted is None:
            bad.append(f"{key}: the App has no installation for this owner")
            continue
        missing = [n for n in names if granted.get(n) not in ("read", "write", "admin")]
        if missing:
            bad.append(f"{key}: the installation does not grant {', '.join(missing)}")
    if bad:
        return Result(name, FAIL, f"in use: {in_use}. Configuration error: {'; '.join(bad)} (the agents' read-only "
                                  "token cannot be minted while this stands)",
                      "grant the permission (read) in the App's settings and accept it on the installation, or remove "
                      "it from [agents.readonly_extra_permissions]")
    return Result(name, OK, f"agents' read-only tokens also read {in_use} (each token covers every repo of the "
                            "owner's installation)")


def check_ingress(p: Probes, cfg: config.Config | None) -> Result:
    url = cfg.ingress_url if cfg else ""
    if not url:
        return Result("ingress", WARN, "no [aws] ingress_url configured; reachability not checked",
                      "set ingress_url in config.toml to your webhook URL")
    try:
        status = p.http_status(url)
    except Exception as e:  # noqa: BLE001
        return Result("ingress", FAIL, f"{url} is unreachable: {e}",
                      "apply the ingress Terraform module and check the URL in [aws] ingress_url")
    return Result("ingress", OK, f"{url} answered HTTP {status}")


def check_sqs(p: Probes) -> Result:
    queue_url = p.environ.get("QUEUE_URL", "")
    if not queue_url:
        return Result("sqs", FAIL, "QUEUE_URL is not set",
                      "set QUEUE_URL to the ingress queue URL (`biffo-fleet service install --queue-url ...` writes it)")
    try:
        p.sqs_attributes(queue_url)
    except Exception as e:  # noqa: BLE001
        return Result("sqs", FAIL, f"cannot read {queue_url}: {e}",
                      "configure AWS credentials that may receive from the queue (sqs:ReceiveMessage, "
                      "sqs:DeleteMessage, sqs:GetQueueAttributes)")
    return Result("sqs", OK, queue_url)


def check_delivery_log(p: Probes) -> Result:
    try:
        p.delivery_log()
    except Exception as e:  # noqa: BLE001
        return Result("delivery-log", FAIL, f"could not read the App's webhook delivery log: {e}",
                      "give the App a webhook URL (it need not answer) with Active ticked, and check [app] id "
                      "and key_path")
    return Result("delivery-log", OK, "the App's webhook delivery log is readable")


def check_labels(p: Probes, cfg: config.Config | None, wanted: set[str]) -> list[Result]:
    if cfg is None:
        return []
    out = []
    for repo in sorted(cfg.enabled_repo_list()):
        try:
            have = set(p.repo_labels(repo))
            missing = sorted(wanted - have)
            # GitHub compares label names without case, and the operator types the intake label's.
            if cfg.intake_label and cfg.intake_label.casefold() not in {name.casefold() for name in have}:
                missing.append(cfg.intake_label)
        except Exception as e:  # noqa: BLE001
            out.append(Result(f"labels:{repo}", FAIL, f"could not list labels: {e}",
                              "check the App is installed on the repo with issues permission"))
            continue
        if missing:
            out.append(Result(f"labels:{repo}", FAIL, "missing " + ", ".join(missing),
                              f"run `biffo-fleet onboard {repo}`"))
        else:
            out.append(Result(f"labels:{repo}", OK, "all canonical labels present"
                              + (f", and the intake label {cfg.intake_label}" if cfg.intake_label else "")))
    return out


def check_agent_path(p: Probes) -> Result:
    """Which PATH the runtime and smoke checks search. Without the poller unit's, it is this process's, which may
    not be the agents'. No unit at all is normal under another supervisor; a unit whose PATH cannot be told is only
    ever a warning."""
    path, source = p.agent_path()
    if path:
        return Result("agent-path", OK, f"agents' PATH read from {source}")
    detail = f"{source}: runtimes and smoke commands are checked on this process's PATH"
    if source.startswith(runtimes.NO_UNIT):
        return Result("agent-path", OK, detail)
    return Result("agent-path", WARN, detail,
                  "leave one poller service with an `Environment=PATH=` line in that directory (`biffo-fleet service "
                  "install` writes one); under another supervisor, run doctor with the PATH it gives the poller")


def check_runtimes(p: Probes, cfg: config.Config | None) -> list[Result]:
    """A repo declaring a Node or Python the fleet's agents do not run: they cannot test it as its CI does. Only
    ever a warning."""
    if cfg is None:
        return []
    out = []
    installed = functools.cache(p.agent_runtime)
    for repo in sorted(cfg.enabled_repo_list()):
        try:
            found = runtimes.compare_repo(p.declared_runtimes(repo), installed)
        except Exception as e:  # noqa: BLE001
            out.append(Result(f"runtime:{repo}", WARN, f"{repo}: could not be checked: {e}",
                              "check the App is installed on the repo with contents permission, then run doctor again"))
            continue
        warned = [_runtime_warning(repo, f) for f in found if f.status != runtimes.MATCH]
        if warned:
            out.extend(warned)
            continue
        detail = "; ".join(f"{f.file} declares {f.declared}, installed {f.installed}" for f in found)
        out.append(Result(f"runtime:{repo}", OK, detail or "declares no Node or Python version"))
    return out


def _runtime_warning(repo: str, f: runtimes.Finding) -> Result:
    name, tool = f"runtime:{repo}", runtimes.TOOLS[f.runtime]
    if f.status == runtimes.UNCHECKED:
        probe = "uv python find" if f.uv else f"{tool} --version"
        return Result(name, WARN, f"{repo}: {f.file} could not be checked: {f.reason}",
                      f"check {f.file} on the repo's base branch and that `{probe}` works, then run doctor again")
    fix = (f"run `uv python install {f.declared.split()[0]}` as the user the fleet's agents run as" if f.uv else
           f"install the declared {f.runtime} where the fleet's agents find `{tool}` on PATH")
    return Result(name, WARN, f"{repo}: {f.file} declares {f.runtime} {f.declared}, but {f.have()}",
                  f"{fix} (in a container, build a derived image)")


def check_smoke(p: Probes, cfg: config.Config | None) -> list[Result]:
    """Each enabled repo's configured smoke command, run as an agent would run it. A repo without one runs nothing."""
    if cfg is None:
        return []
    out = []
    for repo in sorted(cfg.enabled_repo_list()):
        command = cfg.smoke_commands.get(repo, "").strip()
        if not command:
            continue
        try:
            cause = p.smoke(repo, command, cfg.smoke_timeout_seconds)
        except Exception as e:  # noqa: BLE001
            cause = f"could not be run: {e}"
        if cause is None:
            out.append(Result(f"smoke:{repo}", OK, "the smoke command passed"))
            continue
        out.append(Result(f"smoke:{repo}", FAIL, " ".join(cause.split()),
                          "add the missing library, tool or version where the fleet's agents run (see Extra tools in "
                          "docs/operating/organisation.md), or correct [smoke.commands] in config.toml"))
    return out


def run_checks(p: Probes | None = None, path: Path | None = None) -> list[Result]:
    from consumer.onboard import canonical_labels

    p = p or Probes()
    results = check_tools(p)
    results.append(check_claude_login(p))
    cfg_result, cfg = check_config(path or config.config_path())
    results.append(cfg_result)
    if cfg is not None:
        results.append(check_fleet_repo(cfg))
    results.append(check_app_permissions(p))
    if cfg is not None and (extra := check_readonly_extra_permissions(p, cfg)):
        results.append(extra)
    if cfg is not None and cfg.event_source == "delivery-log":  # no AWS: neither ingress nor queue to check
        results.append(check_delivery_log(p))
    else:
        results.append(check_ingress(p, cfg))
        results.append(check_sqs(p))
    results.extend(check_labels(p, cfg, set(canonical_labels())))
    if cfg is not None:
        results.append(check_agent_path(p))
    results.extend(check_runtimes(p, cfg))
    results.extend(check_smoke(p, cfg))
    if cfg is not None:
        results.extend(check_could_not_run(cfg))  # after the smoke commands: a pass drops the repo's reports
    return results


def main(args=None) -> int:
    results = run_checks()
    for r in results:
        print(f"[{r.status.upper():4}] {r.name}: {r.detail}")
        if r.status != OK and r.fix:
            print(f"        fix: {r.fix}")
    failed = [r for r in results if r.status == FAIL]
    print(f"{len(results) - len(failed)}/{len(results)} checks passed" if failed else "all checks passed")
    return 1 if failed else 0

