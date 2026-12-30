"""`python -m consumer.usage_report [--since YYYY-MM-DD] [--until YYYY-MM-DD] [--log PATH]`

One row per agent and model over the usage log: runs, total and mean cost, mean turns, mean duration and the count
of each verdict token. Dates are inclusive UTC days; any other form is refused (exit 2). A run killed before it
finished counts as a run with no verdict and no cost; a run still going is left out. An empty or missing log (or no
run in the range) prints a "no records" line and exits 0.
"""
from __future__ import annotations

import argparse
import re
import sys
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

from consumer import usage

NO_MODEL = "(unknown)"
NO_RECORDS = "no records"
HEADER = ["agent", "model", "runs", "total_cost", "mean_cost", "mean_turns", "mean_duration_s", "verdicts"]


def _day(value: str) -> str:
    """`value` when it is a real date written YYYY-MM-DD: build_rows() compares days as strings."""
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            date.fromisoformat(value)
            return value
        except ValueError:
            pass
    raise argparse.ArgumentTypeError(f"not a YYYY-MM-DD date: {value!r}")


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _fmt(value: float | None, places: int) -> str:
    return "-" if value is None else f"{value:.{places}f}"


def build_rows(records: list[dict], since: str | None = None, until: str | None = None) -> list[list[str]]:
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for r in records:
        day = str(r.get("timestamp", ""))[:10]
        if (since and day < since) or (until and day > until):
            continue
        models = r.get("models") if isinstance(r.get("models"), list) else []
        groups[(str(r.get("agent", "?")), "+".join(models) or NO_MODEL)].append(r)
    rows = []
    for (agent, model), runs in sorted(groups.items()):
        costs = [r["cost_usd"] for r in runs if isinstance(r.get("cost_usd"), (int, float))]
        turns = [r["turns"] for r in runs if isinstance(r.get("turns"), (int, float))]
        durs = [r["duration_ms"] / 1000 for r in runs if isinstance(r.get("duration_ms"), (int, float))]
        verdicts = Counter(r["verdict"] for r in runs if r.get("verdict"))
        rows.append([agent, model, str(len(runs)), _fmt(sum(costs) if costs else None, 4), _fmt(_mean(costs), 4),
                     _fmt(_mean(turns), 1), _fmt(_mean(durs), 1),
                     " ".join(f"{k}={v}" for k, v in sorted(verdicts.items())) or "-"])
    return rows


def render(rows: list[list[str]]) -> str:
    table = [HEADER, *rows]
    widths = [max(len(r[i]) for r in table) for i in range(len(HEADER))]
    return "\n".join("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in table)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m consumer.usage_report", description=__doc__.splitlines()[0])
    ap.add_argument("--since", type=_day, help="first day, YYYY-MM-DD (UTC, inclusive)")
    ap.add_argument("--until", type=_day, help="last day, YYYY-MM-DD (UTC, inclusive)")
    ap.add_argument("--log", type=Path, help="usage log (default: the configured one)")
    args = ap.parse_args(argv)
    rows = build_rows(usage.read_records(args.log), args.since, args.until)
    print(render(rows) if rows else f"{NO_RECORDS}: the usage log is empty, missing, or has no runs in that range")
    return 0


if __name__ == "__main__":
    sys.exit(main())
