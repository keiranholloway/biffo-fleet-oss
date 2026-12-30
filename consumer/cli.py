"""The `biffo-fleet` command.

    biffo-fleet setup                                     guided install: App, repos, labels, doctor, service
    biffo-fleet run                                       start the poller (same as `python -m consumer.poll`)
    biffo-fleet agent <agent> <brief> <out> <subject>     run one agent through the single runner
    biffo-fleet init [--owner LOGIN ...]                  create the GitHub App (manifest flow) and write the config
    biffo-fleet doctor                                    check prerequisites; each failure names its fix
    biffo-fleet onboard owner/repo                        create the canonical labels and enable the repo
    biffo-fleet service install [--queue-url URL]         write the systemd user unit and agents' memory slice
    biffo-fleet delivery-probe                            report on the App's webhook delivery log (read-only)
"""
from __future__ import annotations

import argparse
import sys


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="biffo-fleet", description="Event-driven fleet of Claude agents.")
    sub = parser.add_subparsers(dest="command", required=True)
    setup = sub.add_parser("setup", help="guided, resumable install: create the App, enable repos, check")
    setup.add_argument("--source", choices=("delivery-log", "sqs"),
                       help="event source (default: delivery-log, no AWS; an existing config keeps its own)")
    setup.add_argument("--owner", action="append", help="owner login (repeatable; asked for if omitted)")
    setup.add_argument("--org", help="create the App under this organisation instead of your account")
    setup.add_argument("--name", help="App name, unique on GitHub (default: biffo-fleet-<your login or --org>)")
    setup.add_argument("--homepage", default="https://github.com", help="App homepage URL")
    setup.add_argument("--webhook-url", help="public webhook URL (required with --source sqs)")
    setup.add_argument("--queue-url", help="the ingress SQS queue URL (required with --source sqs)")
    setup.add_argument("--region", help="AWS region (default: taken from the queue URL)")
    setup.add_argument("--port", type=int, default=8765, help="port for the manifest redirect")
    setup.add_argument("--bind", default="127.0.0.1",
                       help="address the redirect server listens on (0.0.0.0 in a container with a published port)")
    setup.add_argument("--no-browser", action="store_true", help="do not open a browser; print how to continue")
    setup.add_argument("--repo", action="append", help="owner/repo to enable (repeatable; asked for if omitted)")
    setup.add_argument("--allow-public", action="store_true", help="enable public repos without asking")
    setup.add_argument("--intake-label",
                       help="only pick up issues with this label, without asking ('' = every new issue)")
    service_choice = setup.add_mutually_exclusive_group()
    service_choice.add_argument("--service", action="store_true", default=None, help="install the systemd service")
    service_choice.add_argument("--no-service", dest="service", action="store_false",
                                help="do not offer the systemd service")
    setup.add_argument("--wait", type=_positive, default=900, help="seconds to wait for the App to be installed")
    run = sub.add_parser("run", help="start the poller")
    run.add_argument("--preflight", action="store_true", help="check the environment and exit")
    agent = sub.add_parser("agent", help="run one agent through the runner")
    agent.add_argument("agent")
    agent.add_argument("brief")
    agent.add_argument("output")
    agent.add_argument("subject_dir")
    init = sub.add_parser("init", help="create the GitHub App and write the config")
    init.add_argument("--owner", action="append", help="owner login (repeatable)")
    init.add_argument("--org", help="create the App under this organisation instead of your account")
    init.add_argument("--name", default="biffo-fleet", help="App name (must be unique on GitHub)")
    init.add_argument("--homepage", default="https://github.com", help="App homepage URL")
    init.add_argument("--webhook-url", help="public webhook URL (the ingress)")
    init.add_argument("--port", type=int, default=8765, help="loopback port for the manifest redirect")
    init.add_argument("--force", action="store_true", help="replace an existing config and key")
    sub.add_parser("doctor", help="check prerequisites")
    onboard = sub.add_parser("onboard", help="create the canonical labels in a repo and enable it")
    onboard.add_argument("repo", help="owner/repo")
    service = sub.add_parser("service", help="manage the systemd user service")
    service_sub = service.add_subparsers(dest="service_command", required=True)
    inst = service_sub.add_parser("install", help="write the poller unit and agents' memory slice")
    inst.add_argument("--queue-url", help="the ingress SQS queue URL (required with the SQS event source)")
    inst.add_argument("--region", help="AWS region (default: taken from the queue URL)")
    inst.add_argument("--max-concurrency", type=int, default=8)
    inst.add_argument("--memory-max", default="18G", help="MemoryMax of the shared agents slice")
    inst.add_argument("--workdir", help="working directory (default: this checkout)")
    inst.add_argument("--python", help="interpreter (default: the one running this command)")
    inst.add_argument("--secret-file", help="webhook secret file (default: next to the config)")
    inst.add_argument("--dest", help="directory to write into (default: ~/.config/systemd/user)")
    inst.add_argument("--force", action="store_true", help="overwrite existing unit files")
    probe = sub.add_parser("delivery-probe", help="report on the App's webhook delivery log (read-only)")
    probe.add_argument("--max-pages", type=_positive, default=100, help="most pages of 100 deliveries to list")
    probe.add_argument("--samples", type=_positive, default=3,
                       help="single deliveries to fetch per event, and redeliveries")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    if args.command == "setup":
        from consumer import setup  # noqa: PLC0415

        return setup.run(args)
    if args.command == "run":
        from consumer import poll  # noqa: PLC0415 -- importing it loads the config; --help must not need one

        return poll.main(["--preflight"] if args.preflight else [])
    if args.command == "init":
        from consumer import init_app  # noqa: PLC0415

        return init_app.run(args)
    if args.command == "doctor":
        from consumer import doctor  # noqa: PLC0415

        return doctor.main(args)
    if args.command == "onboard":
        from consumer import onboard  # noqa: PLC0415

        return onboard.onboard(args.repo)
    if args.command == "service":
        from consumer import service_install  # noqa: PLC0415

        return service_install.install(args)
    if args.command == "delivery-probe":
        from consumer import delivery_probe  # noqa: PLC0415

        return delivery_probe.main(args)
    from consumer import runner  # noqa: PLC0415

    return runner.run_agent(args.agent, args.brief, args.output, args.subject_dir)
