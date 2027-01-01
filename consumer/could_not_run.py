"""An agent's "could not run tests": filed as a Standard fleet fault, whatever its verdict (biffo-fleet#1456).

The prosecutor, builder and implementer add one section to their final message when the environment (never a failing
test) stopped the tests from running:

    ### Could not run tests
    Cause: <the missing library, tool or version>
    Command: <the command that was tried>

report() files it through capability_gap.file_capability_gap(), one open issue per repo, however the cause is worded:
a cause the issue does not yet record is added to it as a comment, and a recorded one adds nothing. It runs beside
the verdict and never changes it. It is also kept in the state directory, one entry per repo with its causes and the
latest date and PR or issue, for `doctor` to show: with no `[repos] fleet` nothing can be filed. An entry goes when
that repo's smoke command next passes (consumer/smoke.py), or RECORD_SECONDS after the last report.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from consumer import config, fences

HEADER = re.compile(r"^### Could not run tests[ \t]*$", re.MULTILINE)
CAUSE_LIMIT = 150
COMMAND_LIMIT = 300
RECORDED_CAUSE = re.compile(r"^Cause: (.*?)\.?[ \t\r]*$", re.MULTILINE)
RECORD_NAME = "could-not-run.json"
RECORD_LOCK = "could-not-run"
RECORD_SECONDS = 14 * 24 * 3600  # how long `doctor` shows a report after it was last made


def _log(msg: str) -> None:
    print(msg, flush=True)


def _value(line: str, field: str, limit: int) -> str:
    """The text of a `<field>: <text>` line, on one line and length-limited. "" when it is not such a line, or holds
    nothing but the format's own placeholder."""
    if not line.startswith(f"{field}:"):
        return ""
    value = " ".join(line[len(field) + 1 :].replace("`", " ").split())
    if value.startswith("<") and value.endswith(">"):
        return ""
    return value[:limit].rstrip()


def parse(text: str) -> tuple[str, str] | None:
    """(cause, command) from the first well-formed section outside a fenced code block, else None."""
    text = text or ""
    for match in HEADER.finditer(fences.mask(text)):
        lines = [x.strip() for x in text[match.end() :].splitlines() if x.strip()][:2]
        if len(lines) < 2:
            continue
        cause = _value(lines[0], "Cause", CAUSE_LIMIT).rstrip(".")
        command = _value(lines[1], "Command", COMMAND_LIMIT)
        if cause and command:
            return cause, command
    return None


def _same_cause(cause: str) -> str:
    """What two wordings of one recorded cause share: case, spacing and trailing periods. RECORDED_CAUSE reads a
    written cause back without its last period, so the two sides are compared without any."""
    return " ".join(cause.split()).rstrip(" .").casefold()


def _new_cause_note(issue: dict, cause: str, command: str, where: str, agent: str, prediction: str) -> str | None:
    """The comment recording `cause` on the open fault `issue`, or None when its body or one of the fleet's comments
    already records it, or the comments cannot be read (a later report records it)."""
    from consumer import capability_gap, owner_comments  # lazy, as in report()

    def records(text: str) -> bool:
        return any(_same_cause(c) == _same_cause(cause) for c in RECORDED_CAUSE.findall(text or ""))

    if records(issue.get("body")):
        return None
    comments = owner_comments.fetch_raw_comments(capability_gap.FLEET_REPO, int(issue["number"]))
    if comments is None:
        _log(f"could-not-run: the comments of fault #{issue['number']} could not be read, not adding: {cause}")
        return None
    if any(records(body) for body in owner_comments.fleet_bodies(comments)):
        return None
    return (
        f"Another cause, seen on {where} (reported by the {agent}).\n\n"
        f"```\nCause: {cause}\nCommand: {command}\n```\n\n"
        f"### Live instances\n- {where}: {prediction}"
    )


def report(repo_full_name: str, number: int, text: str, agent: str) -> int | None:
    """Files the fault `text` reports for the PR or issue `number`. Returns the fault issue's number, or None when
    there is no section or it was not filed. Never raises: the agent's verdict is acted on either way."""
    try:
        found = parse(text)
        if found is None:
            return None
        cause, command = found
        from consumer import (
            capability_gap,  # lazy: it binds the config, and `doctor` imports this module
        )

        where = f"{repo_full_name}#{number}"
        kind = "issues" if agent == "implementer" else "pull"  # the number the implementer works on is an issue
        _record(repo_full_name, cause, f"https://github.com/{repo_full_name}/{kind}/{number}")
        subject = f"tests could not run in {repo_full_name}"
        title = f"FLEET FAULT (Standard): {subject}"
        body = (
            f"{capability_gap.CAPABILITY_MARKER}\n\nThe environment stopped an agent from running the tests of "
            f"{repo_full_name}. First seen on {where} (reported by the {agent}).\n\n"
            f"```\nCause: {cause}\nCommand: {command}\n```\n\n"
            "### Done-when\n- [ ] The command of each cause recorded here (above and in the comments) runs the tests "
            "in the fleet's environment"
        )

        def same(text: str) -> bool:
            # The whole repo name, then the end or the ":" of a title filed with its cause in it.
            text, wanted = text.casefold(), subject.casefold()
            return text == wanted or text.startswith(f"{wanted}:")

        prediction = "can have its tests run"
        return capability_gap.file_capability_gap(
            title,
            body,
            instance=where,
            prediction=prediction,
            same=same,
            on_existing=lambda issue: _new_cause_note(issue, cause, command, where, agent, prediction),
        )
    except Exception as e:  # noqa: BLE001
        _log(f"could-not-run: could not file for {repo_full_name}#{number}: {e!r}")
        return None


def _printable(text: str) -> str:
    """`text` with each unpaired surrogate replaced by "?": JSON can escape one, and printing it raises."""
    return text.encode("utf-8", "replace").decode("utf-8")


def recorded(state_dir: Path) -> dict[str, dict]:
    """The reports made in the last RECORD_SECONDS, one per repo: {key: {"repo", "causes", "link", "at"}}, with the
    link and date of the latest. Never raises: a missing or unreadable record file is no reports, and an entry that is
    not one is left out. The strings are printable."""
    try:
        data = json.loads((Path(state_dir) / RECORD_NAME).read_text())
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(data, dict):
        return {}
    now = time.time()
    live = [
        r
        for r in data.values()
        if isinstance(r, dict)
        and all(isinstance(r.get(field), str) for field in ("repo", "link"))
        and isinstance(r.get("at"), (int, float))
        and now - RECORD_SECONDS < r["at"] < now + RECORD_SECONDS
    ]
    entries: dict[str, dict] = {}
    for r in sorted(live, key=lambda r: r["at"]):
        # An entry written when there was one per repo and cause holds `cause`, a string.
        causes = r.get("causes", [r.get("cause")])
        if not isinstance(causes, list) or not causes or not all(isinstance(c, str) for c in causes):
            continue
        repo = _printable(r["repo"])
        key = repo.casefold()
        known = entries[key]["causes"] if key in entries else []
        for cause in map(_printable, causes):
            if _same_cause(cause) not in map(_same_cause, known):
                known = [*known, cause]
        entries[key] = {"repo": repo, "causes": known, "link": _printable(r["link"]), "at": r["at"]}
    return entries


def forget(repo_full_name: str) -> None:
    """Drops every report for `repo_full_name`: its smoke command has passed. Never raises."""
    from consumer import lease  # lazy, as capability_gap above

    try:
        state_dir = config.get().state_dir
        with lease.hold(RECORD_LOCK, wait=True):
            data = recorded(state_dir)
            kept = {k: r for k, r in data.items() if r["repo"].lower() != repo_full_name.lower()}
            if len(kept) != len(data):
                _write(state_dir, kept)
    except Exception as e:  # noqa: BLE001
        _log(f"could-not-run: could not drop the reports for {repo_full_name}: {e!r}")


def _record(repo_full_name: str, cause: str, link: str) -> None:
    """Adds or refreshes this repo's entry. Never raises: the fault is filed either way."""
    from consumer import lease  # lazy, as capability_gap above

    try:
        state_dir = config.get().state_dir
        with lease.hold(RECORD_LOCK, wait=True):
            data = recorded(state_dir)
            key = repo_full_name.casefold()
            causes = data.get(key, {}).get("causes", [])
            if _same_cause(cause) not in map(_same_cause, causes):
                causes = [*causes, cause]
            data[key] = {"repo": repo_full_name, "causes": causes, "link": link, "at": time.time()}
            _write(state_dir, data)
    except Exception as e:  # noqa: BLE001
        _log(f"could-not-run: could not record the report on {link}: {e!r}")


def _write(state_dir: Path, data: dict[str, dict]) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    partial = state_dir / f"{RECORD_NAME}.partial"  # written under RECORD_LOCK only
    partial.write_text(json.dumps(data))
    os.replace(partial, state_dir / RECORD_NAME)  # whole or the old one, never half a file
