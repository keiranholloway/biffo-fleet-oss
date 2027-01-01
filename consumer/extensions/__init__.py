"""The extension interface: optional behaviour the fleet core does not carry.

An extension is a subclass of `Extension` named in the config's `[extensions] enabled` list and registered
in `AVAILABLE`. Core code never imports an extension's modules; it calls the module-level functions here,
which fold the hooks of every ENABLED extension and, with none enabled, return the neutral answer
(nothing classified, nothing waited on, nothing routed, no addition to a brief).

Hooks:
  - issue classifiers:        classify_issue, wait_before_implement, run_classified, after_classified_run,
                              triage_bounce
  - closing by code:          close_condition
  - wait-reason providers:    wait_reason, post_merge_met, filter_unmet, wait_note, on_upstream_wait_met,
                              never_deploys, delivery_route, check_pass_repo
  - ownership-guard routing:  route_owned_paths, route_refused_pr
  - environment-brief:        environment_brief_lines, agent_env, push_env
  - agent-brief additions:    agent_brief_additions
"""
from __future__ import annotations

import importlib
from pathlib import Path

from consumer import config

KIND_CORE_UPGRADE = "core-upgrade"  # classify_issue's answer for a repo's core-staleness issue

# name -> "module:Class". Loaded only when the config enables the name, so a disabled extension's modules
# are never imported.
AVAILABLE: dict[str, str] = {"biffo": "consumer.extensions.biffo:BiffoExtension"}


class NoRouting:
    """The ownership-guard routing answer when nothing was routed (what the core uses with no extension)."""

    routed = False
    step_failed = False
    error = ""
    template_issue = None
    target_repo = ""
    user_paths: list = []


class Extension:
    """Base class: every hook has a neutral default, so an extension overrides only what it provides."""

    name = ""

    # --- issue classifiers
    def classify_issue(self, repo: str, title: str, body: str = "") -> str | None:
        """A kind string for an issue that needs special handling, else None."""
        return None

    def wait_before_implement(self, kind: str, repo: str, number: int) -> str | None:
        """An outcome string when the classified issue must wait instead of being implemented, else None."""
        return None

    def run_classified(self, kind: str, workdir, repo: str, default_branch: str, owner_text: str = "",
                       result: dict | None = None, timeout: int | None = None):
        """(token, full_text, branch) for the classified issue's first attempt, or None for the normal agent run.
        A run that ended without a verdict names why in result["cause"] (one of no_verdict.CAUSES). `timeout` is
        the wall-clock cap for an agent the run launches (no_verdict.settle()'s)."""
        return None

    def after_classified_run(self, kind: str, repo: str, number: int, token, full_text: str) -> str | None:
        """An outcome string when the run's result puts the issue into a wait, else None."""
        return None

    def triage_bounce(self, repo: str, number: int, body: str, ask: str, full_text: str) -> str | None:
        """An outcome string when a NOT_READY issue is sent back to its source, else None."""
        return None

    # --- closing by code
    def close_condition(self, repo: str, title: str, body: str) -> str | None:
        """What was read, when code can see the issue's condition is met; None when it is not met, cannot be read or
        is not this extension's to judge (close_by_code.close_if_met())."""
        return None

    # --- wait-reason providers
    def wait_reason(self, waiter_repo: str, target, info: dict | None = None):
        """(reason, needed release or "") when a closed `target` is not yet effective for `waiter_repo`, else None."""
        return None

    def post_merge_met(self, waiter: str | None, target, info: dict, shas: list[str]) -> bool | None:
        """Whether an open post-merge `target` (its fix merged) is met; None when this extension has no say."""
        return None

    def filter_unmet(self, item, unmet: list) -> list:
        """`unmet` minus the targets the item's own work delivers."""
        return unmet

    def wait_note(self, item, rec: dict, unmet: list) -> str:
        """Records why targets are unmet and arranges what delivers them; the note, or ""."""
        return ""

    def on_upstream_wait_met(self, item, rec: dict) -> str | None:
        """An outcome string when an upstream-change wait that is met still has to wait on something, else None."""
        return None

    def never_deploys(self, repo: str) -> bool:
        """True for a repo this extension knows never deploys (so no deploy is waited for)."""
        return False

    def delivery_route(self, repo: str, pr_number: int, sha: str) -> dict | None:
        """For a merged PR in a repo that never deploys: {"repo", "workflow", "sha"} of the deploy it reaches in
        another repo (sha "" while it has not been delivered there); None when this extension has no say; reads.COULD_NOT_READ when
        the route could not be read (callers never take it as "no route")."""
        return None

    def check_pass_repo(self, repo: str) -> None:
        """Per-repo maintenance run by the waiting check pass. Never raises."""

    # --- ownership-guard routing
    def route_owned_paths(self, workdir, repo: str, number: int, title: str):
        """Routes changed paths this repo does not own elsewhere; a result with routed/error/user_paths, or None."""
        return None

    def route_refused_pr(self, workdir, repo: str, pr_number: int, pr_title: str, agent: str, reason: str,
                         head_ref: str, context: str = "") -> str | None:
        """A description when a push the ownership guard refused was routed upstream, else None."""
        return None

    def wait_if_unpublished(self, repo: str, number: int, output: str) -> str | None:
        """A description when a commit/push failure is an npm not-yet-published version, now waited on, else None."""
        return None

    # --- environment / agent brief additions
    def environment_brief_lines(self, repo: str | None) -> dict[str, bool]:
        """Extra "Available in this environment" rows: name -> present."""
        return {}

    def agent_env(self, repo: str, include_live_test: bool = False) -> dict:
        """Extra environment variables for an agent dispatched against `repo`."""
        return {}

    def push_env(self, workdir: Path, env: dict | None) -> tuple[dict | None, str | None]:
        """(env_for_push, failure reason); the env unchanged and no failure by default."""
        return env, None

    def agent_brief_additions(self, agent: str, repo: str | None) -> str:
        """Text appended to an agent's brief."""
        return ""


_loaded: dict[str, Extension] = {}


def enabled_names() -> tuple[str, ...]:
    return tuple(config.get().extensions)


def active() -> list[Extension]:
    """The enabled extensions, in config order. An unknown name is a ConfigError, never silently ignored."""
    out = []
    for name in enabled_names():
        if name not in AVAILABLE:
            raise config.ConfigError(f"config: [extensions] enabled names unknown extension {name!r}")
        if name not in _loaded:
            module, _, cls = AVAILABLE[name].partition(":")
            _loaded[name] = getattr(importlib.import_module(module), cls)()
        out.append(_loaded[name])
    return out


def is_enabled(name: str) -> bool:
    return name in enabled_names()


def _first(method: str, *args, **kwargs):
    for ext in active():
        result = getattr(ext, method)(*args, **kwargs)
        if result is not None:
            return result
    return None


# --- issue classifiers
def classify_issue(repo: str, title: str, body: str = "") -> str | None:
    return _first("classify_issue", repo, title, body)


def wait_before_implement(kind: str | None, repo: str, number: int) -> str | None:
    return _first("wait_before_implement", kind, repo, number) if kind else None


def run_classified(kind: str, workdir, repo: str, default_branch: str, owner_text: str = "",
                   result: dict | None = None, timeout: int | None = None):
    return _first("run_classified", kind, workdir, repo, default_branch, owner_text, result, timeout)


def after_classified_run(kind: str | None, repo: str, number: int, token, full_text: str) -> str | None:
    return _first("after_classified_run", kind, repo, number, token, full_text) if kind else None


def triage_bounce(repo: str, number: int, body: str, ask: str, full_text: str) -> str | None:
    return _first("triage_bounce", repo, number, body, ask, full_text)


# --- closing by code
def close_condition(repo: str, title: str, body: str) -> str | None:
    return _first("close_condition", repo, title, body)


# --- wait-reason providers
def wait_reason(waiter_repo: str, target, info: dict | None = None):
    return _first("wait_reason", waiter_repo, target, info)


def post_merge_met(waiter: str | None, target, info: dict, shas: list[str]) -> bool | None:
    return _first("post_merge_met", waiter, target, info, shas)


def filter_unmet(item, unmet: list) -> list:
    for ext in active():
        unmet = ext.filter_unmet(item, unmet)
    return unmet


def wait_note(item, rec: dict, unmet: list) -> str:
    notes = [n for n in (ext.wait_note(item, rec, unmet) for ext in active()) if n]
    return "; ".join(notes)


def on_upstream_wait_met(item, rec: dict) -> str | None:
    return _first("on_upstream_wait_met", item, rec)


def never_deploys(repo: str) -> bool:
    return any(ext.never_deploys(repo) for ext in active())


def delivery_route(repo: str, pr_number: int, sha: str) -> dict | None:
    return _first("delivery_route", repo, pr_number, sha)


def check_pass_repo(repo: str) -> None:
    for ext in active():
        ext.check_pass_repo(repo)


# --- ownership-guard routing
def route_owned_paths(workdir, repo: str, number: int, title: str):
    result = _first("route_owned_paths", workdir, repo, number, title)
    return result if result is not None else NoRouting()


def route_refused_pr(workdir, repo: str, pr_number: int, pr_title: str, agent: str, reason: str, head_ref: str,
                     context: str = "") -> str | None:
    return _first("route_refused_pr", workdir, repo, pr_number, pr_title, agent, reason, head_ref, context)


def wait_if_unpublished(repo: str, number: int, output: str) -> str | None:
    return _first("wait_if_unpublished", repo, number, output)


# --- environment / agent brief additions
def environment_brief_lines(repo: str | None) -> dict[str, bool]:
    out: dict[str, bool] = {}
    for ext in active():
        out.update(ext.environment_brief_lines(repo))
    return out


def agent_env(repo: str, include_live_test: bool = False) -> dict:
    out: dict = {}
    for ext in active():
        out.update(ext.agent_env(repo, include_live_test))
    return out


def push_env(workdir: Path, env: dict | None) -> tuple[dict | None, str | None]:
    for ext in active():
        env, failure = ext.push_env(workdir, env)
        if failure:
            return env, failure
    return env, None


def agent_brief_additions(agent: str, repo: str | None = None) -> str:
    return "".join(ext.agent_brief_additions(agent, repo) for ext in active())
