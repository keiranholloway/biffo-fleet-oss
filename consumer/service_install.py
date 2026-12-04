"""`biffo-fleet service install`: write the systemd user unit and the agents' memory slice.

Both come from packaged templates (consumer/templates) with `{{name}}` placeholders filled from the
arguments. Nothing is started or enabled: the command prints the `systemctl --user` lines to run.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

from consumer import config

TEMPLATES = Path(__file__).resolve().parent / "templates"
UNIT_NAME = "biffo-fleet-poller.service"
SLICE_NAME = "fleet-agents.slice"  # the name consumer/dispatch.py starts every agent scope under
DELIVERY_LOG_TEMPLATE = "biffo-fleet-poller-delivery-log.service.tmpl"
_SAFE = re.compile(r"^[A-Za-z0-9_@%:./=+-]+$")  # no whitespace, quotes or newlines: nothing can inject a unit line


class InstallError(ValueError):
    pass


def default_unit_dir() -> Path:
    return Path("~/.config/systemd/user").expanduser()


def region_of(queue_url: str) -> str | None:
    m = re.match(r"^https://sqs\.([a-z0-9-]+)\.amazonaws\.com/", queue_url)
    return m.group(1) if m else None


def render(template: str, values: dict[str, str]) -> str:
    for key, value in values.items():
        if not _SAFE.match(value):
            raise InstallError(f"{key}={value!r} contains characters that are not allowed in a unit file")
    text = (TEMPLATES / template).read_text()
    for key, value in values.items():
        text = text.replace("{{" + key + "}}", value)
    left = re.findall(r"\{\{(\w+)\}\}", text)
    if left:
        raise InstallError(f"unfilled placeholder(s) in {template}: {', '.join(sorted(set(left)))}")
    return text


def render_unit(*, workdir: str, config_path: str, max_concurrency: int, region: str, queue_url: str,
                secret_file: str, python: str) -> str:
    return render(f"{UNIT_NAME}.tmpl", {
        "workdir": workdir, "config": config_path, "max_concurrency": str(max_concurrency),
        "region": region, "queue_url": queue_url, "secret_file": secret_file, "python": python,
    })


def render_delivery_log_unit(*, workdir: str, config_path: str, max_concurrency: int, python: str) -> str:
    return render(DELIVERY_LOG_TEMPLATE, {
        "workdir": workdir, "config": config_path, "max_concurrency": str(max_concurrency), "python": python,
    })


def render_slice(memory_max: str) -> str:
    return render(f"{SLICE_NAME}.tmpl", {"memory_max": memory_max})


def install(args: argparse.Namespace, keep_existing: bool = False) -> int:
    """Write the unit and the slice for the config's event source. `keep_existing` writes only the files that
    are missing (`biffo-fleet setup` completing an interrupted install); otherwise an existing file needs
    --force."""
    cfg_path = config.config_path()
    try:
        source = config.load(cfg_path).event_source
    except config.ConfigError as e:
        print(f"service install: {e}", file=sys.stderr)
        return 2
    region = None
    if source == "sqs":
        if not args.queue_url:
            print("service install: --queue-url is required with the SQS event source", file=sys.stderr)
            return 2
        region = args.region or region_of(args.queue_url)
        if not region:
            print("cannot work out the AWS region from --queue-url; pass --region", file=sys.stderr)
            return 2
    common = {
        "workdir": str(args.workdir or Path(__file__).resolve().parent.parent),
        "config_path": str(cfg_path),
        "max_concurrency": args.max_concurrency,
        "python": str(args.python or sys.executable),
    }
    try:
        if source == "sqs":
            unit = render_unit(**common, region=region, queue_url=args.queue_url,
                               secret_file=str(args.secret_file or cfg_path.parent / "webhook-secret"))
        else:  # no AWS: no queue, region or webhook secret
            unit = render_delivery_log_unit(**common)
        slice_text = render_slice(args.memory_max)
    except InstallError as e:
        print(f"service install: {e}", file=sys.stderr)
        return 2
    dest = Path(args.dest) if args.dest else default_unit_dir()
    targets = {dest / UNIT_NAME: unit, dest / SLICE_NAME: slice_text}
    existing = [p for p in targets if p.exists()]
    if keep_existing:
        targets = {p: text for p, text in targets.items() if p not in existing}
    elif existing and not args.force:
        print("refusing to overwrite " + ", ".join(map(str, existing)) + " (use --force)", file=sys.stderr)
        return 1
    dest.mkdir(parents=True, exist_ok=True)
    for path, text in targets.items():
        partial = path.with_name(path.name + ".tmp")
        partial.write_text(text)
        partial.replace(path)
        print(f"wrote {path}")
    print("next:\n  systemctl --user daemon-reload\n  systemctl --user enable --now " + UNIT_NAME)
    return 0
