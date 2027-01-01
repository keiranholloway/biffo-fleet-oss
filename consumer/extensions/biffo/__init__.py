"""The `biffo` extension: the features specific to biffo-template instances, optional and off by default.

Enabled with `[extensions] enabled = ["biffo"]` in the operator config. It provides:
  - core upgrades: an instance's core-staleness issue runs `biffo core upgrade` (core_upgrade.py);
  - template routing: template-owned changes are filed upstream and waited on (template_routing.py);
  - core waits: a closed template change is not met for an instance until its core contains it (core_wait.py);
  - the Postgres test lane's push environment (pg_test_dsn.py);
  - live-test credentials for the verifier (live_credentials.py);
  - bin/live-signin.sh and bin/live-write.sh, the verifier's live sign-in and dev-write helpers, and the
    `biffo-feature-plan` skill (skills/biffo-feature-plan).

Nothing outside this package imports its modules; the core reaches it only through consumer.extensions.
"""
from __future__ import annotations

from consumer.extensions import KIND_CORE_UPGRADE, Extension


class BiffoExtension(Extension):
    name = "biffo"

    # --- issue classifiers
    def classify_issue(self, repo, title, body=""):
        from consumer.extensions.biffo import core_upgrade

        return KIND_CORE_UPGRADE if core_upgrade.is_staleness_issue(repo, title) else None

    def wait_before_implement(self, kind, repo, number):
        from consumer.extensions.biffo import core_upgrade

        if kind == KIND_CORE_UPGRADE:
            return core_upgrade.wait_on_open_upgrade_pr(repo, number)
        return None

    def run_classified(self, kind, workdir, repo, default_branch, owner_text="", result=None, timeout=None):
        from consumer.extensions.biffo import core_upgrade

        if kind == KIND_CORE_UPGRADE:
            return core_upgrade.run_upgrade(workdir, repo, default_branch, owner_text=owner_text, result=result,
                                            timeout=timeout)
        return None

    def after_classified_run(self, kind, repo, number, token, full_text):
        from consumer.extensions.biffo import core_upgrade

        if kind == KIND_CORE_UPGRADE and token is None and (version := core_upgrade.unpublished_cli_version(full_text)):
            # The core-v tag exists before @biffo/cli is on npm: a short wait, never a failure or spent budget.
            if core_upgrade.wait_on_cli_publish(repo, number, version):
                return f"BLOCKED_ON @biffo/cli@{version} being published to npm: wait recorded"
        return None

    def triage_bounce(self, repo, number, body, ask, full_text):
        from consumer.extensions.biffo import template_routing

        if template_routing.routing_source(body) is not None:
            # A routed issue triage cannot use goes back to the instance, never parked here.
            return "NOT_READY: bounced to source: " + template_routing.bounce(number, body, ask, full_text)
        return None

    # --- closing by code
    def close_condition(self, repo, title, body):
        from consumer.extensions.biffo import core_upgrade

        return core_upgrade.staleness_met(repo, title, body)

    # --- wait-reason providers
    def wait_reason(self, waiter_repo, target, info=None):
        from consumer.extensions.biffo import core_wait

        return core_wait.core_wait_reason(waiter_repo, target, info)

    def post_merge_met(self, waiter, target, info, shas):
        from consumer.extensions.biffo import core_wait

        return core_wait.post_merge_met(waiter, target, info, shas)

    def filter_unmet(self, item, unmet):
        from consumer.extensions.biffo import core_wait

        return core_wait._staleness_unmet(item, unmet)

    def wait_note(self, item, rec, unmet):
        from consumer.extensions.biffo import core_wait

        return core_wait._core_wait(item, rec, unmet)

    def on_upstream_wait_met(self, item, rec):
        from consumer.extensions.biffo import core_wait

        return core_wait.on_upstream_wait_met(item, rec)

    def never_deploys(self, repo):
        from consumer.extensions.biffo import core_wait

        return repo.split("/", 1)[-1] == core_wait.TEMPLATE_REPO_NAME  # the template's deploy workflow skips itself

    def delivery_route(self, repo, pr_number, sha):
        from consumer.extensions.biffo import template_delivery

        return template_delivery.delivery_route(repo, pr_number, sha)

    def check_pass_repo(self, repo):
        from consumer.extensions.biffo import core_wait

        core_wait.supersede_stuck_upgrade(repo)

    # --- ownership-guard routing
    def route_owned_paths(self, workdir, repo, number, title):
        from consumer.extensions.biffo import template_routing

        return template_routing.route_template_owned(workdir, repo, number, title)

    def route_refused_pr(self, workdir, repo, pr_number, pr_title, agent, reason, head_ref, context=""):
        from consumer.extensions.biffo import template_routing

        return template_routing.route_refused_pr(workdir, repo, pr_number, pr_title, agent, reason, head_ref,
                                                 context=context)

    def wait_if_unpublished(self, repo, number, output):
        from consumer.extensions.biffo import core_upgrade

        return core_upgrade.wait_if_unpublished(repo, number, output)

    # --- environment / agent brief additions
    def environment_brief_lines(self, repo):
        from consumer.extensions.biffo import live_credentials

        return {"Live-test credentials": live_credentials.present(repo)} if repo else {}

    def agent_env(self, repo, include_live_test=False):
        from consumer.extensions.biffo import live_credentials

        if not include_live_test:
            return {}
        # Opt-in. Unconfigured owners degrade to the plain environment; a configured but missing/malformed
        # source raises rather than silently running without it.
        try:
            return live_credentials.live_test_credentials_for(repo)
        except live_credentials.LiveTestCredentialsNotConfigured:
            return {}

    def push_env(self, workdir, env):
        from consumer.extensions.biffo import pg_test_dsn

        return pg_test_dsn.push_env(workdir, env)
