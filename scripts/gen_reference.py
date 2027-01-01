#!/usr/bin/env python3
"""Generate docs/reference/ from the code, and check it has not drifted.

    python3 scripts/gen_reference.py           write the reference pages
    python3 scripts/gen_reference.py --check   exit 1 if any page on disk differs from the code

What is generated, and from where:
  config keys      consumer/config.py (every key `from_dict` reads) + the descriptions below
  env variables    every os.environ / os.getenv read in the non-test code
  CLI              consumer/cli.py's argparse parser
  labels           fleet-bounds.yml (the manifest the bounds guard keeps equal to the code)
  verdict tokens   fleet-bounds.yml
  routes           consumer/routes.py's ROUTES table
  agents           .claude/agents/*.md and .claude/settings/*.settings.json

A key, variable, label, token or agent the code has but the descriptions below do not is an error:
adding one to the code means describing it here. Stdlib only.
"""
from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
OUT = Path("docs/reference")

CONFIG_DESCRIPTIONS = {
    "app.id": "Numeric App ID of your GitHub App.",
    "app.slug": "The App's slug; the bot acts as `<slug>[bot]`.",
    "app.bot_user_id": "Numeric user ID of the bot (`GET /users/<slug>[bot]`), used for the commit email.",
    "app.key_path": "Path of the App's private key (PEM, mode 0600).",
    "owners.logins": "Human logins whose comments count as the owner's. The first is the primary owner.",
    "owners.legacy_fleet_logins": "Logins the fleet wrote as before it was a GitHub App, kept so old history is still recognised.",
    "repos.fleet": "The repo holding this fleet's own code: self-deploy, fleet faults, edge deploy, temp hygiene. Empty (the default, and what `setup` leaves): the liveness report is one \"Fleet liveness\" issue per enabled repo, listing only that repo's stuck items, and the held list one \"Fleet held items\" issue per enabled repo, listing only that repo's held items; the lost-login notice and other install-wide notices are one issue in the first enabled private repo (else the first enabled one), in name order; a fleet fault is filed nowhere, and the item goes to `needs-human` with its cause in a comment; so does an item whose fleet gap was recorded before the setting was removed, when its runs or retries next reach that gap; self-deploy, the edge-deploy issue and the `agent_ran` check do not run. A report that cannot be written is logged.",
    "repos.template": "Optional upstream template repo that template-owned changes are routed to. Setting it enables the `biffo` extension unless `[extensions] enabled` says otherwise.",
    "repos.enabled": "List of `owner/repo` the fleet acts on.",
    "repos.enabled_file": "File with one `owner/repo` per line, read fresh each time. Used when `enabled` is not given.",
    "events.source": "Where events come from: `sqs` (default, the AWS ingress queue) or `delivery-log` (the App's webhook delivery log, no AWS).",
    "intake.label": "Work only the issues that carry this label (default empty: every new issue). At most 50 characters, no comma, double quote or line break, not one of the fleet's own labels in any case. `setup` and `onboard` create it in each enabled repo; an issue without it is never acted on. A pull request is worked only if the fleet opened it or it carries the label, and a failed CI or deploy run is diagnosed only if its commit came from such a pull request. With the AWS edge, set the Terraform variable `intake_label` to the same value.",
    "aws.edge_lambda_name": "Name of the edge webhook-forwarder Lambda.",
    "aws.edge_log_group": "CloudWatch log group of that Lambda (default `/aws/lambda/<edge_lambda_name>`).",
    "aws.ingress_url": "Public webhook URL GitHub delivers to; `biffo-fleet doctor` probes it (default unset).",
    "aws.dashboard_bucket": "S3 bucket the poller writes the public usage-limit status (`fleet-status.json`) and the hourly `fleet-metrics.json` to; unset, nothing is published (`fleet-metrics.json` is still written to the state directory).",
    "smoke.commands": "Table of `owner/repo` = a short command `doctor` and each poller start run on a fresh checkout of the base branch, after installing dependencies, in the environment agents get. Only enabled repos are run. Default: none, so no repo code is run.",
    "smoke.timeout_seconds": "Time limit in seconds for each smoke command (default 300). The dependency install has its own 300 second limit.",
    "agents.heavy_hook_repos": "Repos whose pre-push hook legitimately runs for minutes.",
    "pr.title_format": "Table of repo to the title of the PRs the fleet opens there, also the commit and squash subject: "
                       "`{title}` (as written), `{type}` (its Conventional Commit prefix, else `feat`), `{subject}` "
                       "(the title without it), `{issue}`. Unset: the title written to the repo's `CONTRIBUTING.md`, "
                       "else `type: summary`.",
    "pr.template": "Table of repo to the path of its PR template, when it is not at a usual place such as "
                   "`.github/pull_request_template.md`. The PR body follows the template.",
    "pr.review_wait_minutes": "Table of `owner/repo = minutes`: how long a PR whose required review has not arrived "
                              "waits for it before a person is asked (default 30; `0`: no reviewer is expected, ask "
                              "at once).",
    "agents.max_consecutive_rebases": "Rebases of one PR the rebaser may resolve in a row before the PR waits on the merge order (default 5, at least 1).",
    "agents.claim_grace_minutes": "The liveness scan releases an in-progress issue back to `ready` when no run holds it and it was claimed more than this many minutes ago (default 10, at least 1).",
    "agents.headroom_percent": "Dispatch is deferred while the filesystem holding the work root (`[paths] work_dir`) has more than this percentage of its space or inodes used (default 85; above 0, at most 100). It is the whole filesystem, not only the fleet's files; in a container, the data volume's.",
    "agents.headroom_min_free_gb": "Judge space by free room instead of percentage: dispatch is deferred while that filesystem has fewer than this many GB (10^9 bytes) free (default `0`: use `headroom_percent`). When set, `headroom_percent` applies to inodes only.",
    "agents.readonly_extra_permissions": "Table of `owner` or `owner/repo` = list of extra permissions, read level only, added to the agents' read-only token (default: none). Allowed: `administration`, `deployments`, `discussions`, `environments`, `merge_queues`, `packages`, `pages`, `repository_projects`, `security_events`, `vulnerability_alerts`. The token covers every repo of the owner's installation.",
    "agents.timeouts": "Table of `owner/repo = seconds`: per-repo agent wall-clock cap (default 600).",
    "self_deploy.restart_window_minutes": "Longest a merged fleet release waits for a moment with no agent running before the poller restarts onto it (default 60; `0` restarts after each merge).",
    "retries.per_item": "Retries a step gets on an item the fleet could not read or write, at the following check passes, before the item waits on a fleet-gap issue (default 3; `0` allows none).",
    "branches.base": "Integration branch convention: workflows are dispatched and releases cut here (default `dev`).",
    "extensions.enabled": "Names of optional extensions to enable (`biffo`).",
    "paths.state_dir": "Where the fleet keeps its state (default `~/.biffo-fleet-state`).",
    "paths.cache_dir": "Cache directory (default `~/.cache/biffo-fleet`).",
    "paths.work_dir": "Where agents' checkouts are made (default `<cache_dir>/work`).",
    "paths.browser_dir": "Playwright browser install directory (default `~/.local/share/biffo-fleet/browser`).",
    "paths.heartbeat_path": "Heartbeat file the poller touches (default `~/.biffo-fleet-heartbeat`).",
    "paths.usage_log": "Usage log: JSON lines, one record per agent run (default `<state_dir>/usage.jsonl`).",
    "installations": "Optional table of `owner = installation id`. Left out, installations are discovered through `GET /app/installations` and cached.",
    "credentials.cloudwatch_readonly": "Table of `owner = path`: a JSON file of read-only CloudWatch credentials for that owner.",
    "credentials.live_test": "Table of `owner = path`: a JSON file of live-test credentials for that owner (`biffo` extension).",
    "credentials.live_test_ssm_prefixes": "Table of `owner = prefix`: SSM parameter prefix holding that owner's live-test credentials (`biffo` extension).",
    "delivery.local_clones": "Table of `owner/repo = path`: the local deploy clone whose HEAD is what runs; `delivered` waits for a merged commit to be contained in it.",
    "credentials.packages_token": "Table of `owner = path`: a file holding a read-only package-registry token for that owner.",
}

ENV_DESCRIPTIONS = {
    "BIFFO_FLEET_CONFIG": "Path of the operator config file (default `~/.config/biffo-fleet/config.toml`).",
    "FLEET_STATE_DIR": "Overrides `[paths] state_dir` for the state directory.",
    "FLEET_EVENT_STATE_PATH": "Overrides the path of the processed-events record.",
    "FLEET_HEARTBEAT_PATH": "Overrides `[paths] heartbeat_path`.",
    "FLEET_MAX_CONCURRENCY": "Number of events the poller works at once (default 5).",
    "FLEET_MAX_IN_PROGRESS_PER_REPO": "Cap on `fleet-in-progress` items per repo; empty means no per-repo cap.",
    "FLEET_VISIBILITY_EXTEND_SECONDS": "Seconds between the poller's extensions of an in-flight message's visibility (default 300).",
    "FLEET_BOT_LOGINS": "Comma-separated extra bot logins whose comments are ignored.",
    "FLEET_TEST_HARNESS": "Set by `scripts/test.sh`: marks a hermetic test run. Never set it in production.",
    "QUEUE_URL": "URL of the SQS queue the poller long-polls (the `queue_url` Terraform output); not used with `[events] source = 'delivery-log'`. In the forwarder Lambda: the queue it sends to.",
    "GITHUB_WEBHOOK_SECRET": "The App's webhook secret; the poller verifies the signature of every delivery from SQS with it. Not used with the delivery log.",
    "INTAKE_LABEL": "Forwarder Lambda only: the `[intake] label`, so the event that adds it is passed on.",
    "ENABLED_REPOS": "Forwarder Lambda only: comma-separated `owner/repo` allow-list applied at the edge.",
    "PLAYWRIGHT_BROWSERS_PATH": "Read to find installed browsers; set by the fleet for agents from `[paths] browser_dir`.",
    "ANTHROPIC_API_KEY": "Read by `biffo-fleet doctor` when its test run cannot tell whether Claude authenticates (offline, say): if set, counts as a login (otherwise `claude auth status` is used).",
    "SSH_CONNECTION": "Read by `biffo-fleet setup`: set in an SSH session, so no browser is opened.",
    "SSH_TTY": "Read by `biffo-fleet setup`, as `SSH_CONNECTION`.",
    "DISPLAY": "Read by `biffo-fleet setup`: on Linux, with neither this nor `WAYLAND_DISPLAY`, no browser is opened.",
    "WAYLAND_DISPLAY": "Read by `biffo-fleet setup`, as `DISPLAY`.",
}
ENV_IGNORED = {"PATH", "GIT_CONFIG_COUNT", "NODE_PATH", "name"}

LABEL_DESCRIPTIONS = {
    "ready": "State: triaged and buildable; the next free slot claims it.",
    "fleet-in-progress": "State: an agent holds the item under a lease. (`fleet-v2-in-progress` is still recognised during migration.)",
    "waiting": "State: waiting on conditions listed in the item's fleet-record comment; its next step runs when they are met.",
    "needs-human": "State: the fleet stops and a person decides or clears it.",
    "epic": "Marker: the issue is a tracker that is broken into milestones.",
    "closed-by-fleet": "Marker: the fleet closed this issue itself after its closer verified it.",
    "deploy-failure": "Marker: the issue was filed for a failed deploy run.",
}
MARKER_DESCRIPTIONS = {
    "fleet-record": "The one fleet comment on an item: its waiting conditions, failure and budget record.",
    "biffo-verifier": "Marks the verifier's evidence comment.",
    "biffo-verification-record": "Marks the verifier's structured verification record.",
    "fleet-closure-gaps": "Marks the closer's list of gaps found.",
}

# verdict-token group in fleet-bounds.yml -> agent name
TOKEN_GROUP_AGENT = {
    "build": "builder", "closure": "closer", "decider": "decider", "implementer": "implementer",
    "planner": "planner", "prosecutor": "prosecutor", "rebase": "rebaser", "triage": "triage",
}
AGENT_ROLE = {
    "prosecutor": "Tries to prove a PR is not done. Its verdict decides merge or rework.",
    "triage": "Decides whether a new issue is ready to implement.",
    "implementer": "Writes the code an issue asks for; a deterministic step commits and opens the PR.",
    "builder": "Fixes exactly what a prosecutor's BROKEN/INERT findings name.",
    "rebaser": "Resolves a real merge conflict between a PR branch and its base.",
    "closer": "After a merge, checks the issue's need is really met in the current code.",
    "verifier": "Post-merge live verification of an issue's live done-when items.",
    "planner": "Proposes a milestone breakdown for an epic.",
    "decider": "Proposes 2-4 options and a recommendation for a decision reserved for a person.",
}
INDEX = """<!-- Generated by scripts/gen_reference.py from the code. Do not edit; run the script. -->

# Reference

These pages are generated from the code by `scripts/gen_reference.py`; CI fails if they drift.

- [Config keys](config.md)
- [Environment variables](environment.md)
- [Command line](cli.md)
- [Labels and markers](labels.md)
- [Verdict tokens and routes](verdicts.md)
- [Agents](agents/index.md), one page per agent
"""
PREAMBLE = "<!-- Generated by scripts/gen_reference.py from the code. Do not edit; run the script. -->\n\n"


def _config_keys() -> list[str]:
    """Every key consumer/config.py's from_dict reads, as `section.key` (or a bare table name)."""
    tree = ast.parse((ROOT / "consumer/config.py").read_text())
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "from_dict")
    # local variable -> section: `app, owners, ... = _table(doc, "app"), ...` and `x = _table(doc, "extensions")`
    sections: dict[str, str] = {}
    for node in ast.walk(fn):
        if not isinstance(node, ast.Assign):
            continue
        targets = node.targets[0]
        names = targets.elts if isinstance(targets, ast.Tuple) else [targets]
        values = node.value.elts if isinstance(node.value, ast.Tuple) else [node.value]
        for t, v in zip(names, values):
            if (isinstance(t, ast.Name) and isinstance(v, ast.Call) and getattr(v.func, "id", "") == "_table"
                    and len(v.args) == 2 and isinstance(v.args[1], ast.Constant)):
                sections[t.id] = v.args[1].value
    keys: set[str] = set()
    for node in ast.walk(fn):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
            continue
        if node.func.id in ("_typed", "_str_list") and len(node.args) >= 2:
            tbl, key = node.args[0], node.args[1]
            if isinstance(tbl, ast.Name) and tbl.id in sections and isinstance(key, ast.Constant):
                keys.add(f"{sections[tbl.id]}.{key.value}")
        elif node.func.id == "_map" and len(node.args) >= 2 and isinstance(node.args[1], ast.Tuple):
            parts = [e.value for e in node.args[1].elts]
            keys.add(".".join(parts))
    return sorted(keys)


def config_page() -> str:
    keys = _config_keys()
    missing = [k for k in keys if k not in CONFIG_DESCRIPTIONS]
    if missing:
        raise SystemExit(f"gen_reference: config keys with no description: {missing}")
    stale = [k for k in CONFIG_DESCRIPTIONS if k not in keys]
    if stale:
        raise SystemExit(f"gen_reference: described config keys the code no longer reads: {stale}")
    out = [PREAMBLE, "# Config keys\n\n",
           ("The operator config is a TOML file: `$BIFFO_FLEET_CONFIG`, default `~/.config/biffo-fleet/config.toml`. "
           "Every key is optional; a missing file or key takes the neutral default. A file that is not valid TOML, "
           "or a value of the wrong type, is an error at startup. `config.example.toml` in the repo is a copy-ready "
           "example.\n\n| Key | Description |\n|---|---|\n")]
    for k in keys:
        out.append(f"| `{k}` | {CONFIG_DESCRIPTIONS[k]} |\n")
    return "".join(out)


def _env_vars() -> set[str]:
    found: set[str] = set()
    files = [p for sub in ("consumer", "webhook", "bin", "verdict") for p in (ROOT / sub).rglob("*.py")]
    for f in files:
        if f.name.startswith("test_"):
            continue
        for n in ast.walk(ast.parse(f.read_text())):
            name = None
            if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.args
                    and isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str)
                    and ast.unparse(n.func) in ("os.environ.get", "os.getenv", "os.environ.pop", "environ.get")):
                name = n.args[0].value
            elif (isinstance(n, ast.Subscript) and ast.unparse(n.value) == "os.environ"
                  and isinstance(n.slice, ast.Constant)):
                name = n.slice.value
            if name and re.fullmatch(r"[A-Z][A-Z0-9_]+", name) and name not in ENV_IGNORED:
                found.add(name)
    return found


def env_page() -> str:
    found = _env_vars()
    missing = sorted(found - set(ENV_DESCRIPTIONS))
    if missing:
        raise SystemExit(f"gen_reference: environment variables with no description: {missing}")
    stale = sorted(set(ENV_DESCRIPTIONS) - found)
    if stale:
        raise SystemExit(f"gen_reference: described environment variables the code no longer reads: {stale}")
    out = [PREAMBLE, ("# Environment variables\n\nEvery variable the code reads. Prefer the config file; "
           "these are overrides and process inputs.\n\n| Variable | Description |\n|---|---|\n")]
    for k in sorted(found):
        out.append(f"| `{k}` | {ENV_DESCRIPTIONS[k]} |\n")
    return "".join(out)


def _subcommands(parser) -> list[tuple[str, object, str]]:
    import argparse

    out = []
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            helps = {a.dest: a.help for a in action._choices_actions}
            for name, sub in action.choices.items():
                out.append((name, sub, helps.get(name) or ""))
    return out


def cli_page() -> str:
    from consumer.cli import build_parser

    parser = build_parser()
    out = [PREAMBLE, "# Command line\n\n",
           f"`{parser.prog}` is installed by the package (`pip install .`).\n\n"]
    for name, sub, help_ in _subcommands(parser):
        positionals = [a.dest for a in sub._actions if not a.option_strings and a.dest != "help"]
        options = [a for a in sub._actions if a.option_strings and "-h" not in a.option_strings]
        usage = " ".join([parser.prog, name] + [f"<{p}>" for p in positionals]
                         + [f"[{a.option_strings[0]}]" for a in options])
        out.append(f"## `{parser.prog} {name}`\n\n{help_}.\n\n```\n{usage}\n```\n\n")
        if options:
            out.append("| Option | Description |\n|---|---|\n")
            for a in options:
                out.append(f"| `{', '.join(a.option_strings)}` | {a.help or ''} |\n")
            out.append("\n")
    out.append("## Other entry points\n\n| Command | Purpose |\n|---|---|\n"
               "| `python3 -m consumer.bounds` | Check the code against `fleet-bounds.yml`; `--write` regenerates it (bounds-change PRs only). |\n"
               "| `python3 bin/start_guard.py` | The start guard run before the poller starts (systemd `ExecStartPre`). |\n"
               "| `python3 bin/extract_verdict.py <kind> <output.json>` | Extract an agent's verdict token from its output. |\n"
               "| `scripts/test.sh [module]` | Run the unit suite hermetically. |\n"
               "| `python3 scripts/gen_reference.py [--check]` | Regenerate or verify these reference pages. |\n")
    return "".join(out)


def _manifest() -> dict:
    from consumer.bounds import load_manifest

    return load_manifest(str(ROOT))


def labels_page() -> str:
    m = _manifest()
    undescribed = [x for x in m["labels"] if x not in LABEL_DESCRIPTIONS]
    undescribed += [x for x in m["state_markers"] if x not in MARKER_DESCRIPTIONS]
    if undescribed:
        raise SystemExit(f"gen_reference: labels/markers with no description: {undescribed}")
    out = [PREAMBLE, ("# Labels and markers\n\nThe fleet applies only the labels below; anything else is refused at runtime. "
           "States are mutually exclusive: an item has at most one.\n\n## Labels\n\n| Label | Meaning |\n|---|---|\n")]
    for lab in m["labels"]:
        out.append(f"| `{lab}` | {LABEL_DESCRIPTIONS[lab]} |\n")
    out.append("\n## State markers\n\nHidden HTML comments (`<!-- name ... -->`) in fleet comments. "
               "They carry state, so they never change name.\n\n| Marker | Meaning |\n|---|---|\n")
    for mk in m["state_markers"]:
        out.append(f"| `{mk}` | {MARKER_DESCRIPTIONS[mk]} |\n")
    out.append("\n## De-duplication markers\n\nHidden comment markers that only stop the fleet filing or "
               "posting the same thing twice.\n\n")
    for mk in m["dedup_markers"]:
        out.append(f"- `{mk}`\n")
    return "".join(out)


def _state_text(route) -> str:
    if route.state is None:
        return "merge attempt"
    return f"`{route.state}`" + (f" ({route.human})" if route.human else "")


def verdicts_page() -> str:
    from consumer.routes import ROUTES

    m = _manifest()
    out = [PREAMBLE, ("# Verdict tokens and routes\n\n## Verdict tokens\n\nEach agent ends its output with "
           "`VERDICT: <TOKEN>`; only the last such line counts. The set of tokens per agent is bounded.\n\n"
           "| Agent | Tokens |\n|---|---|\n")]
    for group, tokens in sorted(m["verdict_tokens"].items()):
        out.append(f"| `{TOKEN_GROUP_AGENT.get(group, group)}` | {', '.join(f'`{t}`' for t in tokens)} |\n")
    out.append("\n## Routes\n\nEvery (agent, outcome) maps to exactly one route. The *state* is the label written; "
               "`keep` leaves the item's label as it is, `closed` closes the issue, and a merge attempt is for a PR. "
               "A `needs-human` route is a DECISION when it is a choice only the owner can make, and a FAILURE "
               "when it is a step the fleet could not take.\n\n"
               "| Agent | Outcome | Item | State | Notes |\n|---|---|---|---|---|\n")
    for (agent, outcome), route in ROUTES.items():
        notes = []
        if route.success:
            notes.append("pushes the fix")
        if route.release:
            notes.append("releases the originating issue")
        out.append(f"| `{agent}` | `{outcome}` | {route.kind} | {_state_text(route)} | {'; '.join(notes)} |\n")
    return "".join(out)


def _frontmatter(path: Path) -> dict:
    text = path.read_text()
    m = re.match(r"---\n(.*?)\n---\n", text, re.DOTALL)
    out = {}
    for line in (m.group(1) if m else "").splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            out[k.strip()] = v.strip()
    return out


def agent_pages() -> dict[str, str]:
    from consumer.routes import ROUTES

    m = _manifest()
    pages = {}
    index = [PREAMBLE, ("# Agents\n\nEach agent is a Claude Code subagent with a brief "
             "(`.claude/agents/<name>.md`) and a permission scope (`.claude/settings/<name>.settings.json`). "
             "A deterministic step, not the agent, commits, pushes, comments and labels.\n\n"
             "| Agent | Role |\n|---|---|\n")]
    token_by_agent = {a: g for g, a in TOKEN_GROUP_AGENT.items()}
    for md in sorted((ROOT / ".claude/agents").glob("*.md")):
        name = md.stem
        if name not in AGENT_ROLE:
            raise SystemExit(f"gen_reference: agent {name!r} has no role description")
        fm = _frontmatter(md)
        settings = json.loads((ROOT / ".claude/settings" / f"{name}.settings.json").read_text())
        perms = settings.get("permissions", {})
        lines = [PREAMBLE, f"# Agent: `{name}`\n\n{AGENT_ROLE[name]}\n\n",
                 f"**Description.** {fm.get('description', '')}\n\n",
                 (f"- **Model:** `{fm.get('model', '')}`\n- **Effort level:** `{settings.get('effortLevel', '')}`\n- **Tools:** {fm.get('tools', '')}\n"
                 f"- **Brief:** `.claude/agents/{name}.md`\n"
                 f"- **Permissions:** `.claude/settings/{name}.settings.json` "
                 f"({len(perms.get('deny', []))} denied patterns, {len(perms.get('allow', []))} allowed)\n\n")]
        group = token_by_agent.get(name)
        tokens = m["verdict_tokens"].get(group, []) if group else []
        lines.append("## Verdict tokens\n\n")
        lines.append((", ".join(f"`{t}`" for t in tokens) + "\n\n") if tokens else
                     "None: this agent produces a structured record, not a verdict token.\n\n")
        routes = [(o, r) for (a, o), r in ROUTES.items() if a == name]
        lines.append("## Routes\n\n")
        if routes:
            lines.append("| Outcome | Item | State |\n|---|---|---|\n")
            for o, r in routes:
                lines.append(f"| `{o}` | {r.kind} | {_state_text(r)} |\n")
        else:
            lines.append("No agent-specific route: the caller acts on its output directly.\n")
        pages[f"agents/{name}.md"] = "".join(lines)
        index.append(f"| [`{name}`]({name}.md) | {AGENT_ROLE[name]} |\n")
    pages["agents/index.md"] = "".join(index)
    return pages


def generate() -> dict[str, str]:
    pages = {"index.md": INDEX, "config.md": config_page(), "environment.md": env_page(), "cli.md": cli_page(),
             "labels.md": labels_page(), "verdicts.md": verdicts_page()}
    pages.update(agent_pages())
    return {str(OUT / k): v for k, v in pages.items()}


def main(argv: list[str]) -> int:
    pages = generate()
    if "--check" in argv:
        bad = []
        for rel, content in pages.items():
            p = ROOT / rel
            if not p.exists() or p.read_text() != content:
                bad.append(rel)
        on_disk = {str(p.relative_to(ROOT)) for p in (ROOT / OUT).rglob("*.md")} if (ROOT / OUT).exists() else set()
        bad += sorted(on_disk - set(pages))
        if bad:
            print("reference drift: regenerate with `python3 scripts/gen_reference.py` and commit:", file=sys.stderr)
            for b in bad:
                print(f"  {b}", file=sys.stderr)
            return 1
        print("reference up to date")
        return 0
    for rel, content in pages.items():
        p = ROOT / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    print(f"wrote {len(pages)} pages under {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
