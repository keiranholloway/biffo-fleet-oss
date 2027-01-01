"""Parses an issue body's `### Live instances` section and checks each named instance's live
state against its predicted movement (ADR-0020 rule 4). Self-contained; no closer behaviour
uses it yet. Adds nothing to the fleet vocabulary: the four predictions are the epic's own.

Section lines look like `- owner/repo#N: closes` (a bare `#N` means the issue's own repo).
Lines with no reference, or with no recognised prediction, are malformed and skipped. The
WAITING_ON_THIS phrases a gap issue is filed with say the instance waits on the gap, so they
predict nothing: reading the `closes` in them would deadlock the two. An
instance whose live state cannot be read counts as NOT moved (never closes on a guess).
"""
from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass

from consumer.credentials import env_for
from consumer.deploy_watch import is_deploy_workflow
from consumer.issue_state import IN_PROGRESS_LABELS, STATE_NEEDS_HUMAN, STATE_READY
from consumer.live_done_when import _ITEM_RE, _sections

HEADING = "### Live instances"

CLOSES = "closes"
LEAVES_NEEDS_HUMAN = "leaves needs-human"
STOPS_REACHING_IMPLEMENTER = "stops reaching the implementer"
DEPLOY_PASSES = "deploy passes"
PREDICTIONS = (CLOSES, LEAVES_NEEDS_HUMAN, STOPS_REACHING_IMPLEMENTER, DEPLOY_PASSES)
# Written by precondition._file_gap() and escalate.file_fault_gap(), and present in issue bodies already filed.
WAITING_ON_THIS = ("waits on this until it closes", "is deferred until this closes")

_REF_RE = re.compile(r"(?<![\w/#])(?:([A-Za-z0-9][\w.-]*/[\w.-]+))?#(\d+)\b")
_DEPLOY_RUN_LIMIT = 20


@dataclass(frozen=True)
class LiveInstance:
    repo: str
    number: int
    prediction: str

    @property
    def ref(self) -> str:
        return f"{self.repo}#{self.number}"


@dataclass(frozen=True)
class InstanceResult:
    instance: LiveInstance
    moved: bool
    detail: str = ""
    unread: bool = False  # its state could not be read: neither moved nor "has not moved"


def _run(args: list[str], env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, env=env, capture_output=True, text=True, timeout=120)


def parse_live_instances(body, repo_full_name: str) -> list[LiveInstance]:
    """Never raises. [] for a missing section, non-str body, or no well-formed entries."""
    if not isinstance(body, str) or not body.strip():
        return []
    out: list[LiveInstance] = []
    for heading, lines in _sections(body.replace("\r\n", "\n").replace("\r", "\n")):
        if heading is None or heading.lower().rstrip() != HEADING.lower():
            continue
        for line in lines:
            m = _ITEM_RE.match(line)
            if not m:
                continue
            text = m.group(2)
            ref = _REF_RE.search(text)
            if not ref:
                continue
            rest = text[ref.end():].lower()
            for phrase in WAITING_ON_THIS:
                rest = rest.replace(phrase, "")
            prediction = next((p for p in PREDICTIONS if p in rest), None)
            if prediction is None:
                continue
            inst = LiveInstance(ref.group(1) or repo_full_name, int(ref.group(2)), prediction)
            if inst not in out:
                out.append(inst)
    return out


def _issue_state(repo: str, number: int) -> tuple[str, set[str]] | None:
    result = _run(["gh", "issue", "view", str(number), "--repo", repo, "--json", "state,labels"], env=env_for(repo))
    if result.returncode != 0:
        return None
    try:
        data = json.loads(result.stdout)
        return str(data["state"]).upper(), {l["name"] for l in data.get("labels") or []}
    except (json.JSONDecodeError, KeyError, TypeError):
        return None


def _latest_deploy_conclusion(repo: str) -> str | None:
    result = _run(
        ["gh", "run", "list", "--repo", repo, "--limit", str(_DEPLOY_RUN_LIMIT), "--json", "name,status,conclusion"],
        env=env_for(repo),
    )
    if result.returncode != 0:
        return None
    try:
        runs = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    latest: dict[str, str] = {}  # each deploy workflow's newest completed run: one succeeding hides no other's failure
    for run in runs:  # newest first
        if is_deploy_workflow(run.get("name")) and run.get("status") == "completed":
            latest.setdefault(run.get("name"), run.get("conclusion") or "")
    bad = [c for c in latest.values() if c not in ("success", "skipped")]
    if bad:
        return bad[0]
    return "success" if "success" in latest.values() else next(iter(latest.values()), "")


def check_instance(instance: LiveInstance) -> InstanceResult:
    """Reads the instance's live state; moved or not. Never raises."""
    try:
        if instance.prediction == DEPLOY_PASSES:
            conclusion = _latest_deploy_conclusion(instance.repo)
            if conclusion is None:
                return InstanceResult(instance, False, "deploy runs unreadable", unread=True)
            if conclusion == "success":
                return InstanceResult(instance, True, "latest deploy run succeeded")
            return InstanceResult(instance, False, f"latest deploy run: {conclusion or 'none found'}")
        state = _issue_state(instance.repo, instance.number)
        if state is None:
            return InstanceResult(instance, False, "state unreadable", unread=True)
        status, labels = state
        if instance.prediction == CLOSES:
            return InstanceResult(instance, status == "CLOSED", status.lower())
        if status == "CLOSED":
            return InstanceResult(instance, True, "closed")
        if instance.prediction == LEAVES_NEEDS_HUMAN:
            held = STATE_NEEDS_HUMAN in labels
            return InstanceResult(instance, not held, "still needs-human" if held else "no needs-human label")
        # STOPS_REACHING_IMPLEMENTER: open and still carrying a label that dispatches/holds the implementer.
        reaching = bool(labels & ({STATE_READY} | IN_PROGRESS_LABELS))
        return InstanceResult(instance, not reaching, "still ready/in progress" if reaching else "not ready or in progress")
    except Exception as e:  # noqa: BLE001
        return InstanceResult(instance, False, f"check failed: {e}", unread=True)


def check_live_instances(body, repo_full_name: str) -> list[InstanceResult]:
    """One result per parsed instance; [] when the body has no (valid) section."""
    return [check_instance(i) for i in parse_live_instances(body, repo_full_name)]
