"""`biffo-fleet setup`: one guided, resumable command over `init`, `onboard`, `doctor` and `service install`.

The steps: create the App, wait for the operator to install it, ask for the intake label, choose repos among those the
App can see, create their labels and enable them, run `doctor`, offer the systemd service. Nothing records progress:
every step is skipped when the real state (the config and key, the App's installations, the enabled list,
the repos' labels, the unit files) shows it is done, so an interrupted run resumes where it stopped and a
finished one changes nothing.

consumer.gh_app binds the App's id and key path when it is first imported, so nothing here may import it
before the config exists.

Everything that touches the terminal, the network or the machine is a field of `Env`, so tests run against
fakes.
"""
from __future__ import annotations

import argparse
import os
import select
import shutil
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from consumer import config, doctor, init_app, onboard, service_install

DEFAULT_SOURCE = "delivery-log"
# GitHub logs deliveries only for an App with an active webhook; it need not answer (a documentation address).
PLACEHOLDER_WEBHOOK = "https://192.0.2.1/webhook"
INSTALL_POLL_SECONDS = 5.0
PAGE_FILE = "create-app.html"


class SetupError(RuntimeError):
    """Setup cannot go on; the message says what to do before running it again."""


def _ask(prompt: str) -> str | None:
    """The operator's answer; None when there is no input to read."""
    try:
        return input(prompt).strip()
    except EOFError:
        print()
        return None


def _say(text: str) -> None:
    print(text, flush=True)


def _read_line(timeout: float) -> str | None:
    try:
        if not select.select([sys.stdin], [], [], timeout)[0]:
            return None
        line = sys.stdin.readline()
    except (OSError, ValueError) as e:
        raise EOFError from e
    if not line:
        raise EOFError
    return line


def in_container() -> bool:
    return Path("/.dockerenv").exists() or Path("/run/.containerenv").exists()


def headless() -> bool:
    """True where no browser on this machine can be expected to reach the operator."""
    if in_container() or os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"):
        return True
    return sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def systemd_available() -> bool:
    if not shutil.which("systemctl"):
        return False
    try:
        return subprocess.run(["systemctl", "--user", "show-environment"], capture_output=True,
                              timeout=20, check=False).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def visible_repos() -> list[tuple[str, bool]]:
    """(owner/repo, is private) for every repo any installation of the App can see."""
    from consumer import gh_app

    found: dict[str, bool] = {}
    for owner in sorted(gh_app.discover_installations(force=True)):
        for row in onboard.installation_repos(owner):
            found[row["full_name"]] = row.get("private") is True  # unknown counts as public: it warns
    return sorted(found.items())


def wait_for_code(args: argparse.Namespace, no_browser: bool, read_paste: Callable[[float], str | None],
                  say: Callable[[str], None]) -> Callable[..., str]:
    """init's wait for the manifest code, extended for a machine the operator's browser may not be on."""

    def wait(manifest: dict, post_url: str, state: str, port: int) -> str:
        page = config.config_path().parent / PAGE_FILE
        if no_browser:
            text = init_app.start_page(manifest, post_url)
            page.parent.mkdir(parents=True, exist_ok=True)
            page.write_text(text)
            say("No browser opens here. Create the App from your own machine in one of these ways:")
            say(f"  a. Make port {port} of this machine reachable as 127.0.0.1:{port} on yours, then open the "
                "address below.")
            say(f"     Over SSH:       ssh -L {port}:127.0.0.1:{port} <this host>")
            say(f"     In a container: publish -p 127.0.0.1:{port}:{port} and run setup with --bind 0.0.0.0")
            say(f"  b. Without a port: save the page below (also in {page}) as a .html file on your machine and "
                "open it.")
            say("     After you approve, the browser fails to load a 127.0.0.1 address: copy that address from "
                "the address bar and paste it here.")
            say(f"----- {PAGE_FILE} -----\n{text}\n----- end -----")
        say("If the browser ends on a page that does not load, paste its address (or the code in it) here "
            "and press Enter.")
        try:
            return init_app.wait_for_code(manifest, post_url, state, port, announce=say, bind=args.bind,
                                          open_browser=not no_browser, read_paste=read_paste)
        finally:
            page.unlink(missing_ok=True)

    return wait


def github_user_exists(login: str) -> bool | None:
    """Whether GitHub has a user or organisation with this login (a public, unauthenticated lookup); None
    when GitHub could not say, such as offline or rate-limited: setup then goes on without the check."""
    req = urllib.request.Request(f"https://api.github.com/users/{urllib.parse.quote(login, safe='')}",
                                 headers={"Accept": "application/vnd.github+json", "User-Agent": "biffo-fleet"})
    try:
        with urllib.request.urlopen(req, timeout=15):
            return True
    except urllib.error.HTTPError as e:
        return False if e.code == 404 else None
    except OSError:
        return None


@dataclass
class Env:
    """The external steps of setup; tests replace them."""
    ask: Callable[[str], str | None] = _ask
    say: Callable[[str], None] = _say
    read_paste: Callable[[float], str | None] = _read_line
    headless: Callable[[], bool] = headless
    flow: Callable[..., init_app.Flow] | None = None  # (args, env) -> Flow; None: the real one
    probes: Callable[[], doctor.Probes] | None = None  # None: doctor.Probes
    visible_repos: Callable[[], list] = visible_repos
    user_exists: Callable[[str], bool | None] = github_user_exists
    existing_labels: Callable[[str], set] = onboard._existing_labels
    create_label: Callable[[str, str, str, str], None] = onboard._create_label
    systemd_available: Callable[[], bool] = systemd_available
    unit_dir: Callable[[], Path] | None = None  # None: service_install.default_unit_dir
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic


def _real_flow(args: argparse.Namespace, env: Env) -> init_app.Flow:
    no_browser = args.no_browser or env.headless()
    return init_app.Flow(wait_for_code=wait_for_code(args, no_browser, env.read_paste, env.say))


def _required(env: Env, value: str | None, prompt: str, flag: str) -> str:
    value = value or env.ask(f"{prompt}: ")
    if not value:
        raise SetupError(f"{prompt} is needed: pass {flag}")
    return value


def _unit_dir(env: Env) -> Path:
    return (env.unit_dir or service_install.default_unit_dir)()


def _queue_url(args: argparse.Namespace, env: Env) -> str:
    """From the flag, the environment or an already installed unit; asked for only when none has it."""
    found = args.queue_url or os.environ.get("QUEUE_URL")
    units = service_install.poller_units(_unit_dir(env))
    if not found and len(units) == 1:
        found = service_install.unit_environment(units[0]).get("QUEUE_URL", (None,))[0]
    return _required(env, found, "the ingress queue URL (Terraform output queue_url)", "--queue-url")


def _owners(args: argparse.Namespace, env: Env) -> list[str]:
    if args.owner:
        logins = list(args.owner)
    else:
        answer = _required(env, None, "your GitHub login (whose comments count as the owner's)", "--owner")
        logins = answer.replace(",", " ").split()
    for login in logins:
        if env.user_exists(login) is False:
            raise SetupError(f"{login!r} is not a GitHub login: check the spelling and run setup again "
                             "(nothing was saved)")
    return logins


def _move_leftovers(cfg_dir: Path, org: str | None, env: Env) -> None:
    """A key or secret without a config: a run stopped while writing them. Their App cannot be identified, so
    they are set aside (never deleted) and the App is created again."""
    for name in ("app.pem", "webhook-secret"):
        path = cfg_dir / name
        if not path.exists():
            continue
        aside, n = path.with_name(f"{name}.orphaned"), 1
        while aside.exists():
            aside, n = path.with_name(f"{name}.orphaned{n}"), n + 1
        path.rename(aside)
        owner = f"/organizations/{org}" if org else ""
        env.say(f"{path} was left by an unfinished run: moved to {aside}. If that run created an App, delete it "
                f"at {init_app.GITHUB}{owner}/settings/apps")


def step_app(args: argparse.Namespace, env: Env, cfg_path: Path) -> tuple[config.Config, str | None]:
    """The App and the config. Returns the config and, for SQS, the queue URL."""
    exists = cfg_path.exists()
    cfg = config.load(cfg_path)
    source = cfg.event_source if exists else (args.source or DEFAULT_SOURCE)
    if args.source and args.source != source:
        raise SetupError(f"{cfg_path} uses the {source} event source; to change it, edit [events] source there")
    env.say(f"event source: {source}" + (" (no AWS; --source sqs uses the AWS ingress)"
                                         if source == "delivery-log" else " (the AWS ingress)"))
    if exists:
        if not cfg.app_id or not cfg.key_path.is_file():
            raise SetupError(f"{cfg_path} exists but names no App with a key at {cfg.key_path}; set [app] id and "
                             "key_path, or move the file aside and run setup again")
        queue_url = _queue_url(args, env) if source == "sqs" else None
        env.say(f"App: already created ({cfg.app_slug}, {cfg_path})")
        if not cfg.owner_logins:
            logins = onboard._array_literal(_owners(args, env))
            onboard.write_config(cfg_path, onboard.set_toml_key(cfg_path.read_text(), "owners", "logins", logins))
        return config.load(cfg_path), queue_url
    webhook, ingress, queue_url = args.webhook_url, None, None
    if source == "sqs":  # asked before the App exists: its webhook is set by the manifest
        webhook = ingress = _required(env, webhook, "the ingress webhook URL (Terraform output webhook_url)",
                                      "--webhook-url")
        queue_url = _queue_url(args, env)
    owners = _owners(args, env)
    _move_leftovers(cfg_path.parent, args.org, env)
    init_args = argparse.Namespace(
        owner=owners, org=args.org, name=args.name or default_app_name(args.org or owners[0]), homepage=args.homepage, port=args.port, force=False,
        webhook_url=webhook or PLACEHOLDER_WEBHOOK, event_source=source, ingress_url=ingress, guided=True)
    if init_app.run(init_args, (env.flow or _real_flow)(args, env)) != 0:
        raise SetupError("creating the App did not finish; see the `init:` message above")
    return config.load(cfg_path), queue_url


def step_installed(args: argparse.Namespace, env: Env, cfg: config.Config, probes: doctor.Probes) -> None:
    deadline = env.clock() + args.wait
    announced, last_error = False, ""
    while True:
        try:
            installs = probes.installation_permissions()
            error = ""
        except Exception as e:  # noqa: BLE001 -- retried until the deadline
            installs, error = {}, str(e)
        if installs:
            env.say(f"App installed on: {', '.join(sorted(installs))}")
            return
        if not announced:
            env.say(f"Install the App on your account or organisation, choosing the repos the fleet may see:\n"
                    f"  {init_app.GITHUB}/apps/{cfg.app_slug}/installations/new\nWaiting for the installation...")
            announced = True
        if error and error != last_error:
            env.say(f"cannot read the App's installations yet: {error}")
            last_error = error
        if env.clock() >= deadline:
            raise SetupError("the App is not installed yet; install it, then run `biffo-fleet setup` again")
        env.sleep(INSTALL_POLL_SECONDS)


def default_app_name(account: str) -> str:
    """App names are unique across all of GitHub, and `biffo-fleet` is taken; the account's own name normally
    is not. GitHub allows 34 characters."""
    return f"biffo-fleet-{account}"[:34].rstrip("-")


def _saved_intake(cfg_path: Path) -> str | None:
    """The `[intake] label` the config file holds, blank included; None when it holds none (never answered)."""
    return tomllib.loads(cfg_path.read_text()).get("intake", {}).get("label")


def step_intake(args: argparse.Namespace, env: Env, cfg_path: Path) -> None:
    """Save the intake label, a blank one too, so a later run does not ask again."""
    saved = _saved_intake(cfg_path)
    label = args.intake_label
    if label is None and saved is None:
        while True:
            answer = env.ask("Only pick up issues with this label (blank = every new issue): ")
            if answer is None:  # no input: nothing was answered, so nothing is saved
                env.say("intake label: not set; every new issue is picked up (--intake-label sets one)")
                return
            try:
                label = config.check_intake_label(answer)
                break
            except config.ConfigError as e:
                env.say(str(e))
    if label is not None:
        label = config.check_intake_label(label)
        if label != saved:
            literal = onboard._array_literal([label])[1:-1]  # one TOML string
            onboard.write_config(cfg_path, onboard.set_toml_key(cfg_path.read_text(), "intake", "label", literal))
    label = config.load(cfg_path).intake_label
    env.say(f"intake label: {label}" if label else "intake label: none; every new issue is picked up")


def _match(name: str, visible: dict[str, bool]) -> str | None:
    return next((repo for repo in visible if repo.lower() == name.lower()), None)


def _choose(env: Env, visible: dict[str, bool]) -> list[str]:
    names = list(visible)
    env.say("Repos the App can see:")
    for number, repo in enumerate(names, 1):
        env.say(f"  {number}. {repo} ({'private' if visible[repo] else 'PUBLIC'})")
    while True:
        answer = env.ask("Repos to enable (numbers or owner/repo, separated by spaces; `all`): ")
        if answer is None:
            raise SetupError("no repo chosen; run `biffo-fleet setup` again, or pass --repo owner/repo")
        if not answer:
            env.say("Enter at least one repo number or name, or `all`.")
            continue
        if answer.lower() == "all":
            return names
        chosen, bad = [], []
        for word in answer.replace(",", " ").split():
            if word.isdigit():
                repo = names[int(word) - 1] if 0 < int(word) <= len(names) else None
            else:
                repo = _match(word, visible)
            chosen.append(repo) if repo else bad.append(word)
        if chosen and not bad:
            return list(dict.fromkeys(chosen))
        env.say(f"not in the list: {' '.join(bad) or answer}")


def _confirm_public(args: argparse.Namespace, env: Env, repo: str) -> bool:
    env.say(f"WARNING: {repo} is PUBLIC. Anyone with a GitHub account can write issues, pull requests and "
            "comments there, and that text is untrusted input to agents that run unconfined on this machine. "
            "Read the security model (docs/security) first.")
    if args.allow_public:
        return True
    if (env.ask(f"Enable the public repo {repo}? Type yes: ") or "").lower() == "yes":
        return True
    env.say(f"{repo}: not enabled (--allow-public enables public repos without asking)")
    return False


def step_repos(args: argparse.Namespace, env: Env, cfg_path: Path) -> None:
    enabled = config.load(cfg_path).enabled_repo_list()
    have = {r.lower() for r in enabled}
    asked = [r for r in (args.repo or []) if r.lower() not in have]
    chosen: list[str] = []
    if asked or (not args.repo and not enabled):
        visible = dict(env.visible_repos())
        if not visible:
            raise SetupError("the App can see no repos; add some to its installation on GitHub, then run setup again")
        if asked:
            unseen = [r for r in asked if not _match(r, visible)]
            if unseen:
                raise SetupError(f"the App cannot see {', '.join(unseen)}; add it to the App's installation")
            picked = [_match(r, visible) for r in asked]
        else:
            picked = _choose(env, visible)
        chosen = [r for r in picked if visible[r] or _confirm_public(args, env, r)]
        if not chosen and not enabled:
            raise SetupError("no repo enabled")
    intake = config.load(cfg_path).intake_label
    for repo in [*sorted(enabled), *chosen]:  # labels first: the poller must never act on a repo without them
        created = onboard.create_labels(repo, env.existing_labels, env.create_label, say=lambda _: None,
                                        intake=intake)
        env.say(f"{repo}: labels " + (f"created ({', '.join(created)})" if created else "present"))
    for repo in onboard.enable_repos(chosen, cfg_path):  # one write: a stopped run asks for the choice again
        env.say(f"{repo}: enabled")
    env.say(f"enabled repos: {', '.join(sorted(config.load(cfg_path).enabled_repo_list()))}")


def step_doctor(env: Env, cfg_path: Path, probes: doctor.Probes) -> None:
    results = doctor.run_checks(probes, cfg_path)
    for r in results:
        env.say(f"[{r.status.upper():4}] {r.name}: {r.detail}")
        if r.status != doctor.OK and r.fix:
            env.say(f"        fix: {r.fix}")
    if any(r.status == doctor.FAIL for r in results):
        raise SetupError("doctor found problems; apply the fixes above, then run `biffo-fleet setup` again")


def step_service(args: argparse.Namespace, env: Env, cfg: config.Config, queue_url: str | None) -> None:
    run_it = "run `biffo-fleet run` under your supervisor"
    if cfg.event_source == "sqs":
        run_it += ", with QUEUE_URL and GITHUB_WEBHOOK_SECRET set"
    if args.service is False:
        env.say(f"service: skipped; {run_it}")
        return
    if not env.systemd_available():
        if args.service:
            raise SetupError(f"systemd user services are not available here; {run_it}")
        env.say(f"service: systemd user services are not available here; {run_it}")
        return
    dest = _unit_dir(env)
    units = service_install.poller_units(dest)
    if units and all(u.name != service_install.UNIT_NAME for u in units):  # never add a second poller
        env.say(f"service: already installed in {dest} as {', '.join(u.name for u in units)}; not adding another")
        return
    present = [(dest / name).exists() for name in (service_install.UNIT_NAME, service_install.SLICE_NAME)]
    start = f"systemctl --user daemon-reload && systemctl --user enable --now {service_install.UNIT_NAME}"
    if all(present):
        env.say(f"service: already installed in {dest}; start it with: {start}")
        return
    wanted = args.service or any(present)  # half installed: an earlier run was stopped, so it was wanted
    if not wanted and (env.ask("Install the systemd user service? [y/N]: ") or "").lower() not in ("y", "yes"):
        env.say(f"service: not installed; {run_it}, or run `biffo-fleet setup --service`")
        return
    service_args = argparse.Namespace(
        queue_url=queue_url, region=args.region, max_concurrency=8, memory_max="18G", workdir=None, python=None,
        secret_file=None, dest=str(dest), force=False)
    if service_install.install(service_args, keep_existing=True) != 0:
        raise SetupError("the service was not installed")


def run(args: argparse.Namespace, env: Env | None = None) -> int:
    env = env or Env()
    cfg_path = config.config_path()
    try:
        if args.intake_label is not None:  # refused before anything is created
            config.check_intake_label(args.intake_label)
        cfg, queue_url = step_app(args, env, cfg_path)
        probes = (env.probes or doctor.Probes)()
        if queue_url:
            probes.environ = {**probes.environ, "QUEUE_URL": queue_url}
        step_installed(args, env, cfg, probes)
        step_intake(args, env, cfg_path)
        step_repos(args, env, cfg_path)
        step_doctor(env, cfg_path, probes)
        step_service(args, env, config.load(cfg_path), queue_url)
    except KeyboardInterrupt:
        print("\nsetup: interrupted; run `biffo-fleet setup` again to resume", file=sys.stderr)
        return 130
    except (SetupError, config.ConfigError, tomllib.TOMLDecodeError) as e:
        print(f"setup: {e}", file=sys.stderr)
        return 1
    except Exception as e:  # noqa: BLE001 -- a network or file error: the next run resumes
        print(f"setup: {e}\nsetup: run `biffo-fleet setup` again to resume", file=sys.stderr)
        return 1
    env.say("setup complete")
    return 0
